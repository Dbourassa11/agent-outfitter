import io, json, os, subprocess, sys, tempfile, time, unittest, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from outfitter.planner import Job, plan
from outfitter.policy import Policy, quote_hash
from outfitter.broker import Broker
from outfitter.state import State
from outfitter.probe import Inventory, GPU
from outfitter.adapters.base import RigSpec, AdapterError
from outfitter.adapters.mock import MockAdapter
from outfitter.adapters.local import LocalAdapter
from outfitter.adapters.runpod import RunPodAdapter
from outfitter.adapters.github_actions import GitHubActionsAdapter
from outfitter.adapters.hf_jobs import HFJobsAdapter, flavor_for
from outfitter.adapters.kaggle import KaggleAdapter
from outfitter.adapters.storage import LocalStore
from outfitter.capability import Index, scan, loadout

ROOT = os.path.dirname(os.path.dirname(__file__))


def broker(tmp=None, **adapters):
    tmp = tmp or tempfile.mkdtemp()
    return Broker(adapters, Policy(), LocalStore(tmp + "/store"),
                  state=State(tmp + "/state.db"), poll_s=0, sleep=lambda s: None,
                  artifact_roots=[tmp]), tmp


class Capability(unittest.TestCase):
    def test_scan_fixture_and_rank(self):
        tmp = tempfile.mkdtemp()
        os.makedirs(tmp + "/skills/video_edit"); os.makedirs(tmp + "/skills/email_send")
        open(tmp + "/skills/video_edit/SKILL.md", "w").write("# Video Edit\nEdit film video clips, lip sync, render.\n")
        open(tmp + "/skills/email_send/SKILL.md", "w").write("# Email\nSend email messages with approval.\n")
        caps = scan([("skill", tmp + "/skills", "SKILL.md")])
        idx = Index(caps)
        top = idx.search("edit video film lip sync", kind="skill")[0]
        self.assertEqual(top["name"], "video_edit")
        lo = loadout("send an email to the client", idx)
        self.assertIn("send", lo["human_gates"])
        self.assertEqual(lo["primary_skill"]["name"], "email_send")

    def test_real_machine_index(self):
        idx = Index(scan())
        counts = idx.counts()
        self.assertGreater(counts.get("skill", 0), 50)
        self.assertGreater(counts.get("connector", 0), 50)
        lo = loadout("lip-sync a music video render on GPU", idx)
        self.assertEqual(lo["compute"]["kind"], "video")
        self.assertTrue(lo["primary_skill"])


class PolicyState(unittest.TestCase):
    def test_runpod_pod_allowed_now(self):
        self.assertTrue(Policy().check("runpod-pod", 0.5, 0)["allowed"])

    def test_approval_bound_single_use(self):
        st = State(":memory:")
        aid = st.create_approval("hashA", 2.0)
        self.assertFalse(st.consume_approval(aid, "hashB", 1.0)["ok"])   # wrong quote
        self.assertFalse(st.consume_approval(aid, "hashA", 3.0)["ok"])   # over max
        self.assertTrue(st.consume_approval(aid, "hashA", 1.5)["ok"])
        self.assertFalse(st.consume_approval(aid, "hashA", 1.0)["ok"])   # reuse

    def test_holds_count_against_daily_cap(self):
        b, _ = broker(fal=MockAdapter("fal", usd_per_hr=4.0))
        # worst case $4 each: first needs approval, approve it, second+... cap $25
        spec = RigSpec("H100", max_runtime_s=3600)
        qh = quote_hash("fal", spec.__dict__, 4.0)
        aid = b.state.create_approval(qh, 4.0)
        self.assertEqual(b.provision("fal", spec, aid)["status"], "PROVISIONING")
        self.assertGreaterEqual(b.state.spent_or_held_today(), 4.0)

    def test_ledger_hash_chain_and_tamper(self):
        st = State(":memory:")
        st.log("provision", {"rig_id": "r1"}); st.log("release", {"rig_id": "r1", "actual_usd": 0.1})
        self.assertTrue(st.verify_ledger()["ok"])
        st.db.execute("UPDATE ledger SET payload_json='{}' WHERE seq=1"); st.db.commit()
        self.assertFalse(st.verify_ledger()["ok"])


