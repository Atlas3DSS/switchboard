"""An idle GPU lease loses its standing: it halves per half-life of idleness, its agent is asked at each halving, and
after three the card is given back. Use restores it; a card nobody can see does not count against the lease."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
TMP = tempfile.mkdtemp(prefix="sb-leasedecay-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_SYSTEMD_USER_DIR"] = os.path.join(TMP, "units")
os.environ["SB_HOSTS"] = os.path.join(TMP, "hosts.json")
os.environ.setdefault("SB_WORKSPACE", os.path.join(TMP, "ws"))

from switchboard import leasedecay  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, iso_from_epoch  # noqa: E402

CFG = {"hosts": [{"name": "homebox", "ssh": None}], "jobs": {"lease_half_life_min": 15}}
LEASE = {"id": "gpu-1", "label": "train", "project": "alpha", "status": "running", "uuid": "GPU-a", "host": "gpu"}


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class LeaseDecayTests(unittest.TestCase):
    def setUp(self):
        self.h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        self.h.s.upsert_project({"id": "alpha", "name": "Alpha"})
        self.h.s.add_agent({"id": "a1", "project": "alpha", "title": "a1", "provider": "claude", "account": "one",
                            "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
        self.t = time.time()

    def probe(self, util, at=None, ok=1):
        doc = {"gpus": [{"uuid": "GPU-a", "index": 4, "util": util}]}
        self.h.s.x("INSERT OR REPLACE INTO hosts (name, doc, probed_at, ok) VALUES ('gpubox', ?, ?, ?)",
                   (json.dumps(doc), iso_from_epoch(at or self.t), ok))

    def run_min(self, minutes, util=0, lease=LEASE, fresh=True):
        did = []
        for _ in range(minutes):
            self.t += 60
            if fresh:
                self.probe(util)
            did += leasedecay.tick(self.h, now=self.t, status={"jobs": [lease]}, cfg=CFG)
        return did

    def test_standing_halves_per_half_life(self):
        self.assertEqual(leasedecay.standing(0, 900), 1.0)
        self.assertEqual(leasedecay.standing(900, 900), 0.5)
        self.assertEqual(leasedecay.standing(2700, 900), 0.125)

    def test_idle_lease_is_asked_at_each_halving_then_released(self):
        with mock.patch.object(leasedecay.placers, "wb_finish", return_value=(True, "")) as fin:
            self.run_min(1)  # first sighting: the clock starts here
            self.assertEqual(self.run_min(14), [])
            self.assertEqual(self.run_min(1), [("gpu-1", "asked")])
            msgs = self.h.s.messages("a1")
            self.assertEqual(len(msgs), 1)  # no hub job: whoever answers for the project is asked
            self.assertIn("conscientious", msgs[0]["body"])
            self.assertIn("50.0%", msgs[0]["body"])
            self.assertEqual(self.run_min(15), [("gpu-1", "asked")])
            self.assertEqual(leasedecay.view(self.h, CFG)["gpu-1"], {"idle_min": 30, "standing": 0.25})
            fin.assert_not_called()
            self.assertEqual(self.run_min(15), [("gpu-1", "released")])
            self.assertEqual(fin.call_args[0][2:4], ("gpu-1", "released"))
        self.assertEqual(len(self.h.s.messages("a1")), 3)
        self.assertEqual(self.h.s.setting(leasedecay.SETTING), {})

    def test_use_restores_standing_in_full(self):
        self.run_min(20)
        self.run_min(1, util=80)
        self.assertEqual(leasedecay.view(self.h, CFG), {})
        self.assertEqual(self.run_min(14), [])  # the clock started over
        self.assertEqual(self.run_min(1), [("gpu-1", "asked")])

    def test_reported_work_counts_as_use_when_probes_read_zero(self):
        # sub-second bursts: every spot probe reads 0%, but the heartbeat keeps reporting new requests
        self.run_min(1)
        for _ in range(60):
            lease = dict(LEASE, work_changed=self.t)
            self.assertEqual(self.run_min(1, lease=lease), [])
        self.assertEqual(leasedecay.view(self.h, CFG), {})
        stale = dict(LEASE, work_changed=self.t - 900)  # nothing reported for a half-life: idle again
        self.assertEqual(self.run_min(14, lease=stale), [])
        self.assertEqual(self.run_min(1, lease=stale), [("gpu-1", "asked")])

    def test_unseen_card_does_not_count_against_the_lease(self):
        self.probe(0, at=self.t - 3600)  # the last probe is an hour old
        self.assertEqual(self.run_min(60, fresh=False), [])
        self.assertEqual(leasedecay.view(self.h, CFG), {})

    def test_hub_job_is_stopped_and_its_own_agent_told(self):
        self.h.s.add_agent({"id": "a2", "project": "alpha", "title": "a2", "provider": "claude", "account": "one",
                            "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
        self.h.s.x("INSERT INTO jobs (id, name, project, agent, state, board_id, created_at) VALUES "
                   "('job-1', 'train', 'alpha', 'a2', 'running', 'gpu-1', ?)", (iso_from_epoch(self.t),))
        with mock.patch.object(leasedecay.jobs, "stop") as stop:
            self.run_min(46)
        stop.assert_called_once()
        self.assertEqual(stop.call_args[0][1:3], ("job-1", "switchboard"))
        self.assertEqual(len(self.h.s.messages("a2")), 3)
        self.assertIn("sb stop job-1", self.h.s.messages("a2")[-1]["body"] + self.h.s.messages("a2")[0]["body"])
        self.assertEqual(self.h.s.messages("a1"), [])

    def test_off_switch(self):
        self.probe(0)
        self.assertEqual(leasedecay.tick(self.h, now=self.t + 9999, status={"jobs": [LEASE]},
                                         cfg={"hosts": [], "jobs": {"lease_decay": False}}), [])

    def probe_many(self, pairs, at=None):
        doc = {"gpus": [{"uuid": u, "index": i, "util": ut} for i, (u, ut) in enumerate(pairs)]}
        self.h.s.x("INSERT OR REPLACE INTO hosts (name, doc, probed_at, ok) VALUES ('gpu-node', ?, ?, 1)",
                   (json.dumps(doc), iso_from_epoch(at or self.t)))

    def test_paired_peer_active_keeps_waiting_partner_standing_and_both_idle_still_reaps(self):
        # Primary lease A (GPU-a, 0% SM waiting on handoffs) + companion lease B (GPU-b, 99% SM) linked by note/unit
        lease_a = {
            "id": "gpu-20261130T001651Z-126379da", "label": "tandem-a", "project": "alpha", "status": "running",
            "uuid": "GPU-a", "host": "compute-host-1", "unit": "sb-job-job-1129161651-3899a4.service",
            "note": "switchboard job job-1129161651-3899a4 (a1)",
        }
        lease_b = {
            "id": "gpu-20261130T001657Z-5cdf8e00", "label": "tandem-b", "project": "alpha", "status": "running",
            "uuid": "GPU-b", "host": "compute-host-1", "note": "companion for job-1129161651-3899a4",
        }
        # Unrelated lease C on the SAME host & project, idle at 0% SM, must NOT be shielded by B
        lease_c = {
            "id": "gpu-20261130T001700Z-deadbeef", "label": "unrelated", "project": "alpha", "status": "running",
            "uuid": "GPU-c", "host": "compute-host-1", "unit": "sb-job-job-1129161700-999999.service",
            "note": "switchboard job job-1129161700-999999 (a1)",
        }
        did = []
        with mock.patch.object(leasedecay.placers, "wb_finish", return_value=(True, "")) as fin:
            for _ in range(46):
                self.t += 60
                self.probe_many([("GPU-a", 0), ("GPU-b", 99), ("GPU-c", 0)])
                did += leasedecay.tick(self.h, now=self.t, status={"jobs": [lease_a, lease_b, lease_c]}, cfg=CFG)
        # Paired GPU-a was never asked or released while peer GPU-b ran at 99% SM; unrelated GPU-c was reaped!
        self.assertEqual([x for x in did if x[0] == lease_a["id"]], [])
        self.assertEqual([x for x in did if x[0] == lease_b["id"]], [])
        self.assertIn((lease_c["id"], "released"), did)
        self.assertEqual(leasedecay.view(self.h, CFG), {})

        # Once BOTH paired cards go idle (0% SM, no work_changed), BOTH decay and get reaped normally at 45 min
        did2 = []
        with mock.patch.object(leasedecay.placers, "wb_finish", return_value=(True, "")):
            for _ in range(46):
                self.t += 60
                self.probe_many([("GPU-a", 0), ("GPU-b", 0)])
                did2 += leasedecay.tick(self.h, now=self.t, status={"jobs": [lease_a, lease_b]}, cfg=CFG)
        self.assertIn((lease_a["id"], "released"), did2)
        self.assertIn((lease_b["id"], "released"), did2)

    def test_paired_peer_links_by_shared_unit_or_parent_id(self):
        # Linked purely by shared unit (or parent_id) with no job id in note
        la = {"id": "gpu-20261130T010000Z-aaaa1111", "label": "p1", "project": "alpha", "status": "running",
              "uuid": "GPU-a", "host": "compute-host-1", "unit": "tandem-pair.service"}
        lb = {"id": "gpu-20261130T010001Z-bbbb2222", "label": "p2", "project": "alpha", "status": "running",
              "uuid": "GPU-b", "host": "compute-host-1", "unit": "tandem-pair.service"}
        lc = {"id": "gpu-20261130T010002Z-cccc3333", "label": "p3", "project": "alpha", "status": "running",
              "uuid": "GPU-c", "host": "compute-host-1", "parent_id": "gpu-20261130T010001Z-bbbb2222"}
        did = []
        for _ in range(46):
            self.t += 60
            self.probe_many([("GPU-a", 0), ("GPU-b", 85), ("GPU-c", 0)])
            did += leasedecay.tick(self.h, now=self.t, status={"jobs": [la, lb, lc]}, cfg=CFG)
        self.assertEqual(did, [])
        self.assertEqual(leasedecay.view(self.h, CFG), {})


if __name__ == "__main__":
    unittest.main()
