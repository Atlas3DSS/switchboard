"""Unit tests for switchboard/tokenrate.py (cross-provider token-rate & verified-progress aggregation)."""
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace

from switchboard import barrier, claims, queues, tokenrate
from switchboard.store import Store, iso_from_epoch


class TokenRateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SB_STATE")
        os.environ["SB_STATE"] = self.tmp.name
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        queues.init(self.store)
        self.store.x(claims.ATTESTS)
        self.hub = SimpleNamespace(s=self.store)
        self.now_s = 1_765_000_800.0  # aligned nicely for 1h/2h buckets

    def tearDown(self):
        self.store.db.close()
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def _make_tree(self):
        # 1. Antigravity: two accounts sharing a symlinked brain/ dir (must NOT double-count!)
        agy1 = os.path.join(self.tmp.name, "agy1")
        agy2 = os.path.join(self.tmp.name, "agy2")
        sid_agy = "11111111-1111-1111-1111-111111111111"
        t_agy = os.path.join(agy1, "brain", sid_agy, ".system_generated", "logs", "transcript.jsonl")
        os.makedirs(os.path.dirname(t_agy), exist_ok=True)
        os.makedirs(agy2, exist_ok=True)
        os.symlink(os.path.join(agy1, "brain"), os.path.join(agy2, "brain"))
        with open(t_agy, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": iso_from_epoch(self.now_s - 600),
                "input_tokens": 1200, "cache_read_tokens": 9000, "output_tokens": 400, "model": "gemini-4-neon-high",
            }) + "\n")
            f.write(json.dumps({
                "type": "PLANNER_RESPONSE", "created_at": iso_from_epoch(self.now_s - 500),
                "input_tokens": 800, "cache_read_tokens": 10000, "output_tokens": 600, "model": "gemini-4-neon-high",
            }) + "\n")
        os.utime(t_agy, (self.now_s, self.now_s))

        # 2. Codex: modern rollout with BOTH token_usage_record and token_count (must count once!)
        codex_dir = os.path.join(self.tmp.name, "codex")
        sid_cx = "22222222-2222-2222-2222-222222222222"
        t_cx = os.path.join(codex_dir, "sessions", "2026", "12", "08", f"rollout-2026-12-08T00-00-00-{sid_cx}.jsonl")
        os.makedirs(os.path.dirname(t_cx), exist_ok=True)
        with open(t_cx, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "session_meta", "payload": {"id": sid_cx, "cwd": "/work/alpha"}}) + "\n")
            f.write(json.dumps({
                "type": "token_usage_record", "timestamp": iso_from_epoch(self.now_s - 300),
                "payload": {"response_id": "resp-1", "usage": {
                    "input_tokens": 10000, "cached_input_tokens": 7000, "output_tokens": 500,
                }},
            }) + "\n")
            # Duplicate event_msg token_count for the same step -> must NOT be double counted
            f.write(json.dumps({
                "type": "event_msg", "timestamp": iso_from_epoch(self.now_s - 300),
                "payload": {"type": "token_count", "info": {
                    "last_token_usage": {"input_tokens": 10000, "cached_input_tokens": 7000, "output_tokens": 500},
                    "total_token_usage": {"input_tokens": 10000, "cached_input_tokens": 7000, "output_tokens": 500},
                }},
            }) + "\n")
        os.utime(t_cx, (self.now_s, self.now_s))

        # 3. Claude: streamed chunks sharing msg.id (must take max output_tokens per msg.id, not double count!)
        cl_dir = os.path.join(self.tmp.name, "claude")
        sid_cl = "33333333-3333-3333-3333-333333333333"
        t_cl = os.path.join(cl_dir, "projects", "-work-beta", f"{sid_cl}.jsonl")
        os.makedirs(os.path.dirname(t_cl), exist_ok=True)
        with open(t_cl, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant", "timestamp": iso_from_epoch(self.now_s - 4000), "cwd": "/work/beta",
                "message": {"id": "msg-1", "model": "claude-opus-5-5", "usage": {
                    "input_tokens": 500, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 20000, "output_tokens": 5,
                }},
            }) + "\n")
            f.write(json.dumps({
                "type": "assistant", "timestamp": iso_from_epoch(self.now_s - 3995), "cwd": "/work/beta",
                "message": {"id": "msg-1", "model": "claude-opus-5-5", "usage": {
                    "input_tokens": 500, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 20000, "output_tokens": 300,
                }},
            }) + "\n")
        os.utime(t_cl, (self.now_s, self.now_s))

        # Register agents in hub.db for authoritative attribution
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,mode,session_id,cwd,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("ag-a", "alpha", "A", "antigravity", "agy-acct-1", "terminal", sid_agy, "/work/alpha", iso_from_epoch(self.now_s - 7200)),
        )
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,mode,session_id,cwd,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("cx-a", "alpha", "C", "codex", "oai", "terminal", sid_cx, "/work/alpha", iso_from_epoch(self.now_s - 7200)),
        )
        self.store.x(
            "INSERT INTO agents(id,project,title,provider,account,mode,session_id,cwd,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("cl-b", "beta", "B", "claude", "cl-acct", "terminal", sid_cl, "/work/beta", iso_from_epoch(self.now_s - 7200)),
        )
        return [
            {"name": "agy-acct-1", "kind": "antigravity", "config_dir": agy1},
            {"name": "agy-acct-2", "kind": "antigravity", "config_dir": agy2},
            {"name": "oai", "kind": "codex", "config_dir": codex_dir},
            {"name": "cl-acct", "kind": "claude", "config_dir": cl_dir},
        ]

    def test_cross_provider_aggregation_dedupe_and_coupled_progress(self):
        accounts = self._make_tree()
        # Add coupled verified progress events: 2 ok attests (+1 failed ignored), 1 queue done, 1 GPU job done (+1 CPU job ignored)
        self.store.x("INSERT INTO attests(id,agent,project,at,claim,ok,checks,failed,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                     ("att-1", "ag-a", "alpha", iso_from_epoch(self.now_s - 400), "c1", 1, 1, 0, ""))
        self.store.x("INSERT INTO attests(id,agent,project,at,claim,ok,checks,failed,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                     ("att-2", "cx-a", "alpha", iso_from_epoch(self.now_s - 250), "c2", 1, 1, 0, ""))
        self.store.x("INSERT INTO attests(id,agent,project,at,claim,ok,checks,failed,detail) VALUES(?,?,?,?,?,?,?,?,?)",
                     ("att-fail", "ag-a", "alpha", iso_from_epoch(self.now_s - 200), "bad", 0, 1, 1, ""))
        self.store.x("INSERT INTO project_queue_events(project,item_id,actor,action,detail,created_at) VALUES(?,?,?,?,?,?)",
                     ("alpha", 1, "ag-a", "done", "ok", iso_from_epoch(self.now_s - 350)))
        self.store.x("INSERT INTO jobs(id,name,project,agent,host,gpu_mib,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     ("job-gpu-1", "bench", "alpha", "ag-a", "rig", 24576, "finished", 0, iso_from_epoch(self.now_s - 900), iso_from_epoch(self.now_s - 300)))
        self.store.x("INSERT INTO jobs(id,name,project,agent,host,gpu_mib,state,exit_code,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     ("job-cpu-1", "lint", "beta", "cl-b", "rig", 0, "finished", 0, iso_from_epoch(self.now_s - 900), iso_from_epoch(self.now_s - 300)))

        res = tokenrate.aggregate(self.hub, hours=4, bucket_hours=2, now_s=self.now_s, accounts_override=accounts)
        self.assertEqual(res["coverage_status"], "COMPLETE")
        self.assertEqual(res["partial_reasons"], [])
        for p in ("antigravity", "codex", "claude"):
            self.assertEqual(res["provider_coverage"][p]["status"], "OK")

        # Exact sums:
        # Antigravity (deduped across symlinked agy1/agy2!): out=1000, unc_in=2000, steps=2
        # Codex (deduped tur vs tc!): out=500, unc_in=3000, steps=1
        # Claude (deduped msg-1 chunks!): out=300, unc_in=1500, steps=1
        tot = res["totals"]
        self.assertEqual(tot["output_tokens"], 1800)
        self.assertEqual(tot["uncached_input_tokens"], 6500)
        self.assertEqual(tot["steps"], 4)
        self.assertEqual(tot["output_tokens_per_step"], 450.0)
        self.assertEqual(tot["attest_receipts"], 2)
        self.assertEqual(tot["queue_done"], 1)
        self.assertEqual(tot["gpu_jobs_done"], 1)

        by_p = {x["project"]: x for x in res["by_project"]}
        self.assertEqual(by_p["alpha"]["output_tokens"], 1500)
        self.assertEqual(by_p["alpha"]["uncached_input_tokens"], 5000)
        self.assertEqual(by_p["alpha"]["steps"], 3)
        self.assertEqual(by_p["alpha"]["output_tokens_per_step"], 500.0)
        self.assertEqual(by_p["alpha"]["attest_receipts"], 2)
        self.assertEqual(by_p["alpha"]["queue_done"], 1)
        self.assertEqual(by_p["alpha"]["gpu_jobs_done"], 1)
        self.assertEqual(by_p["beta"]["output_tokens"], 300)
        self.assertEqual(by_p["beta"]["gpu_jobs_done"], 0)

    def test_unreadable_provider_flags_partial_and_barrier_allows_read(self):
        accounts = self._make_tree()
        accounts.append({"name": "broken-claude", "kind": "claude", "config_dir": os.path.join(self.tmp.name, "missing-dir")})
        res = tokenrate.aggregate(self.hub, hours=4, bucket_hours=1, now_s=self.now_s, accounts_override=accounts)
        self.assertEqual(res["coverage_status"], "PARTIAL")
        self.assertEqual(res["provider_coverage"]["claude"]["status"], "PARTIAL")
        self.assertTrue(any("broken-claude" in r for r in res["partial_reasons"]))
        self.assertTrue(barrier.agent_may("GET", "/api/tokenrate", project="alpha"))

    def test_subsecond_timestamp_inside_window_is_not_dropped(self):
        cl_dir = os.path.join(self.tmp.name, "claude-subsec")
        t_cl = os.path.join(cl_dir, "projects", "example", "session.jsonl")
        os.makedirs(os.path.dirname(t_cl), exist_ok=True)
        rows = [
            {"type": "assistant", "timestamp": "2025-06-01T11:00:00.250Z",
             "message": {"id": "msg_out", "usage": {"input_tokens": 2, "output_tokens": 5}}},
            {"type": "assistant", "timestamp": "2025-06-01T11:00:00.750Z",
             "message": {"id": "msg_in_1", "usage": {"input_tokens": 3, "output_tokens": 13}}},
            {"type": "assistant", "timestamp": "2025-06-01T11:30:00.000Z",
             "message": {"id": "msg_in_2", "usage": {"input_tokens": 3, "output_tokens": 7}}},
        ]
        with open(t_cl, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        now_s = datetime.fromisoformat("2025-06-01T12:00:00.500+00:00").timestamp()
        os.utime(t_cl, (now_s, now_s))
        res = tokenrate.aggregate(
            self.hub, hours=1, bucket_hours=1, now_s=now_s,
            accounts_override=[{"kind": "claude", "name": "local", "config_dir": cl_dir}],
        )
        self.assertEqual(res["provider_coverage"]["claude"]["files_scanned"], 1)
        self.assertEqual(res["totals"]["steps"], 2)
        self.assertEqual(res["totals"]["output_tokens"], 20)

    def test_bracketed_account_dir_is_discovered_without_glob_misfire(self):
        cl_dir = os.path.join(self.tmp.name, "config[work]")
        t_cl = os.path.join(cl_dir, "projects", "example", "session.jsonl")
        os.makedirs(os.path.dirname(t_cl), exist_ok=True)
        now_s = datetime.fromisoformat("2025-06-01T12:00:00+00:00").timestamp()
        with open(t_cl, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "type": "assistant", "timestamp": "2025-06-01T11:30:00Z",
                "message": {"id": "m1", "usage": {"input_tokens": 4, "output_tokens": 19}},
            }) + "\n")
        os.utime(t_cl, (now_s, now_s))
        res = tokenrate.aggregate(
            self.hub, hours=1, bucket_hours=1, now_s=now_s,
            accounts_override=[{"kind": "claude", "name": "local", "config_dir": cl_dir}],
        )
        self.assertEqual(res["coverage_status"], "COMPLETE")
        self.assertEqual(res["provider_coverage"]["claude"]["files_scanned"], 1)
        self.assertEqual(res["totals"]["output_tokens"], 19)

    def test_codex_out_of_window_token_usage_record_does_not_suppress_in_window_token_count(self):
        codex_dir = os.path.join(self.tmp.name, "codex-mixed")
        sid = "00000000-0000-4000-8000-000000000001"
        t_cx = os.path.join(codex_dir, "sessions", "2025", "06", "01", f"rollout-2025-06-01T09-00-00-{sid}.jsonl")
        os.makedirs(os.path.dirname(t_cx), exist_ok=True)
        now_s = datetime.fromisoformat("2025-06-01T12:00:00+00:00").timestamp()
        rows = [
            {"timestamp": "2025-06-01T09:30:00Z", "type": "token_usage_record",
             "payload": {"response_id": "resp_prior", "usage": {"input_tokens": 15, "cached_input_tokens": 0, "output_tokens": 7}}},
            {"timestamp": "2025-06-01T11:30:00Z", "type": "event_msg",
             "payload": {"type": "token_count", "info": {
                 "last_token_usage": {"input_tokens": 40, "cached_input_tokens": 5, "output_tokens": 11},
                 "total_token_usage": {"input_tokens": 55, "cached_input_tokens": 5, "output_tokens": 18},
             }}},
        ]
        with open(t_cx, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        os.utime(t_cx, (now_s, now_s))
        res = tokenrate.aggregate(
            self.hub, hours=1, bucket_hours=1, now_s=now_s,
            accounts_override=[{"kind": "codex", "name": "local", "config_dir": codex_dir}],
        )
        self.assertEqual(res["provider_coverage"]["codex"]["files_scanned"], 1)
        self.assertEqual(res["totals"]["steps"], 1)
        self.assertEqual(res["totals"]["output_tokens"], 11)


if __name__ == "__main__":
    unittest.main()