class BrokerFlow(unittest.TestCase):
    def test_run_happy_and_release_settles(self):
        b, tmp = broker(fal=MockAdapter("fal", boot_polls=1))
        art = os.path.join(tmp, "out.png"); open(art, "wb").write(b"png")
        r = b.run(Job("image", 30), [["python", "gen.py"]], artifacts=[art], max_runtime_s=600)
        self.assertEqual(r["status"], "succeeded")
        self.assertEqual(b.live, {})
        self.assertTrue(b.state.verify_ledger()["ok"])

    def test_awaiting_approval_carries_quote_hash(self):
        b, _ = broker(fal=MockAdapter("fal", usd_per_hr=4.5))
        r = b.run(Job("video", 60), [["x"]], max_runtime_s=3600)
        self.assertEqual(r["status"], "awaiting_approval")
        self.assertIn("quote_hash", r)
        aid = b.state.create_approval(r["quote_hash"], r["worst_case_usd"])
        r2 = b.run(Job("video", 60), [["x"]], approval_id=aid, max_runtime_s=3600)
        self.assertEqual(r2["status"], "succeeded")

    def test_release_failure_keeps_rig_tracked(self):
        m = MockAdapter("fal", usd_per_hr=0.5, fail_release=True)
        b, _ = broker(fal=m)
        pr = b.provision("fal", RigSpec("H100", max_runtime_s=600))
        rel = b.release(pr["rig_id"])
        self.assertEqual(rel["status"], "release_failed")
        self.assertIn(pr["rig_id"], b.live)  # never orphaned silently

    def test_restart_recovers_live_rigs(self):
        tmp = tempfile.mkdtemp()
        b, _ = broker(tmp, fal=MockAdapter("fal", usd_per_hr=0.5))
        pr = b.provision("fal", RigSpec("H100", max_runtime_s=600))
        b2, _ = broker(tmp, fal=MockAdapter("fal", usd_per_hr=0.5))
        self.assertIn(pr["rig_id"], b2.live)

    def test_fallback_and_step_failure_release(self):
        b, _ = broker(fal=MockAdapter("fal", fail_provision=True),
                      modal=MockAdapter("modal", boot_polls=1))
        r = b.run(Job("image", 30, weight_cost=0), [["echo", "hi"]], max_runtime_s=300)
        self.assertEqual(r["status"], "succeeded")
        b2, _ = broker(fal=MockAdapter("fal", fail_exec=True, boot_polls=1))
        r2 = b2.run(Job("video", 60), [["render"]], max_runtime_s=600)
        self.assertEqual(r2["status"], "step_failed")
        self.assertEqual(b2.live, {})


class NoCostAdapters(unittest.TestCase):
    def test_local_rig_zero_cost(self):
        b, _ = broker(local=LocalAdapter())
        pr = b.provision("local", RigSpec(gpu="cpu", max_runtime_s=60))
        self.assertEqual(pr["usd_per_hr"], 0.0)
        h = b.live[pr["rig_id"]]
        r = b.adapters["local"].exec(h, [sys.executable, "-c", "print(6*7)"])
        self.assertEqual(r.stdout.strip(), "42")
        self.assertEqual(b.release(pr["rig_id"])["actual_usd"], 0.0)

    def test_github_actions_contract(self):
        calls = []
        def opener(req, timeout=30):
            calls.append((req.method, req.full_url))
            body = b'{"workflow_runs":[{"id":99}]}' if "runs?" in req.full_url else b""
            return FakeResp(body)
        a = GitHubActionsAdapter(repo="o/r", token="t", opener=opener)
        h = a.provision(RigSpec("cpu", request_id="req1"))
        self.assertEqual(a.quote(h.spec), 0.0)
        a.exec(h, ["echo", "hi"])
        self.assertEqual(h.meta["run_id"], 99)
        self.assertTrue(any("dispatches" in u for _, u in calls))

    def test_hf_jobs_contract(self):
        self.assertEqual(flavor_for("L40S (l40sx1)"), "l40sx1")
        seen = {}
        class FakeJob: id, url = "job1", "https://huggingface.co/jobs/job1"
        class FakeHub:
            @staticmethod
            def run_job(**kw): seen.update(kw); return FakeJob()
            @staticmethod
            def cancel_job(**kw): seen["cancelled"] = kw
        a = HFJobsAdapter(token="t", hub=FakeHub)
        h = a.provision(RigSpec("L40S (l40sx1)", max_runtime_s=1800, request_id="r1"))
        a.exec(h, ["python", "train.py"])
        self.assertEqual(seen["flavor"], "l40sx1")
        self.assertEqual(seen["timeout"], 1800)          # timeout = spend cap
        self.assertEqual(seen["labels"], {"outfitter": "r1"})
        a.release(h); self.assertIn("cancelled", seen)


class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): pass


