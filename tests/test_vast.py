"""Unit tests for switchboard/vast.py (owner-toggleable Vast.ai 6-slot chainer)."""
import os
import tempfile
import unittest
from types import SimpleNamespace

from switchboard import barrier, hosts, queues, vast
from switchboard.store import Store


class FakeVastDriver:
    def __init__(self, credit=35.0, offers=None, initial_instances=None):
        self.credit = credit
        self.offers = list(offers or [
            {"id": 1001, "gpu_name": "RTX PRO 6000 WS", "num_gpus": 1, "gpu_ram": 97887, "dph_total": 1.20},
            {"id": 1002, "gpu_name": "RTX PRO 6000 WS", "num_gpus": 1, "gpu_ram": 97887, "dph_total": 1.30},
            {"id": 1003, "gpu_name": "GB10", "num_gpus": 1, "gpu_ram": 121856, "dph_total": 0.35},
        ])
        self.instances = {int(x["id"]): dict(x) for x in (initial_instances or [])}
        self.next_id = 70000001
        self.created = []
        self.destroyed = []
        self.queries = []

    def show_user(self):
        return {"credit": self.credit}

    def show_instances(self):
        return [dict(v) for v in self.instances.values()]

    def search_offers(self, query, order="dph_total", limit=20):
        self.queries.append(query)
        out = []
        for o in self.offers:
            if "GB10" in query and o["gpu_name"] != "GB10":
                continue
            if "RTX_PRO_6000" in query and "PRO 6000" not in o["gpu_name"]:
                continue
            out.append(dict(o))
        return out

    def create_instance(self, offer_id, image, disk_gb, label, env=None):
        o = next(x for x in self.offers if int(x["id"]) == int(offer_id))
        iid = self.next_id
        self.next_id += 1
        self.instances[iid] = {
            "id": iid, "gpu_name": o["gpu_name"], "num_gpus": o["num_gpus"],
            "gpu_ram": o["gpu_ram"], "dph_total": o["dph_total"], "actual_status": "running",
            "label": label, "ssh_host": f"ssh{iid}.vast.ai", "ssh_port": 22000 + (iid % 100),
            "gpu_util": 50.0,
        }
        self.created.append((iid, offer_id, label))
        return iid

    def destroy_instance(self, instance_id):
        self.destroyed.append(int(instance_id))
        self.instances.pop(int(instance_id), None)
        return True


class VastChainerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("SB_STATE")
        self.old_g4 = queues.G4_QUEUE_DB
        os.environ["SB_STATE"] = self.tmp.name
        queues.G4_QUEUE_DB = None
        self.store = Store(os.path.join(self.tmp.name, "hub.db"))
        queues.init(self.store)
        self.hub = SimpleNamespace(s=self.store)

    def tearDown(self):
        self.store.db.close()
        queues.G4_QUEUE_DB = self.old_g4
        if self.old_state is None:
            os.environ.pop("SB_STATE", None)
        else:
            os.environ["SB_STATE"] = self.old_state
        self.tmp.cleanup()

    def test_zero_rent_when_queue_empty_even_when_on(self):
        drv = FakeVastDriver()
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        mgr.toggle(True)
        st = mgr.tick()
        self.assertEqual(st["mode"], "on")
        self.assertEqual(st["owned_slots"], 0)
        self.assertEqual(drv.created, [])

    def test_default_rtxp6k_compatible_chaining_and_zero_idle_kill(self):
        drv = FakeVastDriver()
        ran = []

        def fake_run(slot_row, item, spec):
            ran.append((slot_row["instance_id"], item["id"], slot_row["gpu_name"]))
            return 0, f"done item {item['id']}"

        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True, runner_fn=fake_run)
        mgr.toggle(True)
        # Enqueue 2 tasks with default rtxp6k spec
        it1 = queues.enqueue(self.store, "chemistry", {"title": "p6k task 1", "pool": "vast", "priority": 20, "command": "echo 1"}, actor="a")
        it2 = queues.enqueue(self.store, "chemistry", {"title": "p6k task 2", "pool": "vast", "priority": 30, "command": "echo 2"}, actor="a")

        # Cap to 1 slot so we prove task 2 chains back-to-back onto the SAME warm RTX PRO 6000 instance!
        vast.set_settings(self.store, {"max_slots": 1})
        mgr.tick()  # rents 1x RTX PRO 6000 WS for it1 -> booting
        self.assertEqual(len(drv.created), 1)
        self.assertIn("RTX_PRO_6000", drv.queries[0])
        iid1 = drv.created[0][0]

        mgr.tick()  # SSH ready -> runs it1 synchronously -> idle_warm -> chains it2 onto SAME VM immediately!
        self.assertEqual(len(drv.created), 1)  # NO second VM rented!
        self.assertEqual(ran, [(iid1, it1["id"], "RTX PRO 6000 WS"), (iid1, it2["id"], "RTX PRO 6000 WS")])
        self.assertEqual(queues.show(self.store, "chemistry", it1["id"])["state"], "done")
        self.assertEqual(queues.show(self.store, "chemistry", it2["id"])["state"], "done")

        # Next tick: queue is now EMPTY -> ZERO-IDLE KILL RULE immediately destroys the VM!
        mgr.tick()
        self.assertEqual(drv.destroyed, [iid1])
        self.assertEqual(drv.instances, {})
        self.assertEqual(mgr.status()["owned_slots"], 0)

    def test_respects_external_instances_in_6_slot_cap_and_never_destroys_them(self):
        ext = {"id": 63052673, "gpu_name": "GB10", "num_gpus": 1, "gpu_ram": 121856,
               "dph_total": 0.39, "actual_status": "running", "label": "spark989-gb10-v2"}
        drv = FakeVastDriver(initial_instances=[ext])
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        vast.set_settings(self.store, {"max_slots": 2, "enabled": True})
        for i in range(3):
            queues.enqueue(self.store, "chemistry", {"title": f"task {i}", "pool": "vast", "command": "echo ok"}, actor="a")

        st = mgr.tick()
        # Only 1 owned slot rented because external instance occupies 1 of max_slots=2!
        self.assertEqual(st["owned_slots"], 1)
        self.assertEqual(st["active_slots"], 2)
        self.assertEqual(len(st["external_instances"]), 1)

        # Toggling OFF --destroy destroys ONLY owned slot, NEVER touches external 63052673
        mgr.toggle(False, destroy_now=True)
        self.assertIn(63052673, drv.instances)
        self.assertNotIn(63052673, drv.destroyed)

    def test_credit_floor_and_halt_stop_renting_and_teardown(self):
        drv = FakeVastDriver(credit=3.50)  # below default $5.00 floor
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        mgr.toggle(True)
        queues.enqueue(self.store, "chemistry", {"title": "blocked by credit", "pool": "vast", "command": "echo 1"}, actor="a")
        st = mgr.tick()
        self.assertEqual(st["mode"], "credit_floor")
        self.assertEqual(drv.created, [])

        # Raise credit, rent a slot, then raise HALT -> slot immediately destroyed
        drv.credit = 30.0
        mgr._last_user_check = 0
        mgr.tick()
        self.assertEqual(len(drv.created), 1)
        iid = drv.created[0][0]
        self.store.set_setting("halt", {"by": "owner", "reason": "test halt"})
        mgr.tick()
        self.assertIn(iid, drv.destroyed)
        self.assertEqual(mgr.status()["mode"], "halted")

    def test_barrier_keeps_vast_controls_owner_only(self):
        self.assertTrue(any(rx.fullmatch("/api/vast") for rx in barrier.AGENT_ROUTES["GET"]))
        for path in ("/api/vast/toggle", "/api/vast/config", "/api/vast/destroy", "/api/vast/tick"):
            self.assertFalse(any(rx.fullmatch(path) for rx in barrier.AGENT_ROUTES["POST"]), f"{path} must stay owner-only")

    def test_six_slot_parallel_rent_dedupes_search_and_retries_sniped_offer(self):
        offers = [
            {"id": 2000 + i, "gpu_name": "RTX PRO 6000 WS", "num_gpus": 1, "gpu_ram": 97887, "dph_total": 1.10 + i * 0.05}
            for i in range(8)
        ]
        drv = FakeVastDriver(offers=offers)
        orig_create = drv.create_instance

        def flaky_create(offer_id, image, disk_gb, label, env=None):
            if offer_id == 2000:
                raise RuntimeError("no_such_ask: offer sniped")
            return orig_create(offer_id, image, disk_gb, label, env=env)

        drv.create_instance = flaky_create
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        mgr.toggle(True)
        for i in range(7):
            queues.enqueue(self.store, "chemistry", {"title": f"p6k job {i}", "pool": "vast", "command": "echo hi"}, actor="a")
        st = mgr.tick()
        # All 6 slots rented in a single tick with only ONE search_offers call, skipping sniped offer 2000!
        self.assertEqual(len(drv.queries), 1)
        self.assertEqual(st["owned_slots"], 6)
        rented_offers = [x[1] for x in drv.created]
        self.assertEqual(len(set(rented_offers)), 6)
        self.assertNotIn(2000, rented_offers)

    def test_cancel_during_boot_triggers_immediate_zero_idle_kill(self):
        drv = FakeVastDriver()
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)  # SSH not up yet
        mgr.toggle(True)
        it = queues.enqueue(self.store, "chemistry", {"title": "cancel me while booting", "pool": "vast", "command": "echo 1"}, actor="a")
        mgr.tick()
        self.assertEqual(len(drv.created), 1)
        iid = drv.created[0][0]
        # Cancel item while VM is still booting (SSH never ready)
        queues.transition(self.store, "chemistry", it["id"], "cancel", {"note": "test cancel"}, actor="a")
        mgr.tick()
        self.assertIn(iid, drv.destroyed)
        self.assertEqual(mgr.status()["owned_slots"], 0)

    def test_vast_prefixed_pool_auto_selects_preset(self):
        drv = FakeVastDriver()
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        mgr.toggle(True)
        queues.enqueue(self.store, "chemistry", {"title": "gb10 run", "pool": "vast_gb10", "command": "echo 1"}, actor="a")
        st = mgr.tick()
        self.assertEqual(st["owned_slots"], 1)
        self.assertIn("GB10", drv.queries[0])

    def test_create_timeout_reconciles_by_label_and_orphan_reaper_destroys_untracked_sb_vast(self):
        # 1. Create times out AFTER server actually created instance -> reconcile adopts it instead of renting a 2nd VM
        orphan = {"id": 63085187, "gpu_name": "RTX PRO 6000 WS", "num_gpus": 1, "gpu_ram": 97887,
                  "dph_total": 1.31, "actual_status": "running", "label": "sb-vast-s1-oldorphan"}
        external = {"id": 63052673, "gpu_name": "GB10", "num_gpus": 1, "gpu_ram": 121856,
                    "dph_total": 0.39, "actual_status": "running", "label": "spark989-gb10-v2"}
        drv = FakeVastDriver(initial_instances=[orphan, external])
        orig_create = drv.create_instance

        def timeout_after_create(offer_id, image, disk_gb, label, env=None):
            orig_create(offer_id, image, disk_gb, label, env=env)
            raise RuntimeError("timed out reading create response")

        drv.create_instance = timeout_after_create
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)
        mgr.toggle(True)
        queues.enqueue(self.store, "chemistry", {"title": "reconcile test", "pool": "vast", "command": "echo 1"}, actor="a")
        st = mgr.tick()
        # Orphan sb-vast-* destroyed, external untouched, and timed-out create reconciled (only 1 create attempted!)
        self.assertIn(63085187, drv.destroyed)
        self.assertNotIn(63052673, drv.destroyed)
        self.assertIn(63052673, drv.instances)
        self.assertEqual(len(drv.created), 1)
        self.assertEqual(st["owned_slots"], 1)
        self.assertEqual(st["slots"][0]["instance_id"], drv.created[0][0])

    def test_driver_destroy_requires_yes_and_confirmed_success(self):
        from unittest.mock import patch, MagicMock
        drv = vast.VastDriver(bin_path="/usr/bin/vastai", pace_s=0.0)
        # Confirmed JSON success=True -> True, and --yes --raw must be passed
        ok_proc = MagicMock(returncode=0, stdout='{"success": true, "msg": "destroying instance 123"}', stderr="")
        with patch("subprocess.run", return_value=ok_proc) as m:
            self.assertTrue(drv.destroy_instance(123))
            argv = m.call_args[0][0]
            self.assertIn("--yes", argv)
            self.assertIn("--raw", argv)
        # Silent abort (rc=0 with confirmation prompt / empty stdout) -> MUST return False!
        bad_proc = MagicMock(returncode=0, stdout="Are you sure you want to destroy instance 123? [y/N]: Aborted.", stderr="")
        with patch("subprocess.run", return_value=bad_proc):
            self.assertFalse(drv.destroy_instance(123))

    def test_single_rental_canary_disappearance_never_requeues_or_rerents(self):
        drv = FakeVastDriver()
        create_attempts = []
        orig_create = drv.create_instance

        def track_create(*a, **kw):
            create_attempts.append(a[0])
            return orig_create(*a, **kw)

        drv.create_instance = track_create
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)
        mgr.toggle(True)
        it = queues.enqueue(self.store, "chemistry", {
            "title": "canary disappearance test", "pool": "vast", "command": "echo 1",
            "max_attempts": 1, "payload": {"single_rental_canary": True},
        }, actor="v100-port-agent")
        mgr.tick()
        self.assertEqual(len(create_attempts), 1)
        iid = drv.created[0][0]
        # Instance vanishes externally before SSH ready
        drv.instances.pop(iid, None)
        mgr.tick()
        mgr.tick()
        mgr.tick()
        self.assertEqual(len(create_attempts), 1)
        self.assertEqual(queues.show(self.store, "chemistry", it["id"])["state"], "failed")
        self.assertEqual(mgr.status()["owned_slots"], 0)

    def test_single_rental_canary_create_exception_and_failed_reconcile_strictly_one_create(self):
        drv = FakeVastDriver()
        create_calls = []
        show_should_fail = {"on": False}

        def bad_create(offer_id, image, disk_gb, label, env=None):
            create_calls.append((offer_id, label))
            # Simulate ambiguous failure where provider may or may not have created it, and show_instances fails right after
            show_should_fail["on"] = True
            raise RuntimeError("socket timeout during create")

        orig_show = drv.show_instances

        def flaky_show():
            if show_should_fail["on"]:
                raise RuntimeError("vast API 503 during reconcile")
            return orig_show()

        drv.create_instance = bad_create
        drv.show_instances = flaky_show
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)
        mgr.toggle(True)
        it = queues.enqueue(self.store, "chemistry", {
            "title": "canary ambiguous create", "pool": "vast", "command": "echo 1",
            "max_attempts": 1, "payload": {"single_rental_canary": True},
        }, actor="v100-port-agent")

        # Tick 1: attempts offer #1 -> fails -> show_instances fails -> MUST hold slot in 'creating', NEVER try offer #2
        mgr.tick()
        self.assertEqual(len(create_calls), 1)
        self.assertEqual(mgr._slot_row(1)["state"], "creating")
        self.assertEqual(queues.show(self.store, "chemistry", it["id"])["state"], "claimed")

        # Tick 2 & 3 while show_instances is still failing: strictly <= 1 provider create!
        mgr.tick()
        mgr.tick()
        self.assertEqual(len(create_calls), 1)
        self.assertEqual(mgr._slot_row(1)["state"], "creating")

        # Tick 4: show_instances recovers confirming 0 instances -> item terminally fails, slot clears, STILL only 1 create!
        show_should_fail["on"] = False
        mgr.tick()
        mgr.tick()
        self.assertEqual(len(create_calls), 1)
        self.assertEqual(queues.show(self.store, "chemistry", it["id"])["state"], "failed")
        self.assertEqual(mgr._slot_row(1)["state"], "empty")

    def test_hard_budget_reservation_inet_cost_and_restart_reconcile(self):
        offers = [
            # Expensive transfer (200 GiB * 1.0737 * $0.01 = $2.15 > $1.00 hard_budget_usd) -> MUST be rejected
            {"id": 3001, "gpu_name": "RTX PRO 6000 WS", "num_gpus": 1, "gpu_ram": 97887,
             "dph_total": 1.10, "storage_cost": 0.15, "inet_down_cost": 0.01, "inet_up_cost": 0.01},
            # Cheap transfer (200 GiB * 1.0737 * $0.001 = $0.215) -> fits inside $1.00 budget
            {"id": 3002, "gpu_name": "RTX PRO 6000 WS", "num_gpus": 1, "gpu_ram": 97887,
             "dph_total": 1.20, "storage_cost": 0.15, "inet_down_cost": 0.001, "inet_up_cost": 0.001},
        ]
        drv = FakeVastDriver(offers=offers)
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)
        mgr.toggle(True)
        it = queues.enqueue(self.store, "chemistry", {
            "title": "budgeted harvest", "pool": "vast", "key": "mimo-1028-canary", "command": "echo 1",
            "payload": {
                "hard_budget_usd": 1.00, "expected_download_gib": 200.0,
                "expected_upload_gb": 1.0, "max_inet_down_cost": 0.005,
                "warm_handoff": True, "local_driver": True,
            },
        }, actor="lil-rabbit")
        st = mgr.tick()
        self.assertEqual(len(drv.created), 1)
        self.assertEqual(drv.created[0][1], 3002)  # skipped expensive transfer offer 3001
        self.assertEqual(len(st["open_reservations"]), 1)
        self.assertGreater(st["reserved_usd_total"], 0.0)
        self.assertLessEqual(st["reserved_usd_total"], 1.00)

        # Simulate hub restart with a brand-new VastManager reading the same SQLite store
        mgr2 = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)
        self.assertEqual(len(mgr2.status()["open_reservations"]), 1)
        # Instance vanishes -> restarted manager settles Attempt #1 and bounds Attempt #2 within remaining hard_budget_usd
        iid1 = drv.created[0][0]
        drv.instances.pop(iid1, None)
        st2 = mgr2.tick()
        rows = self.store.q("SELECT instance_id, status, reserved_usd, settled_usd FROM vast_budget_reservations WHERE item_key='mimo-1028-canary' ORDER BY id ASC")
        self.assertEqual(rows[0]["instance_id"], iid1)
        self.assertEqual(rows[0]["status"], "settled")
        self.assertGreater(rows[0]["settled_usd"], 0.0)
        # Attempt #2 reservation + Attempt #1 settled MUST NOT exceed hard_budget_usd ($1.00)
        self.assertEqual(len(st2["open_reservations"]), 1)
        self.assertLessEqual(rows[0]["settled_usd"] + rows[1]["reserved_usd"], 1.0001)
        # Turn OFF and vanish Attempt #2 -> all reservations settled, 0 open!
        mgr2.toggle(False)
        drv.instances.pop(drv.created[1][0], None)
        st3 = mgr2.tick()
        self.assertEqual(len(st3["open_reservations"]), 0)

    def test_handoff_file_and_release_on_exit_destroys_immediately(self):
        import json
        drv = FakeVastDriver()
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True,
                               runner_fn=lambda sr, it, sp: (0, "ok"))
        mgr.toggle(True)
        it = queues.enqueue(self.store, "chemistry", {
            "title": "release on exit", "pool": "vast", "command": "echo 1",
            "payload": {"local_driver": True, "release_on_exit": True, "hard_budget_usd": 2.00},
        }, actor="lil-rabbit")
        # Also enqueue a 2nd compatible item to prove release_on_exit still destroys instead of warm-chaining!
        queues.enqueue(self.store, "chemistry", {
            "title": "second item", "pool": "vast", "command": "echo 2",
        }, actor="lil-rabbit")
        vast.set_settings(self.store, {"max_slots": 1})
        mgr.tick()  # rent slot 1 for it
        iid1 = drv.created[0][0]
        mgr.tick()  # SSH ready -> runs it synchronously -> release_on_exit sets state='destroy_retry'
        self.assertEqual(mgr._slot_row(1)["state"], "destroy_retry")
        hfile = os.path.join(vast.logs_dir(), f"handoff-slot-1-item-{it['id']}.json")
        self.assertTrue(os.path.isfile(hfile))
        with open(hfile) as f:
            hdoc = json.load(f)
        self.assertTrue(hdoc["acknowledged"])
        self.assertEqual(hdoc["mode"], "manager_release")
        mgr.tick()  # destroys iid1 cleanly!
        self.assertIn(iid1, drv.destroyed)

    def test_canary_hard_ttl_bound_and_incomplete_launch_restart_teardown(self):
        import time
        from unittest.mock import patch
        from switchboard.store import epoch

        # Part A: Interrupt after persisting state='running' with task_pid=None -> fresh VastManager tears down immediately
        drv = FakeVastDriver()
        t0 = 1_800_000_000.0
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: False)
        mgr.toggle(True)
        it = queues.enqueue(self.store, "chemistry", {
            "title": "canary hard_ttl_s=1500 incomplete launch", "pool": "vast", "command": "echo 1",
            "max_attempts": 1, "payload": {"single_rental_canary": True, "hard_ttl_s": 1500, "teardown_margin_s": 360},
        }, actor="v100-port-agent")

        with patch("switchboard.vast.time.time", return_value=t0):
            mgr.tick()
        self.assertEqual(len(drv.created), 1)
        iid = drv.created[0][0]
        row = mgr._slot_row(1)
        # Verify ttl_until was bound to <= 1500s BEFORE create (not global 10800s)
        self.assertLessEqual(epoch(row["ttl_until"]) - t0, 1501.0)
        self.assertGreaterEqual(epoch(row["ttl_until"]) - t0, 1495.0)

        # Simulate crash right after persisting state='running' with task_pid=NULL (no worker started)
        mgr._save_slot(1, state="running", task_pid=None)
        mgr_restarted = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        with patch("switchboard.vast.time.time", return_value=t0 + 60.0):
            mgr_restarted.tick()
            mgr_restarted.tick()
        self.assertEqual(len(drv.created), 1)
        self.assertEqual(drv.destroyed, [iid])
        self.assertEqual(queues.show(self.store, "chemistry", it["id"])["state"], "failed")
        self.assertEqual(mgr_restarted.status()["owned_slots"], 0)

        # Part B: Absolute hard_ttl_s=1500s expiry tears down before 32m even with a live worker
        drv2 = FakeVastDriver()
        mgr2 = vast.VastManager(self.hub, driver=drv2, ssh_probe_fn=lambda h, p: False)
        mgr2.toggle(True)
        it2 = queues.enqueue(self.store, "chemistry", {
            "title": "canary absolute ttl expiry", "pool": "vast", "command": "echo 2",
            "max_attempts": 1, "payload": {"single_rental_canary": True, "hard_ttl_s": 1500, "teardown_margin_s": 360},
        }, actor="v100-port-agent")
        with patch("switchboard.vast.time.time", return_value=t0):
            mgr2.tick()
        iid2 = drv2.created[0][0]
        # Simulate live in-process worker + clock advancing to 1505s (25.1m < 32m)
        mgr2._save_slot(1, state="running", task_pid=os.getpid())
        mgr2._procs[1] = {"proc": None, "item": it2, "log": ""}
        with patch("switchboard.vast.time.time", return_value=t0 + 1505.0):
            mgr2.tick()
            mgr2.tick()
        self.assertEqual(len(drv2.created), 1)
        self.assertEqual(drv2.destroyed, [iid2])
        self.assertEqual(queues.show(self.store, "chemistry", it2["id"])["state"], "failed")
        self.assertEqual(mgr2.status()["owned_slots"], 0)

    def test_external_orphan_watchdog_pages_owner_and_lead_on_driver_stop_and_after_15m(self):
        from unittest.mock import patch
        from switchboard.store import iso_from_epoch

        self.store.upsert_project({"id": "demo", "name": "Demo", "lead": "demo-lead"})
        notified = []
        self.hub.notify = lambda agent, text, **kw: notified.append((agent, text, kw))
        self.hub.lead_of = lambda pid: "demo-lead" if pid == "demo" else None
        for aid in ("demo-lead", "worker-a"):
            if not self.store.agent(aid):
                self.store.add_agent({
                    "id": aid, "project": "demo", "title": aid, "provider": "antigravity",
                    "account": "antigravity", "mode": "terminal", "session_id": None, "cwd": self.tmp.name, "state": "idle",
                })

        t0 = 1_800_000_000.0
        drv = FakeVastDriver()
        drv.instances[63495230] = {
            "id": 63495230, "label": "remote-sweep", "actual_status": "running",
            "gpu_name": "B300", "num_gpus": 2, "gpu_ram": 288000, "dph_total": 10.23,
            "gpu_util": 0.0, "ssh_host": "ssh5.vast.ai", "ssh_port": 22334, "start_date": t0 - 3600,
        }
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        self.assertFalse(vast.settings(self.store)["enabled"])

        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,hours,state,created_at,started_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,'running',?,?)",
            ("job-drv-1", "remote-sweep-vast", "demo", "worker-a", "local", "sb-job-job-drv-1.service",
             self.tmp.name, '["python3","run.py","--instance","63495230"]', 1, 2048, 6.0,
             iso_from_epoch(t0 - 1800), iso_from_epoch(t0 - 1800)),
        )
        with patch("switchboard.vast.time.time", return_value=t0):
            st = mgr.tick()
        self.assertEqual(len(st["external_instances"]), 1)
        self.assertEqual(st["external_orphans"], [])

        self.store.x(
            "UPDATE jobs SET state='stopped', reason='stopped by autopilot', finished_at=? WHERE id='job-drv-1'",
            (iso_from_epoch(t0 + 60),),
        )
        mgr.wake()
        with patch("switchboard.vast.time.time", return_value=t0 + 70):
            st2 = mgr.tick()
        self.assertEqual(len(st2["external_orphans"]), 1)
        self.assertTrue(st2["external_orphans"][0]["driver_died"])
        msgs = self.store.q("SELECT to_agent, body FROM messages WHERE body LIKE '%ORPHANED VAST INSTANCE%'")
        self.assertEqual({m["to_agent"] for m in msgs}, {"worker-a", "demo-lead"})
        self.assertIn("63495230", msgs[0]["body"])
        self.assertIn("$10.23/h", msgs[0]["body"])

        self.store.x("DELETE FROM jobs")
        self.store.x("DELETE FROM messages")
        mgr2 = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        with patch("switchboard.vast.time.time", return_value=t0 + 1000):
            st3 = mgr2.tick()
        self.assertEqual(st3["external_orphans"], [])
        mgr2.wake()
        with patch("switchboard.vast.time.time", return_value=t0 + 1000 + 16 * 60):
            st4 = mgr2.tick()
        self.assertEqual(len(st4["external_orphans"]), 1)
        self.assertNotIn(63495230, drv.destroyed)

        vast.set_settings(self.store, {"external_max_idle_min": 15})
        mgr2.wake()
        with patch("switchboard.vast.time.time", return_value=t0 + 1000 + 17 * 60):
            mgr2.tick()
        self.assertIn(63495230, drv.destroyed)

    def test_external_orphan_skips_loading_vm_and_never_blames_unrelated_agents_failed_job(self):
        from unittest.mock import patch
        from switchboard.store import iso_from_epoch

        self.store.upsert_project({"id": "demo", "name": "Demo", "lead": "demo-lead"})
        notified = []
        self.hub.notify = lambda agent, text, **kw: notified.append((agent, text, kw))
        self.hub.lead_of = lambda pid: "demo-lead" if pid == "demo" else None
        for aid in ("demo-lead", "worker-a", "worker-b"):
            if not self.store.agent(aid):
                self.store.add_agent({
                    "id": aid, "project": "demo", "title": aid, "provider": "antigravity",
                    "account": "antigravity", "mode": "terminal", "session_id": None, "cwd": self.tmp.name, "state": "idle",
                })

        t0 = 1_800_000_000.0
        drv = FakeVastDriver()
        drv.instances[63540229] = {
            "id": 63540229, "label": "gpu-bench-task-2015", "actual_status": "loading",
            "gpu_name": "B300", "num_gpus": 1, "gpu_ram": 288000, "dph_total": 10.50,
            "gpu_util": 0.0, "ssh_host": "ssh9.vast.ai", "ssh_port": 31000, "start_date": t0 - 30,
        }
        self.store.x(
            "INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,hours,state,reason,created_at,started_at,finished_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,'failed','exit 1',?,?,?)",
            ("job-1791-fail", "sweep-1791-resume", "demo", "worker-a", "local", "sb-job-job-1791-fail.service",
             self.tmp.name, '["python3","vast_1791.py","--instance","63539622"]', 1, 2048, 6.0,
             iso_from_epoch(t0 - 600), iso_from_epoch(t0 - 600), iso_from_epoch(t0 - 10)),
        )
        mgr = vast.VastManager(self.hub, driver=drv, ssh_probe_fn=lambda h, p: True)
        with patch("switchboard.vast.time.time", return_value=t0):
            st = mgr.tick()
        self.assertEqual(st["external_orphans"], [])
        self.assertEqual(self.store.q("SELECT * FROM messages"), [])

        drv.instances[63540229]["actual_status"] = "running"
        mgr.wake()
        with patch("switchboard.vast.time.time", return_value=t0 + 60):
            st2 = mgr.tick()
        self.assertEqual(st2["external_orphans"], [])
        self.assertEqual(self.store.q("SELECT * FROM messages"), [])


if __name__ == "__main__":
    unittest.main()
