"""Durable broker state (SQLite, stdlib): live rigs, spend holds, single-use
approvals, and a hash-chained append-only ledger.

v0.2 kept live rigs and spend in memory: a server restart orphaned billed
rigs and reset the daily cap. Here every state transition that can cost money
is persisted before the provider call it protects, rigs are recoverable after
restart, and the ledger detects tampering (each record hashes the previous).
"""
from __future__ import annotations
import hashlib, json, os, sqlite3, time, uuid

SCHEMA = """
CREATE TABLE IF NOT EXISTS rigs(
  rig_id TEXT PRIMARY KEY, provider TEXT, spec_json TEXT, status TEXT,
  usd_per_hr REAL, started_at REAL, worst_case_usd REAL, hold_id TEXT);
CREATE TABLE IF NOT EXISTS holds(
  hold_id TEXT PRIMARY KEY, provider TEXT, worst_case_usd REAL,
  day TEXT, status TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS approvals(
  approval_id TEXT PRIMARY KEY, quote_hash TEXT, max_usd REAL,
  expires_at REAL, used INTEGER DEFAULT 0, created_at REAL);
CREATE TABLE IF NOT EXISTS quota(
  id INTEGER PRIMARY KEY AUTOINCREMENT, lane TEXT, units REAL, unit TEXT,
  window TEXT, status TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS ledger(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, event TEXT,
  payload_json TEXT, prev_hash TEXT, hash TEXT);
"""


def _day(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts or time.time()))


class State:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self.db.commit()

    # ---------- ledger (hash-chained, append-only) ----------
    def log(self, event: str, payload: dict) -> str:
        payload = {k: v for k, v in payload.items()
                   if not any(s in k.lower() for s in ("key", "secret", "token", "password"))}
        row = self.db.execute("SELECT hash FROM ledger ORDER BY seq DESC LIMIT 1").fetchone()
        prev = row["hash"] if row else "0" * 64
        ts = time.time()
        body = json.dumps({"ts": ts, "event": event, "payload": payload}, sort_keys=True)
        h = hashlib.sha256((prev + body).encode()).hexdigest()
        self.db.execute("INSERT INTO ledger(ts,event,payload_json,prev_hash,hash) VALUES(?,?,?,?,?)",
                        (ts, event, json.dumps(payload, sort_keys=True), prev, h))
        self.db.commit()
        return h

    def verify_ledger(self) -> dict:
        prev, n = "0" * 64, 0
        for row in self.db.execute("SELECT * FROM ledger ORDER BY seq"):
            body = json.dumps({"ts": row["ts"], "event": row["event"],
                               "payload": json.loads(row["payload_json"])}, sort_keys=True)
            expect = hashlib.sha256((prev + body).encode()).hexdigest()
            if row["prev_hash"] != prev or row["hash"] != expect:
                return {"ok": False, "records": n, "broken_at_seq": row["seq"]}
            prev, n = row["hash"], n + 1
        return {"ok": True, "records": n}

    # ---------- spend holds: worst case reserved BEFORE provisioning ----------
    def spent_or_held_today(self) -> float:
        row = self.db.execute(
            "SELECT COALESCE(SUM(worst_case_usd),0) s FROM holds WHERE day=? AND status IN ('held','settled')",
            (_day(),)).fetchone()
        return float(row["s"])

    def place_hold(self, provider: str, worst_case_usd: float) -> str:
        hid = uuid.uuid4().hex[:16]
        self.db.execute("INSERT INTO holds VALUES(?,?,?,?,?,?)",
                        (hid, provider, worst_case_usd, _day(), "held", time.time()))
        self.db.commit()
        return hid

    def settle_hold(self, hold_id: str, actual_usd: float) -> None:
        # Settled hold counts actual spend against the daily cap, not worst case.
        self.db.execute("UPDATE holds SET status='settled', worst_case_usd=? WHERE hold_id=?",
                        (actual_usd, hold_id))
        self.db.commit()

    def void_hold(self, hold_id: str) -> None:
        self.db.execute("UPDATE holds SET status='void' WHERE hold_id=?", (hold_id,))
        self.db.commit()

    # ---------- approvals: single-use, bound to quote hash + max cost ----------
    def create_approval(self, quote_hash: str, max_usd: float, ttl_s: int = 900) -> str:
        aid = uuid.uuid4().hex[:16]
        self.db.execute("INSERT INTO approvals VALUES(?,?,?,?,0,?)",
                        (aid, quote_hash, max_usd, time.time() + ttl_s, time.time()))
        self.db.commit()
        self.log("approval_created", {"approval_id": aid, "quote_hash": quote_hash, "max_usd": max_usd})
        return aid

    def consume_approval(self, approval_id: str, quote_hash: str, worst_case_usd: float) -> dict:
        row = self.db.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        if not row:
            return {"ok": False, "reason": "unknown approval"}
        if row["used"]:
            return {"ok": False, "reason": "approval already used"}
        if time.time() > row["expires_at"]:
            return {"ok": False, "reason": "approval expired"}
        if row["quote_hash"] != quote_hash:
            return {"ok": False, "reason": "approval bound to a different quote"}
        if worst_case_usd > row["max_usd"]:
            return {"ok": False, "reason": f"worst case ${worst_case_usd:.2f} over approved ${row['max_usd']:.2f}"}
        self.db.execute("UPDATE approvals SET used=1 WHERE approval_id=?", (approval_id,))
        self.db.commit()
        return {"ok": True}

    # ---------- rigs (recoverable across restarts) ----------
    def save_rig(self, rig_id, provider, spec: dict, status, usd_per_hr, started_at, worst, hold_id):
        self.db.execute("INSERT OR REPLACE INTO rigs VALUES(?,?,?,?,?,?,?,?)",
                        (rig_id, provider, json.dumps(spec), status, usd_per_hr, started_at, worst, hold_id))
        self.db.commit()

    def update_rig_status(self, rig_id: str, status: str) -> None:
        self.db.execute("UPDATE rigs SET status=? WHERE rig_id=?", (status, rig_id))
        self.db.commit()

    def live_rigs(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM rigs WHERE status NOT IN ('TERMINATED','EXITED','ERROR')").fetchall()
        return [dict(r) for r in rows]

    def get_rig(self, rig_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM rigs WHERE rig_id=?", (rig_id,)).fetchone()
        return dict(row) if row else None


    # ---------- quota ledger (no-cost lanes: reserve worst case, hard stop) ----------
    def quota_used(self, lane: str, window: str) -> float:
        row = self.db.execute(
            "SELECT COALESCE(SUM(units),0) s FROM quota WHERE lane=? AND window=? AND status IN ('held','settled')",
            (lane, window)).fetchone()
        return float(row["s"])

    def quota_reserve(self, lane: str, units: float, unit: str, window: str, limit: float) -> dict:
        used = self.quota_used(lane, window)
        if used + units > limit:
            return {"ok": False, "reason": f"{lane} quota {used:.2f}+{units:.2f} {unit} over {limit} limit ({window})"}
        cur = self.db.execute("INSERT INTO quota(lane,units,unit,window,status,created_at) VALUES(?,?,?,?,?,?)",
                              (lane, units, unit, window, "held", time.time()))
        self.db.commit()
        return {"ok": True, "quota_id": cur.lastrowid, "used": used + units, "limit": limit}