class RunPodFixed(unittest.TestCase):
    def test_mounts_object_shape(self):
        body = RunPodAdapter(api_key="k").build_create_body(
            RigSpec("NVIDIA H100 80GB HBM3", volume_id="vol1"))
        self.assertEqual(body["mounts"], {"network": [{"volumeId": "vol1", "path": "/workspace"}]})

    def test_post_never_retried(self):
        calls = []
        def opener(req, timeout=60):
            calls.append(req.method)
            raise urllib.error.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(b"boom"))
        a = RunPodAdapter(api_key="k", opener=opener)
        with self.assertRaises(AdapterError):
            a.provision(RigSpec("NVIDIA H100 80GB HBM3"))
        self.assertEqual(calls, ["POST"])  # exactly once: no duplicate billed pod

    def test_exec_cap_refused(self):
        a = RunPodAdapter(api_key="k")
        from outfitter.adapters.base import RigHandle
        h = RigHandle("runpod-pod", "p1", RigSpec("NVIDIA H100 80GB HBM3"))
        with self.assertRaises(AdapterError):
            a.exec(h, ["render"], timeout_s=600)


class PlannerV03(unittest.TestCase):
    def test_disk_constraint_and_pareto(self):
        inv = Inventory("t", "Linux", 16, 64, 48, [], [], [])
        r = plan(Job("video", 600, disk_gb=99999), inv)
        self.assertEqual(r["recommendations"], [])
        r2 = plan(Job("video", 600), inv, top=10)
        self.assertTrue(any(c["pareto"] for c in r2["recommendations"]))
        self.assertTrue(all(c["lane"] in ("rig", "job") for c in r2["recommendations"]))

    def test_hf_jobs_in_catalog(self):
        inv = Inventory("t", "Linux", 16, 64, 48, [], [], [])
        r = plan(Job("llm", 600, providers=["hf-jobs"]), inv)
        self.assertTrue(r["recommendations"])
        self.assertTrue(all(c["target"] == "hf-jobs" for c in r["recommendations"]))


class McpV03(unittest.TestCase):
    def test_stdio_roundtrip(self):
        tmp = tempfile.mkdtemp()
        env = {**os.environ, "OUTFITTER_STATE": tmp + "/s.db", "OUTFITTER_STORE": tmp + "/store",
               "OUTFITTER_POLL_S": "0"}
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
                "name": "loadout_plan", "arguments": {"task": "render a music video on GPU"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "rig_quote", "arguments": {
                    "job": {"kind": "video", "ref_seconds": 600}, "max_runtime_s": 1800}}},
        ]
        p = subprocess.run([sys.executable, "-m", "outfitter.mcp_server"], cwd=ROOT, env=env,
                           input="\n".join(json.dumps(m) for m in msgs) + "\n",
                           capture_output=True, text=True, timeout=60)
        out = [json.loads(l) for l in p.stdout.strip().splitlines()]
        self.assertEqual(out[0]["result"]["protocolVersion"], "2025-11-25")
        tools = out[1]["result"]["tools"]
        self.assertEqual(len(tools), 13)
        self.assertTrue(all("annotations" in t for t in tools))
        self.assertEqual(out[2]["result"]["structuredContent"]["compute"]["kind"], "video")
        self.assertTrue(out[3]["result"]["structuredContent"]["recommendations"])


if __name__ == "__main__":
    unittest.main()


class KaggleQuota(unittest.TestCase):
    def test_kaggle_contract(self):
        calls = []
        def opener(req, timeout=60):
            calls.append((req.method, req.full_url, req.headers.get("Authorization", "")[:6]))
            return FakeResp(b'{"status":"running"}' if "status" in req.full_url else b'{}')
        a = KaggleAdapter(username="david", key="k", opener=opener)
        h = a.provision(RigSpec("T4", request_id="r9"))
        a.exec(h, ["-c", "print(1)"])
        self.assertEqual(a.status(h), "RUNNING")
        self.assertTrue(any("kernels/push" in u for _, u, _ in calls))
        self.assertEqual(a.quote(h.spec), 0.0)

    def test_quota_ledger_hard_stop(self):
        st = State(":memory:")
        self.assertTrue(st.quota_reserve("kaggle", 20, "gpu_hr", "2026-W52", 30)["ok"])
        self.assertFalse(st.quota_reserve("kaggle", 15, "gpu_hr", "2026-W52", 30)["ok"])
        self.assertTrue(st.quota_reserve("kaggle", 10, "gpu_hr", "2026-W52", 30)["ok"])
