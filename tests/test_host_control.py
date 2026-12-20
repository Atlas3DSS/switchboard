"""Host-control and multi-agent alignment tests (Verified Ledger, Zero-Trust Commit Gate,
Ledger-Backed Compaction, Fractal 5->3->2->1 Branch Search, Continual Learning Retrieval,
and Barrier/HTTP integration). Zero GPUs, zero external API calls.

Run: python3 -m unittest tests.test_host_control -v
"""
import hashlib
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbhostctl-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_WORKSPACE"] = os.path.join(TMP, "ws")
os.makedirs(os.environ["SB_WORKSPACE"], exist_ok=True)

from switchboard import autoclear, barrier, branches, chains, claims, handoff, helpers, ledger, memory, omni, rewind  # noqa: E402
from switchboard import hub as hub_mod  # noqa: E402
from switchboard.hub import Hub, ThreadingHTTPServer, make_handler  # noqa: E402
from switchboard.store import Store, now  # noqa: E402


class _MiniHub:
    def __init__(self, tmpdir):
        self.s = Store(os.path.join(tmpdir, "hub.db"))
        self.s.upsert_project({"id": "proj_a", "name": "Project A", "cwd": tmpdir, "lead": "lead-a"})
        self.s.add_agent({
            "id": "lead-a", "project": "proj_a", "title": "Lead A", "provider": "claude",
            "account": "one", "model": "claude-opus-5-5", "mode": "terminal",
            "session_id": "sid-1", "cwd": tmpdir, "state": "idle",
        })


class VerifiedLedgerTests(unittest.TestCase):
    def setUp(self):
        self.scope = f"ledger-{os.urandom(4).hex()}"

    def test_hash_chain_supersede_revoke_and_tamper_detection(self):
        e1 = ledger.append_entry(self.scope, "fact", "python.version", {"value": "3.12"}, label="Python 3.12")
        e2 = ledger.append_entry(self.scope, "constraint", "deps", {"value": "stdlib only"}, label="stdlib only")
        e3 = ledger.supersede_entry(self.scope, e1["id"], {"value": "3.13"}, label="Python 3.13")
        self.assertEqual(e1["sequence"], 1)
        self.assertEqual(e2["sequence"], 2)
        self.assertEqual(e3["sequence"], 3)
        self.assertEqual(e3["version"], 2)
        self.assertEqual(e2["prev_hash"], e1["entry_hash"])
        self.assertEqual(e3["prev_hash"], e2["entry_hash"])

        chk = ledger.verify_chain(self.scope)
        self.assertTrue(chk["ok"], chk)
        self.assertEqual(chk["head_seq"], 3)

        st = ledger.materialized_state(self.scope)
        self.assertEqual(len(st["facts"]), 1)
        self.assertEqual(st["facts"][0]["data"]["value"], "3.13")
        self.assertEqual(st["superseded_count"], 1)

        # Monotonic revoke keeps chain intact while removing entry from active materialized state
        rev = ledger.revoke_entry(self.scope, e2["id"], reason="policy updated", actor="owner")
        self.assertEqual(rev["entry_type"], "revoke")
        st2 = ledger.materialized_state(self.scope)
        self.assertEqual(len(st2["constraints"]), 0)
        self.assertTrue(ledger.verify_chain(self.scope)["ok"])
        self.assertEqual(len(ledger.read_entries(self.scope)), 4)

        # Tampering with any line breaks verify_chain
        p = ledger.ledger_path(self.scope)
        with open(p, encoding="utf-8") as f:
            lines = f.readlines()
        tampered = json.loads(lines[0])
        tampered["data"]["value"] = "2.7"
        lines[0] = json.dumps(tampered) + "\n"
        with open(p, "w", encoding="utf-8") as f:
            f.writelines(lines)
        broken = ledger.verify_chain(self.scope)
        self.assertFalse(broken["ok"])
        self.assertTrue(any("tampered" in err for err in broken["errors"]))

    def test_deterministic_compact_render_and_omni_compat(self):
        ledger.append_entry(self.scope, "constraint", "no_pip", {"value": "stdlib only"})
        for i in range(20):
            ledger.append_entry(self.scope, "fact", f"fact_{i}", {"value": f"verified value number {i} " + ("x" * 60)})
        ledger.record_observation(self.scope, "obs_unverified", {"note": "DO NOT LEAK UNVERIFIED"})

        r1 = ledger.render_verified_state(self.scope, max_tokens=200)
        r2 = ledger.render_verified_state(self.scope, max_tokens=200)
        self.assertEqual(r1, r2)
        self.assertLessEqual(len(r1), 200 * 4 + 40)
        self.assertIn("VERIFIED LEDGER", r1)
        self.assertIn("stdlib only", r1)
        self.assertNotIn("DO NOT LEAK UNVERIFIED", r1)

        # omni.append_ledger stays backward-compatible and hash-chained
        cp = omni.append_ledger(self.scope, "checkpoint-1", "item-1", verification="verified")
        self.assertIn("entry_hash", cp)
        self.assertTrue(ledger.verify_chain(self.scope)["ok"])
        self.assertEqual(omni.read_ledger(self.scope)[-1]["item_id"], "item-1")


class ZeroTrustCommitGateTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.hub = _MiniHub(self.dir)
        self.scope = f"gate-{os.urandom(4).hex()}"

    def test_verified_proposal_commits_atomically_with_vl_receipt(self):
        art = os.path.join(self.dir, "result.txt")
        payload = b"verified experiment output\n"
        with open(art, "wb") as f:
            f.write(payload)
        sha = hashlib.sha256(payload).hexdigest()

        # Insert a real finished job in hub.db
        self.hub.s.x(
            "INSERT INTO jobs(id,name,project,agent,host,cwd,argv,state,exit_code,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("job-1129090000-abcdef", "unit", "proj_a", "lead-a", None, self.dir,
             json.dumps(["python3", "-c", "print('ok')"]), "finished", 0, now()),
        )

        res = claims.verify_proposal(
            self.hub,
            self.scope,
            {
                "claim": "artifact and unit check passed",
                "files": [{"path": art, "sha256": sha}],
                "commands": [{"argv": [sys.executable, "-c", "print('PASS_OK')"], "expect_exit": 0, "must_contain": "PASS_OK"}],
                "jobs": [{"id": "job-1129090000-abcdef", "require_finished": True}],
                "mutations": {
                    "facts": [{"key": "build.status", "value": "green"}],
                    "constraints": [{"key": "api.compat", "value": "keep v1 fields"}],
                    "repairs": [{"error_signature": "ImportError: foo", "fix_rule": "import from bar", "tags": ["import"]}],
                    "winners": [{"task_id": "t-1", "summary": "stdlib parser passes all tests", "score": 0.98, "tags": ["parser"]}],
                },
            },
            actor="helper-1",
        )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["receipt"].startswith("vl-"))
        self.assertTrue(ledger.verify_chain(self.scope)["ok"])

        st = ledger.materialized_state(self.scope)
        self.assertEqual(len(st["artifacts"]), 1)
        self.assertEqual(st["artifacts"][0]["data"]["sha256"], sha)
        self.assertEqual(len(st["facts"]), 1)
        self.assertEqual(len(st["repairs"]), 1)
        self.assertEqual(len(st["winners"]), 1)
        self.assertEqual(st["repairs"][0]["receipt_id"], res["receipt"])

    def test_forged_or_failing_proposal_rejected_and_isolated(self):
        art = os.path.join(self.dir, "real.txt")
        with open(art, "wb") as f:
            f.write(b"real content")

        # 1. Wrong sha256 + failing command + unverified mutation
        rej = claims.verify_proposal(
            self.hub,
            self.scope,
            {
                "claim": "totally verified trust me",
                "files": [{"path": art, "sha256": "f" * 64}],
                "commands": [{"argv": [sys.executable, "-c", "import sys; sys.exit(2)"], "expect_exit": 0}],
                "mutations": {
                    "facts": [{"key": "fake.fact", "value": "should never commit"}],
                    "repairs": [{"error_signature": "fake", "fix_rule": "poison"}],
                },
            },
            actor="helper-untrusted",
        )
        self.assertFalse(rej["ok"])
        self.assertTrue(rej["receipt"].startswith("rej-"))
        self.assertEqual(rej["committed"], [])
        self.assertEqual(len(rej["failed"]), 2)

        # Parent verified ledger MUST have ZERO entries committed
        self.assertEqual(ledger.read_entries(self.scope), [])
        self.assertEqual(ledger.render_verified_state(self.scope), "")

        # Full rejection audit trail preserved on disk in isolated proposals log
        props = ledger.read_proposals(self.scope)
        self.assertEqual(len(props), 1)
        self.assertEqual(props[0]["status"], "rejected")
        self.assertEqual(props[0]["receipt"], rej["receipt"])

        # 2. Evidence-free mutation from subagent must also be rejected
        rej2 = claims.verify_proposal(
            self.hub,
            self.scope,
            {"claim": "asserting without evidence", "mutations": {"facts": [{"key": "k", "value": "v"}]}},
            actor="helper-2",
        )
        self.assertFalse(rej2["ok"])
        self.assertEqual(ledger.read_entries(self.scope), [])

    def test_helper_finish_enforces_commit_gate_and_tags_unverified(self):
        # Create fake hub with minimal terminals attr for retire()
        class _FakeTerms:
            terms = {}
            def paths(self, aid):
                return {"state": os.path.join(self.dir, "missing.json"), "spec": os.path.join(self.dir, "missing.spec")}
        _FakeTerms.dir = self.dir
        self.hub.t = _FakeTerms()

        # Case A: helper with passing verify_spec commits compact vl-* receipt
        ok_file = os.path.join(self.dir, "ok.txt")
        with open(ok_file, "w") as f:
            f.write("real output")
        self.hub.s.x(helpers.SCHEMA)
        hid1 = "lead-a-helper-111111"
        self.hub.s.add_agent({
            "id": hid1, "project": "proj_a", "title": "h1", "provider": "claude",
            "account": "one", "model": "claude-sonnet-5-5", "mode": "terminal",
            "cwd": self.dir, "state": "idle", "role": "helper",
            "fork_from": json.dumps({"helper_of": "lead-a", "verify_spec": {"scope": self.scope, "files": [ok_file]}}),
        })
        self.hub.s.x("INSERT INTO helpers(id,parent,task,model,deadline,state,created_at) VALUES(?,?,?,?,?,?,?)",
                     (hid1, "lead-a", "produce ok.txt", "claude-sonnet-5-5", now(), "running", now()))
        helpers.finish(self.hub, self.hub.s.one("SELECT * FROM helpers WHERE id=?", (hid1,)), "done", "all set!")
        msg1 = self.hub.s.one("SELECT body FROM messages WHERE client_idem=? OR idem=?", (f"helper-result:{hid1}", f"helper-result:{hid1}"))["body"]
        self.assertIn("[VERIFIED COMMIT vl-", msg1)

        # Case B: helper with failing verify_spec is rejected and isolated
        hid2 = "lead-a-helper-222222"
        self.hub.s.add_agent({
            "id": hid2, "project": "proj_a", "title": "h2", "provider": "claude",
            "account": "one", "model": "claude-sonnet-5-5", "mode": "terminal",
            "cwd": self.dir, "state": "idle", "role": "helper",
            "fork_from": json.dumps({"helper_of": "lead-a", "verify_spec": {"scope": self.scope, "files": [os.path.join(self.dir, "nope.txt")]}}),
        })
        self.hub.s.x("INSERT INTO helpers(id,parent,task,model,deadline,state,created_at) VALUES(?,?,?,?,?,?,?)",
                     (hid2, "lead-a", "produce nope.txt", "claude-sonnet-5-5", now(), "running", now()))
        helpers.finish(self.hub, self.hub.s.one("SELECT * FROM helpers WHERE id=?", (hid2,)), "done", "fabricated!")
        msg2 = self.hub.s.one("SELECT body FROM messages WHERE client_idem=? OR idem=?", (f"helper-result:{hid2}", f"helper-result:{hid2}"))["body"]
        self.assertIn("[COMMIT GATE REJECTED rej-", msg2)

        # Case C: helper with no verify_spec and no vl-* receipt is clearly marked unverified proposal
        hid3 = "lead-a-helper-333333"
        self.hub.s.add_agent({
            "id": hid3, "project": "proj_a", "title": "h3", "provider": "claude",
            "account": "one", "model": "claude-sonnet-5-5", "mode": "terminal",
            "cwd": self.dir, "state": "idle", "role": "helper",
            "fork_from": json.dumps({"helper_of": "lead-a"}),
        })
        self.hub.s.x("INSERT INTO helpers(id,parent,task,model,deadline,state,created_at) VALUES(?,?,?,?,?,?,?)",
                     (hid3, "lead-a", "investigate", "claude-sonnet-5-5", now(), "running", now()))
        helpers.finish(self.hub, self.hub.s.one("SELECT * FROM helpers WHERE id=?", (hid3,)), "done", "looks good")
        msg3 = self.hub.s.one("SELECT body FROM messages WHERE client_idem=? OR idem=?", (f"helper-result:{hid3}", f"helper-result:{hid3}"))["body"]
        self.assertIn("[UNVERIFIED HELPER PROPOSAL", msg3)

    def test_rewind_revokes_entries_without_breaking_chain(self):
        e = ledger.append_entry(self.scope, "fact", "temp.claim", {"value": "bad"})
        revoked = rewind.revoke_ledger_entries(self.scope, [e["id"]], reason="owner rewound")
        self.assertEqual(len(revoked), 1)
        self.assertTrue(ledger.verify_chain(self.scope)["ok"])
        self.assertEqual(len(ledger.materialized_state(self.scope)["facts"]), 0)


class LedgerCompactionTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.s = Store(os.path.join(self.dir, "hub.db"))
        self.proj = f"comp-{os.urandom(4).hex()}"
        self.s.upsert_project({"id": self.proj, "name": "Compaction Test", "cwd": self.dir})

    def test_autoclear_and_handoff_rehydrate_from_verified_ledger(self):
        ledger.append_entry(self.proj, "constraint", "budget", {"value": "max $5/hr"}, receipt_id="vl-11223344")
        ledger.append_entry(self.proj, "fact", "head_commit", {"value": "abc123def"}, receipt_id="vl-11223344")
        self.s.x(claims.ATTESTS)
        self.s.x("INSERT INTO attests(id,agent,project,at,claim,ok,checks,failed,detail) VALUES(?,?,?,?,?,1,1,0,'[]')",
                 ("att-deadbeef", "a-claude", self.proj, now(), "verified migration"))

        for prov, aid in (("claude", "a-claude"), ("codex", "a-codex"), ("antigravity", "a-agy")):
            self.s.add_agent({
                "id": aid, "project": self.proj, "title": aid, "provider": prov,
                "account": "acct1", "model": "claude-opus-5-5", "mode": "terminal",
                "session_id": f"sid-{prov}", "context_tokens": 500_000, "cwd": self.dir,
            })
            ag = self.s.agent(aid)
            # 1. Autoclear reminder injects Verified Ledger + pinned attest receipts
            self.s.set_setting(f"autoclear:{aid}", {"phase": "remind", "tokens": 500_000, "limit": 482_000, "outline": 9})
            note = autoclear.reminder(self.s, ag)
            self.assertIn("VERIFIED LEDGER", note)
            self.assertIn("max $5/hr", note)
            self.assertIn("att-deadbeef", note)
            # 2. Handoff compact_carry injects Verified Ledger for all 3 providers (including Antigravity)
            carry = handoff.compact_carry(self.s, ag, "acct1", "acct2", f"sid-{prov}")
            self.assertIn("VERIFIED LEDGER", carry)
            self.assertIn("abc123def", carry)
            self.assertIn("att-deadbeef", carry)


class FractalBranchSearchTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.hub = _MiniHub(self.dir)
        self.scope = f"branch-{os.urandom(4).hex()}"
        ledger.append_entry(self.scope, "constraint", "perf", {"value": "must beat 0.90"}, receipt_id="vl-00001111")

    def test_fractal_5_3_2_1_frozen_prefix_monotonic_and_repair_extraction(self):
        seen_prefixes = []
        seen_hashes = set()

        def runner(ctx):
            seen_prefixes.append(ctx["frozen_prefix"])
            seen_hashes.add(ctx["prefix_sha256"])
            out_path = os.path.join(ctx["workdir"], f"cand_s{ctx['stage']}_b{ctx['index']}.txt")
            with open(out_path, "w") as f:
                f.write(f"stage={ctx['stage']} idx={ctx['index']}\n")
            return {
                "summary": f"candidate stage {ctx['stage']} idx {ctx['index']}",
                "files": [out_path],
                "fix_rule": "clamp timestep to <= 0.01 before integration" if ctx["stage"] >= 1 else "",
            }

        def verifier(cand, ctx):
            # Stage 0: all 5 fail with NaN divergence -> carries error feedback to Stage 1
            if ctx["stage"] == 0:
                return {"ok": False, "score": 0.1 * ctx["index"], "error_signature": "FloatingPointError: NaN loss",
                        "error_detail": "timestep too large"}
            # Stage 1: branch 1 passes with score 0.95!
            if ctx["stage"] == 1:
                if ctx["index"] == 1:
                    return {"ok": True, "score": 0.95, "summary": "clamped solver converged (0.95)"}
                return {"ok": False, "score": 0.4, "error_signature": "AssertionError: residual"}
            # Stage 2: regression candidate scores lower (0.80) or fails -> monotonic keep must preserve 0.95!
            if ctx["stage"] == 2:
                return {"ok": True, "score": 0.80, "summary": "lower score candidate"}
            # Stage 3: fails -> monotonic keep must STILL preserve Stage 1's 0.95 passing winner!
            return {"ok": False, "score": 0.0, "error_signature": "TimeoutError: late stage"}

        res = chains.run_branch_search(
            self.hub,
            self.scope,
            "stabilize ODE integrator",
            stages=(5, 3, 2, 1),
            runner=runner,
            verifier=verifier,
            base_cwd=self.dir,
            tags=["ode", "numerics"],
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual([s["width"] for s in res["stages"]], [5, 3, 2, 1])
        # All 5+3+2+1 = 11 branches shared ONE byte-identical frozen prefix
        self.assertEqual(len(seen_prefixes), 11)
        self.assertEqual(len(seen_hashes), 1)
        self.assertEqual(len(set(seen_prefixes)), 1)
        self.assertIn("must beat 0.90", seen_prefixes[0])

        # Monotonic commit-or-keep preserved the 0.95 passing winner from stage 1
        self.assertEqual(res["winner"]["stage"], 1)
        self.assertAlmostEqual(res["winner"]["score"], 0.95)
        self.assertTrue(res["commit"]["ok"])
        self.assertTrue(res["commit"]["receipt"].startswith("vl-"))

        # Only winning artifact committed (not the 10 losing branches)
        st = ledger.materialized_state(self.scope)
        self.assertEqual(len(st["artifacts"]), 1)
        self.assertIn("cand_s1_b1.txt", st["artifacts"][0]["data"]["path"])
        # Extracted verified repair committed and retrievable
        self.assertGreaterEqual(len(st["repairs"]), 1)
        self.assertEqual(st["repairs"][0]["data"]["error_signature"], "FloatingPointError: NaN loss")
        self.assertEqual(len(st["winners"]), 1)
        self.assertTrue(ledger.verify_chain(self.scope)["ok"])

    def test_all_failing_search_commits_zero_verified_entries(self):
        before_count = len(ledger.read_entries(self.scope))
        res = branches.run_branch_search(
            self.hub,
            self.scope,
            "impossible task",
            stages=(3, 1),
            runner=lambda ctx: {"summary": "attempt"},
            verifier=lambda cand, ctx: {"ok": False, "score": 0.0, "error_signature": "FailSig: bad"},
            base_cwd=self.dir,
        )
        self.assertFalse(res["ok"])
        self.assertIsNone(res["winner"])
        st = ledger.materialized_state(self.scope)
        # Only an unverified observation was logged; zero winners/repairs/artifacts committed
        self.assertEqual(len(st["winners"]), 0)
        self.assertEqual(len(st["repairs"]), 0)
        self.assertEqual(len(st["artifacts"]), 0)
        self.assertEqual(len(st["observations"]), 1)
        self.assertEqual(len(ledger.read_entries(self.scope)), before_count + 1)


class ContinualLearningRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.scope = f"learn-{os.urandom(4).hex()}"

    def test_verified_retrieval_excludes_unverified_observations(self):
        v = ledger.append_entry(self.scope, "verdict", "test:cuda", {"ok": True, "summary": "passed"}, receipt_id="vl-aa11bb22")
        ledger.record_verified_repair(
            self.scope,
            "CUDA out of memory during gradient checkpointing",
            "set micro_batch=2 and enable activation_checkpointing",
            verdict_id=v["id"],
            tags=["cuda", "oom", "training"],
            receipt_id="vl-aa11bb22",
        )
        ledger.record_verified_winner(
            self.scope,
            "train-v100",
            "bf16 fallback to fp16 with grad scaler on V100 achieved 100% pass",
            score=1.0,
            tags=["v100", "cuda", "training"],
            verdict_id=v["id"],
            receipt_id="vl-aa11bb22",
        )
        # Unverified observation with exact matching keywords MUST NOT be retrieved
        ledger.record_observation(
            self.scope,
            "unverified-cuda-guess",
            {"error_signature": "CUDA out of memory", "fix_rule": "UNVERIFIED_GUESS_DO_NOT_USE"},
            label="CUDA out of memory unverified guess",
        )

        lessons = memory.verified_lessons(self.scope, query="CUDA out of memory training V100", top_k=5)
        self.assertEqual(len(lessons), 2)
        joined = "\n".join(l["line"] for l in lessons)
        self.assertIn("micro_batch=2", joined)
        self.assertIn("fp16 with grad scaler", joined)
        self.assertNotIn("UNVERIFIED_GUESS_DO_NOT_USE", joined)

        rendered = memory.verified_state(self.scope, max_tokens=800, query="CUDA out of memory")
        self.assertIn("VERIFIED REPAIRS:", rendered)
        self.assertIn("VERIFIED WINNERS:", rendered)
        self.assertNotIn("UNVERIFIED_GUESS_DO_NOT_USE", rendered)


class BarrierAndHttpIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=TMP)
        self.hub = Hub(Store(os.path.join(self.dir, "hub.db")))
        self.hub.s.upsert_project({"id": "alpha", "name": "Alpha", "cwd": self.dir})
        self.hub.s.add_agent({
            "id": "alpha-lead", "project": "alpha", "title": "Alpha Lead", "provider": "claude",
            "account": "one", "mode": "terminal", "cwd": self.dir, "state": "idle",
        })
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.hub))
        self.port = self.srv.server_address[1]
        hub_mod.ALLOWED_HOSTS.add(f"127.0.0.1:{self.port}")
        self.base = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "Host": f"127.0.0.1:{self.port}",
                barrier.OWNER_TOKEN_HEADER: self.hub.owner_token,
            },
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode())

    def test_barrier_route_permissions(self):
        # Agents may read/render/verify/lessons/propose and run branches
        self.assertTrue(barrier.agent_may("GET", "/api/ledger/alpha", "alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/ledger/alpha/render", "alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/ledger/alpha/verify", "alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/ledger/alpha/lessons", "alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/ledger/alpha/propose", "alpha"))
        self.assertTrue(barrier.agent_may("POST", "/api/branches", "alpha"))
        self.assertTrue(barrier.agent_may("GET", "/api/branches/br-123", "alpha"))
        # Destructive/monotonic revoke is owner-only for normal project agents
        self.assertFalse(barrier.agent_may("POST", "/api/ledger/alpha/revoke", "alpha"))
        # Maintainer project ("switchboard") retains full access
        self.assertTrue(barrier.agent_may("POST", "/api/ledger/alpha/revoke", "switchboard"))

    def test_http_ledger_and_branch_roundtrip(self):
        scope = f"http-{os.urandom(4).hex()}"
        f1 = os.path.join(self.dir, "artifact.json")
        with open(f1, "w") as f:
            f.write('{"metric": 1.0}\n')
        sha = hashlib.sha256(open(f1, "rb").read()).hexdigest()

        # 1. Propose verified artifact + fact
        code, res = self._req("POST", f"/api/ledger/{scope}/propose", {
            "claim": "http test artifact",
            "files": [{"path": f1, "sha256": sha}],
            "mutations": {"facts": [{"key": "http.ok", "value": "true"}]},
        })
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["receipt"].startswith("vl-"))

        # 2. Verify chain + render state via HTTP
        code, chk = self._req("GET", f"/api/ledger/{scope}/verify")
        self.assertEqual(code, 200)
        self.assertTrue(chk["ok"])
        code, rnd = self._req("GET", f"/api/ledger/{scope}/render?max_tokens=500")
        self.assertEqual(code, 200)
        self.assertIn("http.ok: true", rnd["text"])
        self.assertIn(sha[:12], rnd["text"])

        # 3. Revoke fact via owner-only HTTP route
        code, full = self._req("GET", f"/api/ledger/{scope}")
        fact_id = full["state"]["facts"][0]["id"]
        code, rev = self._req("POST", f"/api/ledger/{scope}/revoke", {"entry_id": fact_id, "reason": "test revoke"})
        self.assertEqual(code, 200)
        self.assertTrue(rev["chain"]["ok"])

        # 4. Run shell-based branch search via POST /api/branches and inspect via GET /api/branches/<id>
        bscript = os.path.join(self.dir, "b.py")
        vscript = os.path.join(self.dir, "v.py")
        with open(bscript, "w") as f:
            f.write(
                "import json, os\n"
                "idx = int(os.environ['SB_BRANCH_INDEX'])\n"
                "p = os.path.join(os.environ['SB_BRANCH_WORKDIR'], f'out_{idx}.txt')\n"
                "open(p, 'w').write(f'val={idx}\\n')\n"
                "print(json.dumps({'summary': f'branch {idx}', 'files': [p]}))\n"
            )
        with open(vscript, "w") as f:
            f.write(
                "import json, os, sys\n"
                "cand = json.loads(sys.stdin.read())\n"
                "ok = 'branch 0' in cand.get('summary', '')\n"
                "print(json.dumps({'ok': ok, 'score': 1.0 if ok else 0.1, 'error_signature': '' if ok else 'wrong_idx'}))\n"
            )
        code, br = self._req("POST", "/api/branches", {
            "scope": scope,
            "task": "pick branch 0",
            "stages": "2,1",
            "branch_cmd": [sys.executable, bscript],
            "verify_cmd": [sys.executable, vscript],
            "cwd": self.dir,
        })
        self.assertEqual(code, 200)
        self.assertTrue(br["ok"], br)
        self.assertTrue(br["commit"]["ok"])
        code, got = self._req("GET", f"/api/branches/{br['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(got["id"], br["id"])


if __name__ == "__main__":
    unittest.main()
