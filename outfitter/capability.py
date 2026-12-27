"""Capability plane: discover, index and recommend everything an agent can
actually use — skills, connectors, docs, declared tool namespaces — and turn a
task description into a loadout (primary skill, supporting skills, connectors,
tool namespaces, human gates, compute need, acceptance checks).

This is the legitimate form of "unlocking hidden tools": most of the surface
(130 skills, 368 connectors on the reference machine) is never in context at
once. The outfitter indexes it all, ranks it per task, and prepares the brief.
It grants no authority: runtime approvals, spend/publish/send gates and the
human's tap remain exactly where they were. Stdlib only.
"""
from __future__ import annotations
import json, math, os, re
from collections import Counter
from dataclasses import dataclass, field, asdict

TOKEN = re.compile(r"[a-z0-9][a-z0-9\-]{1,}")
STOP = set("the and for with from that this into your you are use using used via per "
            "all any can will not its their then than when what how who our out get "
            "one two new first read write".split())

# Gate detection: capabilities whose use can spend, publish, send, delete or
# sign up. A loadout naming one must surface the human tap explicitly.
GATES = {
    "spend": r"\b(pay|payment|purchase|buy|checkout|spend|billing|charge|order)\b",
    "publish": r"\b(publish|post|upload|deploy|release|share publicly)\b",
    "send": r"\b(send|email|message|call|text)\b",
    "delete": r"\b(delete|trash|remove permanently|cancel)\b",
    "signup": r"\b(sign ?up|register|create account|subscribe)\b",
    "approval": r"\b(approval|approve|permission|consent)\b",
}

# Declared tool namespaces. A standalone process cannot enumerate the host
# runtime's tool list, so these are declared, not discovered; the runtime
# remains the authority. Keywords drive loadout suggestions only.
TOOL_NAMESPACES = [
    ("browser", "web browse website sign-in checkout forms live page"),
    ("media", "generate image video edit picture animate icon artwork"),
    ("avatar", "avatar self image profile character"),
    ("artifact", "space web app document deck spreadsheet dashboard report"),
    ("subagent", "delegate parallel workers fan out background research build"),
    ("cron", "schedule reminder recurring watch periodic check"),
    ("tracking", "track reservation delivery commitment deadline follow-up"),
    ("user_goal", "goal long-term outcome progress"),
    ("chat", "side chat group message worker contact"),
    ("device", "phone paired device contacts calendar texts"),
    ("map", "directions travel time distance place coordinates"),
    ("phone", "call business phone reservation appointment"),
    ("shopping", "product buy compare price cart marketplace"),
    ("social", "social search posts trends instagram facebook threads"),
    ("voice", "voice call speaking voice preview"),
    ("wallet", "payment method card wallet checkout approval"),
    ("widget", "card chart picker interactive list map agenda"),
    ("workflow", "multi-agent automation sweep audit repeatable pipeline"),
    ("feed", "feed posts newspaper briefing"),
    ("idea", "ideas inspiration starter"),
    ("mail", "muse mail mailbox forward email"),
    ("credentials", "login password api key secure vault sign-in"),
    ("permissions", "approval permission preapprove pending"),
]

# Task -> compute workload inference for the rig planner.
WORKLOADS = [
    ("video", r"\b(video|film|render|lip[- ]?sync|animation|diffusion clip)\b", 40),
    ("image", r"\b(image|photo|picture|poster|thumbnail|sdxl|flux)\b", 12),
    ("audio", r"\b(audio|song|music|tts|voice clone|transcri|whisper|stem)\b", 8),
    ("llm", r"\b(llm|fine[- ]?tun|train|inference|embedding|model)\b", 24),
    ("render3d", r"\b(blender|3d|path trac|cycles)\b", 16),
    ("compute", r"\b(simulation|compute|batch|dataset processing)\b", 8),
]

DEFAULT_ROOTS = [
    ("skill", "/opt/muse/skills", "SKILL.md"),
    ("skill", os.path.expanduser("~/workspace/custom-skills"), "SKILL.md"),
    ("connector", "/opt/hatch/connectors", "CONNECTOR.md"),
    ("connector", os.path.expanduser("~/workspace/custom-connectors"), "CONNECTOR.md"),
    ("doc", os.path.expanduser("~/docs"), None),  # flat *.md
]


def tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP and len(t) > 2]


@dataclass
class Capability:
    name: str
    kind: str                 # skill | connector | doc | tool-namespace
    path: str
    title: str = ""
    description: str = ""
    gates: list[str] = field(default_factory=list)
    source: str = "discovered"  # discovered | declared
    _tf: Counter = field(default_factory=Counter, repr=False)

    def public(self) -> dict:
        d = asdict(self); d.pop("_tf", None); return d


