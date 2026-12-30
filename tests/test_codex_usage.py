"""Unit tests for Codex live usage merging (oai-live.json), auth.json tier detection, and change-triggered wham/usage refresh."""
import base64
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

from switchboard import accounts, discovery


def _fake_jwt(claims):
    hdr = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"{hdr}.{body}.sig"


class CodexUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sb-codex-usage-")
        self.plan_cache = os.path.join(self.tmp, "cache")
        self.codex_home = os.path.join(self.tmp, "codex")
        os.makedirs(self.plan_cache, exist_ok=True)
        os.makedirs(self.codex_home, exist_ok=True)
        self.usage_path = os.path.join(self.plan_cache, "usage.json")
        self.live_path = os.path.join(self.plan_cache, "oai-live.json")
        self.auth_path = os.path.join(self.codex_home, "auth.json")
        self.acct = {"name": "oai", "kind": "codex", "email": "test@example.com", "config_dir": self.codex_home}
        accounts._LAST_CODEX_DIRECT_POLL.clear()

    def tearDown(self):
        accounts._LAST_CODEX_DIRECT_POLL.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_auth(self, plan_type="promax", mtime=None):
        tok = _fake_jwt({"email": "test@example.com", "https://api.openai.com/auth": {"chatgpt_plan_type": plan_type}})
        with open(self.auth_path, "w", encoding="utf-8") as f:
            json.dump({"tokens": {"access_token": "tok-123", "account_id": "acct-1", "id_token": tok}}, f)
        if mtime is not None:
            os.utime(self.auth_path, (mtime, mtime))

    def test_usage_merges_newer_oai_live_and_auth_plan_tier_immediately(self):
        now_s = time.time()
        with open(self.usage_path, "w", encoding="utf-8") as f:
            json.dump({"plans": {"oai": {
                "limits": [{"label": "wk", "used": 51, "resets": int(now_s + 86400), "scoped": False}],
                "tier": "pro", "fetched": now_s - 200, "read_at": now_s - 200,
            }}}, f)
        with open(self.live_path, "w", encoding="utf-8") as f:
            json.dump({
                "limits": [{"label": "wk", "used": 0, "resets": int(now_s + 7 * 86400), "scoped": False}],
                "tier": "pro", "fetched": now_s - 10, "read_at": now_s - 10,
            }, f)
        self._write_auth(plan_type="promax", mtime=now_s - 600)  # even if auth.json is older than cache, tier stays authoritative

        with mock.patch.object(accounts, "USAGE", self.usage_path), \
             mock.patch.object(discovery, "accounts", return_value=[self.acct]):
            u = accounts.usage()["oai"]

        self.assertEqual(u["tier"], "promax")
        self.assertEqual(u["limits"][0]["used"], 0)
        self.assertFalse(u["stale"])

    def test_refresh_codex_triggers_on_auth_or_live_update_and_respects_cooldown(self):
        now_s = time.time()
        with open(self.usage_path, "w", encoding="utf-8") as f:
            json.dump({"plans": {"oai": {
                "limits": [{"label": "wk", "used": 51, "resets": int(now_s + 86400), "scoped": False}],
                "tier": "pro", "fetched": now_s - 100, "read_at": now_s - 100,
            }}}, f)
        # Old auth.json (mtime < fetched) + no oai-live.json -> 0 network calls
        self._write_auth(plan_type="pro", mtime=now_s - 500)
        calls = []

        def fake_urlopen(req, timeout=15):
            calls.append(req.full_url)
            payload = {
                "plan_type": "promax",
                "rate_limit": {"primary_window": {"limit_window_seconds": 604800, "used_percent": 0, "reset_at": int(now_s + 604800)}},
                "credits": {"balance": "0", "unlimited": False},
            }
            return io.BytesIO(json.dumps(payload).encode("utf-8"))

        with mock.patch.object(accounts, "USAGE", self.usage_path), \
             mock.patch.object(discovery, "accounts", return_value=[self.acct]):
            r0 = accounts.refresh_codex(force=False, now_s=now_s, urlopen_fn=fake_urlopen)
            self.assertEqual(r0, [])
            self.assertEqual(calls, [])

            # Now auth.json updates (account upgraded -> mtime > fetched) -> immediately pulses wham/usage!
            self._write_auth(plan_type="promax", mtime=now_s - 5)
            r1 = accounts.refresh_codex(force=False, now_s=now_s, urlopen_fn=fake_urlopen)
            self.assertEqual(r1, ["oai"])
            self.assertEqual(len(calls), 1)
            cache = json.load(open(self.usage_path))
            self.assertEqual(cache["plans"]["oai"]["tier"], "promax")
            self.assertEqual(cache["plans"]["oai"]["limits"][0]["used"], 0)

            # Second call immediately after (even if live advances) respects cooldown -> 0 extra calls!
            with open(self.live_path, "w", encoding="utf-8") as f:
                json.dump({"limits": [], "read_at": now_s + 1, "fetched": now_s + 1}, f)
            r2 = accounts.refresh_codex(force=False, now_s=now_s + 2, urlopen_fn=fake_urlopen)
            self.assertEqual(r2, [])
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