def _summarize(path: str, limit: int = 12000) -> tuple[str, str, str]:
    """Title, short description, and weighted index text (title x3, headings
    x2, body x1) so a skill is findable by what its sections actually cover,
    not only its first paragraph."""
    try:
        with open(path, errors="replace") as f:
            text = f.read(limit)
    except OSError:
        return "", "", ""
    title, desc, weighted = "", [], []
    for line in text.splitlines():
        s = line.strip().lstrip("-* ").strip()
        if line.startswith("# "):
            if not title:
                title = line[2:].strip()
            weighted += [line[2:]] * 3
            continue
        if line.startswith("##"):
            weighted += [line.lstrip("# ")] * 2
            continue
        if s and not s.startswith(("<!--", "```", "|", "---")):
            weighted.append(s)
            if sum(len(x) for x in desc) <= 420:
                desc.append(s)
    return title, " ".join(desc)[:420], " ".join(weighted)


def scan(roots=None) -> list[Capability]:
    caps: list[Capability] = []
    for kind, root, fname in (roots or DEFAULT_ROOTS):
        if not os.path.isdir(root):
            continue
        if fname is None:
            entries = [(os.path.splitext(f)[0], os.path.join(root, f))
                       for f in sorted(os.listdir(root)) if f.endswith(".md")]
        else:
            entries = []
            for d in sorted(os.listdir(root)):
                p = os.path.join(root, d, fname)
                if os.path.isfile(p):
                    entries.append((d, p))
        for name, path in entries:
            title, desc, weighted = _summarize(path)
            hay = f"{name.replace('_', ' ').replace('-', ' ')} {weighted}"
            gates = [g for g, pat in GATES.items() if re.search(pat, hay.lower())]
            c = Capability(name=name, kind=kind, path=path, title=title or name,
                           description=desc, gates=gates)
            c._tf = Counter(tokens(hay))
            caps.append(c)
    for name, kw in TOOL_NAMESPACES:
        c = Capability(name=name, kind="tool-namespace", path="(runtime)",
                       title=f"{name} tools", description=kw, source="declared")
        c._tf = Counter(tokens(f"{name} {kw}"))
        caps.append(c)
    return caps


class Index:
    """TF-IDF over capability name+title+description; name hits boosted."""

    def __init__(self, caps: list[Capability]):
        self.caps = caps
        df = Counter()
        for c in caps:
            df.update(c._tf.keys())
        n = max(len(caps), 1)
        self.idf = {t: math.log(1 + n / (1 + d)) for t, d in df.items()}

    def search(self, query: str, kind: str | None = None, top: int = 8) -> list[dict]:
        q = Counter(tokens(query))
        scored = []
        for c in self.caps:
            if kind and c.kind != kind:
                continue
            score = 0.0
            name_toks = set(tokens(c.name.replace("_", " ").replace("-", " ")))
            for t, qn in q.items():
                if t in c._tf:
                    score += qn * (1 + math.log(c._tf[t])) * self.idf.get(t, 1.0)
                if t in name_toks:
                    score += 3.0 * self.idf.get(t, 1.0)
            if score > 0:
                scored.append((round(score, 3), c))
        scored.sort(key=lambda x: -x[0])
        return [{**c.public(), "score": s} for s, c in scored[:top]]

    def counts(self) -> dict:
        return dict(Counter(c.kind for c in self.caps))


def infer_workload(task: str) -> dict | None:
    low = task.lower()
    for kind, pat, vram in WORKLOADS:
        if re.search(pat, low):
            return {"kind": kind, "vram_gb": vram,
                    "note": "VRAM floor is an estimate; confirm model + resolution before quoting spend."}
    return None


def loadout(task: str, index: Index | None = None) -> dict:
    """Build the agent loadout for a task: what to read first, what to wire,
    which human gates apply, and whether external compute is needed."""
    idx = index or Index(scan())
    skills = idx.search(task, kind="skill", top=4)
    connectors = idx.search(task, kind="connector", top=4)
    docs = idx.search(task, kind="doc", top=2)
    tools = idx.search(task, kind="tool-namespace", top=4)
    gates = sorted({g for c in skills + connectors for g in c["gates"]})
    workload = infer_workload(task)
    return {
        "task": task,
        "index_size": idx.counts(),
        "primary_skill": skills[0] if skills else None,
        "supporting_skills": skills[1:],
        "connectors": connectors,
        "tool_namespaces": [t["name"] for t in tools],
        "docs": docs,
        "human_gates": gates,
        "gate_note": ("Any spend/publish/send/delete/signup step needs the human's "
                      "explicit tap; this loadout grants no authority."
                      if gates else "No gated capability matched; still confirm before external actions."),
        "compute": workload,
        "brief_skeleton": {
            "task": task,
            "read_first": [s["path"] for s in skills[:2]] + [c["path"] for c in connectors[:1]],
            "verify_before_acting": [
                "connector connection status (never assume connected)",
                "exact target/account/dates the result depends on",
                "whether a matched skill is preferred for this task kind",
            ],
            "acceptance": [
                "result verified from the actual output, not the tool's claim",
                "failures and open questions surfaced plainly",
                "nothing spent/published/sent without the human's tap",
            ],
        },
    }
