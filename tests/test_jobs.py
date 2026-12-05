"""Jobs (docs/FLEET.md phase 2): placement from the inventory with reserves and running jobs subtracted and the
display GPU avoided; a real launch on this machine as a transient unit in the jobs slice, tracked to finished,
failed (exit code) and stopped; HALT refuses submission and leaves queued jobs queued; a queued job carries the
reason; adopt watches an existing unit and sees it leave; untracked work is attributed to the agent terminal it
descends from; the agent note names sb run.
Run: python3 -m unittest tests.test_jobs
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
TMP = tempfile.mkdtemp(prefix="sbjobs-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_SYSTEMD_USER_DIR"] = os.path.join(TMP, "units")
os.environ["SB_SSH"] = os.path.join(HERE, "fake_ssh.py")
os.environ["SB_HOSTS"] = os.path.join(TMP, "hosts.json")
os.environ["SB_FLEET_PROBE_S"] = "2"
os.environ.setdefault("SB_CONFIG", os.path.join(TMP, "accounts.json"))
os.environ.setdefault("SB_WORKSPACE", os.path.join(TMP, "ws"))
os.environ.setdefault("SB_CLAUDE_BIN", os.path.join(HERE, "fake_cli.py"))
os.environ.setdefault("SB_CODEX_BIN", os.path.join(HERE, "fake_cli.py"))

assert "/.config/" not in os.environ["SB_HOSTS"], "tests must never touch the real hosts file"
from switchboard import hosts, jobs, shared  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store  # noqa: E402

os.makedirs(os.environ["SB_SYSTEMD_USER_DIR"], exist_ok=True)


def have_user_systemd():
    try:
        return subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                              timeout=5).stdout.strip() in ("running", "degraded")
    except (OSError, subprocess.SubprocessError):
        return False


def write_hosts(hosts_list, **extra):
    with open(os.environ["SB_HOSTS"], "w") as f:
        json.dump({"hosts": hosts_list, **extra}, f)


def new_hub():
    h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
    h.s.upsert_project({"id": "alpha", "name": "Alpha"})
    h.s.add_agent({"id": "a1", "project": "alpha", "title": "a1", "provider": "claude", "account": "one",
                   "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
    return h


def wait_for(fn, timeout=30.0, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return fn()


def fake_row(name, threads=32, cores=16, load=0.0, avail_mib=100 * 1024, gpus=(), ok=True):
    doc = {"identity": {"time": time.time()}, "cpu": {"threads": threads, "cores": cores, "load": [load, 0, 0]},
           "memory": {"total_mib": 128 * 1024, "available_mib": avail_mib}, "gpus": list(gpus), "units": [], "jobs": []}
    return {"name": name, "doc": json.dumps(doc), "ok": 1 if ok else 0, "error": None if ok else "down",
            "probed_at": "2026-01-01T00:00:00Z"}


def gpu(uuid_, free, display=False, cc=None, name="card"):
    return {"uuid": uuid_, "name": name, "vram_total_mib": free + 1000, "vram_used_mib": 1000, "display": display,
            "compute_cap": cc, "util": 0, "procs": []}


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.h = new_hub()

    def job(self, **kw):
        base = {"id": "job-x", "threads": 1, "mem_mib": 1024, "gpu_mib": None, "host_pref": None}
        return {**base, **kw}

    def cfg(self, names, **jobs_cfg):
        jobs_cfg.setdefault("priority_projects", ["ops-priority"])
        write_hosts([{"name": n, "ssh": None if i == 0 else n, "order": i + 1} for i, n in enumerate(names)],
                    jobs=jobs_cfg)
        return hosts.load_config()

    def test_order_then_fit(self):
        cfg = self.cfg(["first", "second"])
        rows = {"first": fake_row("first", threads=4, cores=4, load=3.0), "second": fake_row("second")}
        h, g, why = jobs.place(self.h, cfg, self.job(threads=2), rows)
        self.assertEqual(h["name"], "second")  # first has 4 - 1 reserve - 3 load = 0 free
        h, g, why = jobs.place(self.h, cfg, self.job(threads=1, mem_mib=512), rows)
        self.assertEqual(h["name"], "second")
        h, g, why = jobs.place(self.h, cfg, self.job(threads=200), rows)
        self.assertIsNone(h)
        self.assertIn("threads free, need 200", why)

    def test_unreachable_and_memory(self):
        cfg = self.cfg(["a", "b"])
        rows = {"a": fake_row("a", ok=False), "b": fake_row("b", avail_mib=9 * 1024)}  # 9 GiB - 8 reserve = 1 GiB
        h, g, why = jobs.place(self.h, cfg, self.job(mem_mib=2048), rows)
        self.assertIsNone(h)
        self.assertIn("a: unreachable", why)
        self.assertIn("b: RAM 1024 MiB free, need 2048", why)

    def test_ram_short_warns_but_does_not_block_a_gpu_job(self):
        cfg = self.cfg(["b"])
        rows = {"b": fake_row("b", avail_mib=9 * 1024, gpus=[gpu("T", 24000)])}
        dip = self.job(mem_mib=6144, gpu_mib=20480)
        h, g, why = jobs.place(self.h, cfg, dip, rows)
        self.assertEqual((h["name"], g["uuid"]), ("b", "T"))
        self.assertIn("warning: b: RAM 1024 MiB free, need 6144", dip["ram_warn"])
        too_big = self.job(mem_mib=20480, gpu_mib=20480)
        h2, g2, why2 = jobs.place(self.h, cfg, too_big, rows)
        self.assertIsNone(h2)
        self.assertIn("physical RAM 9216 MiB available, need 20480", why2)

    def test_display_gpu_avoided_then_used_as_fallback_never_under_never(self):
        cfg = self.cfg(["desk", "box"], display_gpu="avoid")
        rows = {"desk": fake_row("desk", gpus=[gpu("D", 90000, display=True)]),
                "box": fake_row("box", gpus=[gpu("B", 30000)])}
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=20000), rows)
        self.assertEqual((h["name"], g["uuid"]), ("box", "B"))
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=50000), rows)
        self.assertEqual((h["name"], g["uuid"]), ("desk", "D"), "only the display card fits: used as fallback")
        cfg = self.cfg(["desk", "box"], display_gpu="never")
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=50000), rows)
        self.assertIsNone(h)
        self.assertIn("no GPU with 50000 MiB free", why)

    def test_interactive_lane_reaches_the_board_when_cards_are_full(self):
        cfg = self.cfg(["gpu2"])
        rows = {"gpu2": fake_row("gpu2", gpus=[gpu("M", 6115)])}
        batch = self.job(gpu_mib=6144, lane="batch")
        h, g, why = jobs.place(self.h, cfg, batch, rows, board=True)
        self.assertIsNone(h, "batch waits for the inventory")
        self.assertIn("no GPU with 6144 MiB free", why)
        inter = self.job(gpu_mib=6144, lane="interactive")
        h, g, why = jobs.place(self.h, cfg, inter, rows, board=False)
        self.assertIsNone(h, "without a board the inventory is the only arbiter")
        h, g, why = jobs.place(self.h, cfg, inter, rows, board=True)
        self.assertEqual((h["name"], g["uuid"], why), ("gpu2", "M", None))
        self.assertIn("no GPU with 6144 MiB free", inter["board_only"], "the pick is provisional: the board decides")

    def test_running_jobs_reserve_capacity(self):
        cfg = self.cfg(["only"])
        rows = {"only": fake_row("only", threads=8, cores=8, gpus=[gpu("G", 10000)])}
        self.h.s.x("INSERT INTO jobs(id,name,host,unit,threads,mem_mib,gpu_mib,gpu_uuid,state,created_at) "
                   "VALUES('job-r','r','only','sb-job-job-r.service',6,1024,8000,'G','running','2026-01-01T00:00:00Z')")
        h, g, why = jobs.place(self.h, cfg, self.job(threads=2), rows)
        self.assertIsNone(h, why)  # 8 - 1 reserve - 6 held = 1 free
        h, g, why = jobs.place(self.h, cfg, self.job(threads=1, gpu_mib=4000), rows)
        self.assertIsNone(h)  # 10000 - 8000 held < 4000
        h, g, why = jobs.place(self.h, cfg, self.job(threads=1, gpu_mib=1500), rows)
        self.assertEqual(g["uuid"], "G")

    def test_vram_realized_per_card_when_no_pid_matches(self):
        """A Windows host attributes VRAM to no pid, and on Linux the VRAM sits in a child of the unit's main pid: the
        card's measured use counts as the job's, so the lease is not held twice over."""
        cfg = self.cfg(["gpu2"])
        self.h.s.x("INSERT INTO jobs(id,name,host,unit,threads,mem_mib,gpu_mib,gpu_uuid,pid,state,created_at) "
                   "VALUES('j1','labels','gpu2','u1',4,4096,19456,'M',324377,'running','2026-01-01T00:00:00Z')")
        card = {**gpu("M", 6540), "vram_total_mib": 24564, "vram_used_mib": 18024}  # Windows: procs=[]
        rows = {"gpu2": fake_row("gpu2", threads=16, cores=16, gpus=[card])}
        held = jobs.reserved(self.h, "gpu2", {"gpus": [card]})
        self.assertEqual(held["gpu_unrealized"]["M"], 19456 - 18024)
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=3584), rows)
        self.assertEqual((h["name"], g["uuid"]), ("gpu2", "M"), why)
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=6000), rows)
        self.assertIsNone(h, "the unallocated 1432 MiB of the lease is still held")
        child = {**card, "procs": [{"pid": 324380, "name": "python", "vram_mib": 18000}]}  # a child, not the main pid
        self.assertEqual(jobs.reserved(self.h, "gpu2", {"gpus": [child]})["gpu_unrealized"]["M"], 19456 - 18024)
        exact = {**card, "procs": [{"pid": 324377, "name": "python", "vram_mib": 17000}]}
        self.assertEqual(jobs.reserved(self.h, "gpu2", {"gpus": [exact]})["gpu_unrealized"]["M"], 19456 - 17000)

    def test_memory_hold_settles_to_observed_peak(self):
        """A job that declared far more RAM than it ever used stops blocking the host once it has settled
        (a job: 96 GiB declared, 7.5 GiB peak)."""
        now = time.time()
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
        self.assertEqual(jobs.mem_hold_mib(98304, None, iso(now - 7200), now), 98304, "no peak probed: declaration")
        self.assertEqual(jobs.mem_hold_mib(98304, 7680, iso(now - 60), now), 98304, "still settling: declaration")
        self.assertEqual(jobs.mem_hold_mib(98304, 7680, iso(now - 7200), now), 9728, "settled: peak + 2 GiB")
        self.assertEqual(jobs.mem_hold_mib(98304, 40960, iso(now - 7200), now), 51200, "settled: peak x1.25")
        # Bare CUDA context or inter-model dip never collapses a large GPU reservation
        self.assertEqual(jobs.gpu_hold_mib(90112, 550, True), 90112)
        self.assertEqual(jobs.gpu_hold_mib(90112, 0, True), 90112)
        self.assertEqual(jobs.gpu_hold_mib(50000, 10000, True), 12500)
        self.assertEqual(jobs.gpu_hold_mib(50000, 10000, True, steady=False), 50000, "climbing VRAM never shrinks hold")
        self.assertEqual(jobs.mem_hold_mib(32768, 30000, iso(now - 7200), now), 32768, "never above the declaration")
        cfg = self.cfg(["q"])
        rows = {"q": fake_row("q", avail_mib=60 * 1024)}  # 60 GiB available - 8 reserve = 52 GiB before holds
        self.h.s.x("INSERT INTO jobs(id,name,host,unit,threads,mem_mib,mem_cur_mib,state,created_at,started_at) "
                   "VALUES('jb','abl','q','u-abl',1,98304,3000,'running','2026-01-01T00:00:00Z',?)", (iso(now - 7200),))
        h, g, why = jobs.place(self.h, cfg, self.job(mem_mib=32768), rows)
        self.assertIsNone(h, "without a probed peak the full 96 GiB declaration is held")
        doc = json.loads(rows["q"]["doc"])
        doc["units"] = [{"unit": "u-abl", "mem_mib": 3000, "mem_peak_mib": 7680}]
        rows["q"] = {**rows["q"], "doc": json.dumps(doc)}
        h, g, why = jobs.place(self.h, cfg, self.job(mem_mib=32768), rows)
        self.assertEqual(h["name"], "q", why)

    def test_disjoint_cpus_avoid_other_jobs_pins(self):
        ins = ("INSERT INTO jobs(id,name,host,unit,threads,mem_mib,cpus,state,created_at) VALUES(?,?,'d',?,2,64,?,?,"
               "'2026-01-01T00:00:00Z')")
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 8, [0, 1], 2), [0, 1], "nothing held: the advice stands")
        self.h.s.x(ins, ("j1", "a", "u1", "[0, 1]", "running"))
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 8, [0, 1], 2), [2, 3])
        self.h.s.x(ins, ("j2", "b", "u2", "[2, 3]", "stopping"))
        self.h.s.x(ins, ("j3", "c", "u3", "[4, 5]", "finished"))  # finished: its CPUs are free again
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 8, [0, 1], 2), [4, 5])
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 8, [4, 5], 2), [4, 5], "free advice is kept as given")
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 5, [0, 1], 2), [0, 1], "too few free CPUs: the advice stands")

    def test_cpus_something_is_really_on_are_never_handed_out(self):
        doc = {"pins": [{"unit": "sb-job-gpu1.service", "cpus": [9, 10, 11, 12], "cpu": 0.0},   # a GPU job: no label
                        {"unit": None, "pid": 7, "cpus": [5, 6], "cpu": 180.0},                  # untracked, self-pinned
                        {"unit": "idle.service", "cpus": [20, 21], "cpu": 0.3}]}                 # pinned but idle
        self.assertEqual(jobs.pinned_cpus(doc), {5, 6, 9, 10, 11, 12})
        self.assertEqual(jobs.pinned_cpus(doc, but="sb-job-gpu1.service"), {5, 6})
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 16, [9, 10, 11, 12], 4, doc), [0, 1, 2, 3])
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 16, [20, 21], 2, doc), [20, 21], "an idle pin is not in the way")
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 16, [9, 10], 2), [9, 10], "no probe to go by: the advice stands")
        doc["cpu"] = {"siblings": [[0, 8], [5, 13], [6, 14]]}  # the other thread of a busy core is taken with it
        self.assertEqual(jobs.pinned_cpus(doc), {5, 6, 13, 14, 9, 10, 11, 12})
        self.h.s.x("INSERT INTO jobs(id,name,host,unit,threads,mem_mib,cpus,state,created_at) VALUES('jx','a','d',"
                   "'sb-job-gpu1.service',2,64,'[0, 1]','running','2026-01-01T00:00:00Z')")
        self.assertEqual(jobs.disjoint_cpus(self.h, "d", 16, [0, 1], 2, doc), [0, 1],
                         "a job seen elsewhere does not hold the CPUs on its label")

    def test_a_host_that_does_not_enforce_allowed_cpus_pins_the_command_itself(self):
        cfg = jobs.hosts.load_config()
        h = cfg["hosts"][0]
        job = {"id": "j", "name": "n", "project": "p", "agent": "a", "unit": "sb-job-j.service", "cwd": "/tmp",
               "mem_mib": 64, "hours": 1, "cpus": "[4, 5]", "argv": json.dumps(["python3", "x.py"])}
        loose = jobs._launch_script(cfg, h, {"cpuset": False}, job, None)
        self.assertIn("AllowedCPUs=4,5", loose)
        self.assertIn("-- taskset -c 4,5 python3 x.py", loose)
        self.assertIn("-- python3 x.py", jobs._launch_script(cfg, h, {"cpuset": True}, job, None))
        self.assertNotIn("taskset", jobs._launch_script(cfg, h, {"cpuset": False}, dict(job, cpus=None), None))

    def test_priority_and_tiny_jobs_cut_past_the_thread_gate(self):
        cfg = self.cfg(["full", "roomy"])
        rows = {"full": fake_row("full", threads=32, cores=16, load=38.0), "roomy": fake_row("roomy")}
        long1 = self.job(threads=1, hours=12, project="chem", host_pref="full")
        h, g, why = jobs.place(self.h, cfg, long1, rows)
        self.assertIsNone(h)
        self.assertIn("full: 0 threads free, need 1", why)
        tiny = self.job(threads=1, hours=1, project="chem", host_pref="full")
        self.assertEqual(jobs.cuts_in(cfg, tiny), "tiny job")
        self.assertEqual(jobs.place(self.h, cfg, tiny, rows)[0]["name"], "full")
        self.assertEqual(jobs.place(self.h, cfg, {**tiny, "host_pref": None}, rows)[0]["name"], "roomy",
                         "room elsewhere wins over squeezing onto the full box")
        prio = self.job(threads=8, hours=12, project="ops-priority", host_pref="full")
        self.assertEqual(jobs.cuts_in(cfg, prio), "priority project")
        self.assertEqual(jobs.place(self.h, cfg, prio, rows)[0]["name"], "full")
        self.assertIsNone(jobs.place(self.h, cfg, {**prio, "mem_mib": 10 ** 7}, rows)[0], "memory still applies")
        self.assertIsNone(jobs.cuts_in(self.cfg(["full"], priority_projects=[]), prio))
        self.assertIsNone(jobs.cuts_in(cfg, self.job(threads=1, hours=1, gpu_mib=1024, project="chem")))

    def test_priority_gpu_job_reaches_the_board_like_interactive(self):
        cfg = self.cfg(["gpu2"])
        rows = {"gpu2": fake_row("gpu2", gpus=[gpu("M", 6115)])}
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=6144, lane="batch", project="ops-priority"), rows, board=True)
        self.assertEqual((h["name"], g["uuid"]), ("gpu2", "M"))

    def test_cut_ins_launch_first(self):
        self.cfg(["here"])
        for jid, proj, thr, hrs, at in (("job-old", "chem", 6, 12, "2026-01-01T00:00:00Z"),
                                        ("job-tiny", "chem", 1, 1, "2026-01-01T00:02:00Z"),
                                        ("job-prio", "ops-priority", 4, 12, "2026-01-01T00:03:00Z")):
            self.h.s.x("INSERT INTO jobs(id,name,project,host,unit,cwd,argv,threads,mem_mib,hours,state,created_at) VALUES"
                       "(?,?,?,NULL,?,'/tmp','[\"true\"]',?,64,?,'queued',?)", (jid, jid, proj, f"sb-{jid}.service", thr, hrs, at))
        seen = []
        with mock.patch.object(jobs, "_launch_one", side_effect=lambda hub, cfg, job, *a: seen.append(job["id"])):
            jobs.launch_queued(self.h)
        # priority projects in their order first, then tiny jobs, then oldest first
        self.assertEqual(seen, ["job-prio", "job-tiny", "job-old"])

    def test_host_pref_limits_candidates(self):
        cfg = self.cfg(["a", "b"])
        rows = {"a": fake_row("a"), "b": fake_row("b")}
        h, g, why = jobs.place(self.h, cfg, self.job(host_pref="b"), rows)
        self.assertEqual(h["name"], "b")

    def test_min_cc_and_exclude_host_capability_routing(self):
        self.assertEqual(hosts.parse_cc("7.0"), 70)
        self.assertEqual(hosts.parse_cc("sm_89"), 89)
        self.assertEqual(hosts.parse_cc("120"), 120)
        cfg = self.cfg(["pool-v100", "pool-ada", "workstation"])
        rows = {
            "pool-v100": fake_row("pool-v100", gpus=[gpu("GPU-v100", 30000, cc=70, name="Tesla V100-PCIE-32GB")]),
            "pool-ada": fake_row("pool-ada", gpus=[gpu("GPU-4090", 22000, cc=89, name="NVIDIA GeForce RTX 4090")]),
            "workstation": fake_row("workstation", gpus=[gpu("GPU-6000", 90000, cc=120, name="NVIDIA RTX PRO 6000 Blackwell")]),
        }
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=16000), rows)
        self.assertEqual((h["name"], g["uuid"]), ("pool-v100", "GPU-v100"))
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=16000, min_cc=80), rows)
        self.assertEqual((h["name"], g["uuid"]), ("pool-ada", "GPU-4090"))
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=16000, min_cc=120), rows)
        self.assertEqual((h["name"], g["uuid"]), ("workstation", "GPU-6000"))
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=16000, exclude_hosts=["pool-v100"]), rows)
        self.assertEqual((h["name"], g["uuid"]), ("pool-ada", "GPU-4090"))
        h, g, why = jobs.place(self.h, cfg, self.job(gpu_mib=16000, min_cc=130), rows)
        self.assertIsNone(h)
        self.assertIn("sm>=130", why)

    def test_ram_aware_gpu_placement_hard_floor_and_strict_ram(self):
        cfg = self.cfg(["workstation", "pool-v100"])
        rows = {
            "workstation": fake_row("workstation", avail_mib=6 * 1024, gpus=[gpu("GPU-3090", 22000, cc=86)]),
            "pool-v100": fake_row("pool-v100", avail_mib=200 * 1024, gpus=[gpu("GPU-v100", 30000, cc=70)]),
        }
        j = self.job(gpu_mib=16000, mem_mib=4096)
        h, g, why = jobs.place(self.h, cfg, j, rows)
        self.assertEqual(h["name"], "pool-v100")
        self.assertIsNone(j.get("ram_warn"))

        j2 = self.job(gpu_mib=16000, mem_mib=4096, host_pref="workstation")
        h, g, why = jobs.place(self.h, cfg, j2, rows)
        self.assertEqual(h["name"], "workstation")
        self.assertIn("warning: workstation: RAM", j2.get("ram_warn") or "")

        j3 = self.job(gpu_mib=16000, mem_mib=4096, host_pref="workstation", strict_ram=1)
        h, g, why = jobs.place(self.h, cfg, j3, rows)
        self.assertIsNone(h)
        self.assertIn("(strict)", why)

        rows_oom = {"workstation": fake_row("workstation", avail_mib=3584, gpus=[gpu("GPU-3090", 22000, cc=86)])}
        j4 = self.job(gpu_mib=16000, mem_mib=6144, host_pref="workstation", project="alpha")
        h, g, why = jobs.place(self.h, cfg, j4, rows_oom)
        self.assertIsNone(h)
        self.assertIn("physical RAM 3584 MiB available, need 6144", why)

    def test_unpinned_board_queued_job_spills_to_idle_host(self):
        cfg = self.cfg(["pool-v100", "workstation"])
        rows = {
            "pool-v100": fake_row("pool-v100", avail_mib=200 * 1024, gpus=[gpu("GPU-v100", 30000, cc=70)]),
            "workstation": fake_row("workstation", avail_mib=20 * 1024, gpus=[gpu("GPU-3090", 2000, cc=86)]),
        }
        self.h.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,state,"
                   "created_at,host_pref,board_id,board_host) VALUES('job-sp','spill','alpha','a1',NULL,"
                   "'sb-job-job-sp.service','/tmp','[\"true\"]',2,2048,16000,1,'queued','2026-01-01T00:00:00Z',"
                   "NULL,'gpu-old-ws','workstation')")
        job = jobs._row(self.h, "job-sp")
        cancelled, submitted = [], []
        with mock.patch.object(jobs.placers, "wb_cancel", side_effect=lambda h, c, bid, r="": (cancelled.append((h["name"], bid)), (True, ""))[1]), \
                mock.patch.object(jobs.placers, "wb_submit", side_effect=lambda h, c, j, pin: (submitted.append(h["name"]), ("gpu-new-pool", None))[1]), \
                mock.patch.object(jobs.placers, "wb_acquire", return_value=(False, None, "GPU workboard: queued: test")):
            jobs._launch_one(self.h, cfg, job, rows, {"gpu_workboard": "/bin/true", "cpu_run": None}, {}, [])
        self.assertEqual(cancelled, [("workstation", "gpu-old-ws")])
        self.assertEqual(submitted, ["pool-v100"])
        updated = jobs._row(self.h, "job-sp")
        self.assertEqual((updated["board_id"], updated["board_host"]), ("gpu-new-pool", "pool-v100"))

    def test_abandoned_cancelled_board_id_auto_resubmits_when_ram_clears(self):
        cfg = self.cfg(["workstation"])
        rows = {"workstation": fake_row("workstation", avail_mib=24 * 1024, gpus=[gpu("GPU-6000", 90000, cc=120)])}
        self.h.s.x("INSERT INTO jobs(id,name,project,agent,host,unit,cwd,argv,threads,mem_mib,gpu_mib,hours,state,"
                   "created_at,host_pref,board_id,board_host) VALUES('job-reap','reap-heal','alpha','a1',NULL,"
                   "'sb-job-job-reap.service','/tmp','[\"true\"]',4,6144,80000,1,'queued','2026-01-01T00:00:00Z',"
                   "'workstation','gpu-dead-1','workstation')")
        job = jobs._row(self.h, "job-reap")
        calls = []
        def fake_acq(h, c, bid):
            calls.append(("acq", bid))
            if bid == "gpu-dead-1":
                return False, None, "GPU workboard: job gpu-dead-1 is cancelled, not queued"
            return False, None, "GPU workboard: queued: insufficient_card_vram"
        with mock.patch.object(jobs.placers, "wb_acquire", side_effect=fake_acq), \
                mock.patch.object(jobs.placers, "wb_submit", side_effect=lambda h, c, j, pin: (calls.append(("sub", h["name"])), ("gpu-fresh-2", None))[1]):
            jobs._launch_one(self.h, cfg, job, rows, {"gpu_workboard": "/bin/true", "cpu_run": None}, {}, [])
        self.assertEqual(calls, [("acq", "gpu-dead-1"), ("sub", "workstation"), ("acq", "gpu-fresh-2")])
        updated = jobs._row(self.h, "job-reap")
        self.assertEqual((updated["board_id"], updated["board_host"]), ("gpu-fresh-2", "workstation"))
        self.assertIn("insufficient_card_vram", updated["reason"])
        self.assertIsNone(jobs.BOARD_DEAD_RE.search("job gpu-x is running, not queued"))
        self.assertIsNone(jobs.BOARD_DEAD_RE.search("job gpu-x is leased, not queued"))

    def test_idle_pool_alerts_flags_idle_v100s_under_pressure(self):
        hviews = [
            {"name": "pool-v100", "reachable": True, "tracked": [],
             "capacity": {"free_ram_gib": 420.0, "ram_available_gib": 436.0,
                          "gpus": [{"name": "Tesla V100-PCIE-32GB", "util": 0, "vram_total_mib": 32768,
                                    "vram_free_mib": 32000, "compute_cap": 70}] * 7}},
            {"name": "workstation", "reachable": True, "tracked": [{"id": "j1", "gpu_mib": 22000}],
             "capacity": {"free_ram_gib": 0.0, "ram_available_gib": 3.6,
                          "gpus": [{"name": "RTX 3090", "util": 85, "vram_total_mib": 24576,
                                    "vram_free_mib": 4000, "compute_cap": 86}]}},
        ]
        queued = [{"id": "jq1", "host_pref": "workstation", "gpu_mib": 24576}]
        alerts = hosts.idle_pool_alerts(hviews, queued)
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["host"], "pool-v100")
        self.assertEqual(alerts[0]["idle_gpus"], 7)
        hviews[1]["capacity"]["free_ram_gib"] = 20.0
        self.assertEqual(hosts.idle_pool_alerts(hviews, []), [])


class SubmitValidationTests(unittest.TestCase):
    def setUp(self):
        self.h = new_hub()
        write_hosts([{"name": "here", "ssh": None}])

    def test_bad_inputs(self):
        for b in ({"name": "bad name", "argv": ["true"]}, {"name": "ok", "argv": []}, {"name": "ok", "argv": ["true"], "threads": 0},
                  {"name": "ok", "argv": ["true"], "cwd": "rel/path"}):
            with self.assertRaises(ValueError, msg=b):
                jobs.submit(self.h, b)
        with self.assertRaises(LookupError):
            jobs.submit(self.h, {"name": "ok", "argv": ["true"], "host": "nowhere"})

    def test_halt_refuses_and_queued_stays_queued(self):
        hosts.halt(self.h, "tester", "test", None, False)
        try:
            with self.assertRaises(ValueError) as cm:
                jobs.submit(self.h, {"name": "ok", "argv": ["true"]})
            self.assertIn("HALT raised by tester", str(cm.exception))
            self.h.s.x("INSERT INTO jobs(id,name,host,unit,cwd,argv,threads,mem_mib,hours,state,created_at) VALUES"
                       "('job-q','q',NULL,'sb-job-job-q.service','/tmp','[\"true\"]',1,64,1,'queued','2026-01-01T00:00:00Z')")
            self.assertEqual(jobs.launch_queued(self.h), [])
            self.assertEqual(jobs._row(self.h, "job-q")["state"], "queued")
        finally:
            hosts.resume(self.h, "tester")

    def test_host_scoped_halt_stops_only_that_host(self):
        write_hosts([{"name": "here", "ssh": None}, {"name": "far", "ssh": "far"}])
        self.h.s.set_setting("halt", {"by": "agent-3", "reason": "new card", "at": "2026-11-03T02:16:25Z",
                                      "hosts": ["far"], "pending": [], "workloads": False, "scope": ["far"]})
        cfg = hosts.load_config()
        self.assertEqual(hosts.halted_hosts(self.h, cfg), {"far"})
        with self.assertRaises(ValueError) as cm:
            jobs.submit(self.h, {"name": "pinned", "argv": ["true"], "host": "far"})
        self.assertIn("on far", str(cm.exception))
        rows = {"here": fake_row("here"), "far": fake_row("far", threads=256, cores=128)}
        h, g, why = jobs.place(self.h, {**cfg, "halted": {"far"}}, {"id": "j", "threads": 64, "mem_mib": 64,
                                                                     "gpu_mib": None, "host_pref": None}, rows)
        self.assertIsNone(h, "only far had room, and far is halted")
        self.assertIn("far: HALT raised", why)
        h, g, why = jobs.place(self.h, {**cfg, "halted": {"far"}}, {"id": "j", "threads": 1, "mem_mib": 64,
                                                                     "gpu_mib": None, "host_pref": None}, rows)
        self.assertEqual(h["name"], "here")
        legacy = {"by": "x", "at": "t", "hosts": ["here", "far"], "pending": []}  # a fleet HALT before scope existed
        self.h.s.set_setting("halt", legacy)
        self.assertEqual(hosts.halted_hosts(self.h, cfg), {"here", "far"})
        self.h.s.set_setting("halt", {**legacy, "hosts": ["here"], "scope": "all"})
        self.assertEqual(hosts.halted_hosts(self.h, cfg), {"here", "far"}, "a fleet HALT covers every host")
        self.h.s.set_setting("halt", None)

    def test_nothing_fits_means_queued_with_reason(self):
        hosts.tick(self.h)
        j = jobs.submit(self.h, {"name": "huge", "argv": ["true"], "threads": 4000, "agent": "a1"})
        self.assertEqual(j["state"], "queued")
        self.assertIn("threads free, need 4000", j["reason"])
        self.assertEqual(j["project"], "alpha", "project comes from the agent")
        j = jobs.stop(self.h, j["id"], "a1")
        self.assertEqual(j["state"], "stopped")
        self.assertIn("before it was placed", j["reason"])

    def test_fleet_view_lists_a_queued_job_no_host_has_taken(self):
        hosts.tick(self.h)
        j = jobs.submit(self.h, {"name": "huge", "argv": ["true"], "threads": 4000, "agent": "a1"})
        v = hosts.fleet_view(self.h)
        self.assertEqual([q["id"] for q in v["queued"]], [j["id"]], "the panel's Stop needs this row")
        self.assertEqual(v["hosts"][0]["tracked"], [])
        jobs.stop(self.h, j["id"], "a1")
        self.assertEqual(hosts.fleet_view(self.h)["queued"], [])

    def test_static_infeasibility_rejected_at_submit(self):
        # Seed a probed host with 62 GiB RAM and one 23 GiB SM86 GPU
        doc = json.loads(fake_row("here", avail_mib=32 * 1024, gpus=[gpu("GPU-24", 22000, cc=86)])["doc"])
        doc["memory"]["total_mib"] = 62 * 1024
        self.h.s.x("INSERT OR REPLACE INTO hosts(name,cfg,doc,probed_at,ok,error,ms) VALUES(?,?,?,?,1,NULL,10)",
                   ("here", "{}", json.dumps(doc), "2026-12-05T00:00:00Z"))
        # Request 72 GiB RAM on a 62 GiB host -> statically infeasible, never queued
        with self.assertRaises(ValueError) as cm_r:
            jobs.submit(self.h, {"name": "too-ram", "argv": ["true"], "mem_mib": 72 * 1024, "agent": "a1"})
        self.assertIn("statically infeasible", str(cm_r.exception))
        # Request 40 GiB VRAM on a 23 GiB card -> statically infeasible, never queued
        with self.assertRaises(ValueError) as cm_v:
            jobs.submit(self.h, {"name": "too-vram", "argv": ["true"], "mem_mib": 1024, "gpu_mib": 40 * 1024, "agent": "a1"})
        self.assertIn("statically infeasible", str(cm_v.exception))
        # Request SM120 on a host with only SM86 -> statically infeasible, never queued
        with self.assertRaises(ValueError) as cm_cc:
            jobs.submit(self.h, {"name": "too-cc", "argv": ["true"], "mem_mib": 1024, "gpu_mib": 8 * 1024, "min_cc": 120, "agent": "a1"})
        self.assertIn("statically infeasible", str(cm_cc.exception))
        self.assertEqual(self.h.s.q("SELECT id FROM jobs"), [])


class LaunchOutcomeTests(unittest.TestCase):
    """The launch result is read from the script output; no systemd is touched (hosts.run_on is replaced)."""

    def setUp(self):
        self.h = new_hub()
        write_hosts([{"name": "here", "ssh": None, "desktop": True, "reserve": {"cores": 1, "ram_gib": 1}}])
        hosts.tick(self.h)
        self.real_run_on = hosts.run_on

    def tearDown(self):
        hosts.run_on = self.real_run_on

    def launch_with(self, out, rc=0):
        self.h.s.x("INSERT INTO jobs(id,name,host,unit,cwd,argv,threads,mem_mib,hours,state,created_at,host_pref) VALUES"
                   "('job-o','o',NULL,'sb-job-job-o.service','/tmp','[\"./x.sh\"]',1,64,1,'queued',"
                   "'2026-01-01T00:00:00Z',NULL)")
        seen = []
        hosts.run_on = lambda h, script, timeout=60: (seen.append(script), (rc, out, ""))[1]
        jobs.launch_queued(self.h)
        return jobs._row(self.h, "job-o"), next(x for x in seen if "systemd-run" in x)

    def test_failed_launch_is_not_a_false_halt(self):
        # systemd-run failed, so the unit does not exist and `systemctl show` answers ConditionResult=no for it
        j, _ = self.launch_with("Failed to find executable ./x.sh: No such file or directory\nActiveState=inactive\n"
                                "SubState=dead\nResult=success\nConditionResult=no\nMainPID=0\nInvocationID=\n")
        self.assertEqual(j["state"], "failed")
        self.assertIn("Failed to find executable", j["reason"])

    def test_condition_on_a_created_unit_is_refused(self):
        j, _ = self.launch_with("Running as unit: sb-job-job-o.service\nlaunched\nActiveState=inactive\n"
                                "SubState=dead\nResult=success\nConditionResult=no\nMainPID=0\nInvocationID=\n")
        self.assertEqual(j["state"], "refused")

    def test_relative_command_resolves_in_the_job_directory(self):
        _, script = self.launch_with("refused HALT\n")
        lines = script.splitlines()
        cd = next(i for i, l in enumerate(lines) if l.startswith("cd /tmp ||"))
        self.assertLess(cd, next(i for i, l in enumerate(lines) if l.startswith("systemd-run")))


@unittest.skipUnless(have_user_systemd(), "needs a systemd user manager")
class LaunchTests(unittest.TestCase):
    def setUp(self):
        self.h = new_hub()
        shutil.rmtree(os.environ["SB_STATE"], ignore_errors=True)
        write_hosts([{"name": "here", "ssh": None, "desktop": True, "reserve": {"cores": 1, "ram_gib": 1}}])
        hosts.tick(self.h)

    def tearDown(self):
        for r in self.h.s.q("SELECT unit FROM jobs"):
            subprocess.run(["systemctl", "--user", "stop", r["unit"]], capture_output=True)
            subprocess.run(["systemctl", "--user", "reset-failed", r["unit"]], capture_output=True)

    def settle(self, jid, states, timeout=40):
        def step():
            hosts.tick(self.h)
            jobs.tick(self.h)
            j = jobs._row(self.h, jid)
            return j if j["state"] in states else None
        return wait_for(step, timeout, 1.0)

    def unit_props(self, unit, props):
        out = subprocess.run(["systemctl", "--user", "show", "-p", ",".join(props), "--", unit], capture_output=True,
                             text=True).stdout
        return dict(l.split("=", 1) for l in out.splitlines() if "=" in l)

    def test_run_track_finish(self):
        j = jobs.submit(self.h, {"name": "ok", "argv": ["bash", "-c", "echo hello; sleep 2"], "threads": 1,
                                 "mem_mib": 256, "hours": 0.1, "cwd": "/tmp", "agent": "a1"})
        self.assertEqual(j["state"], "running", j["reason"])
        self.assertEqual(j["host"], "here")
        p = self.unit_props(j["unit"], ["Slice", "CPUWeight", "MemoryMax", "RuntimeMaxUSec", "WorkingDirectory", "Environment"])
        self.assertEqual(p["Slice"], "switchboard-jobs.slice")
        self.assertEqual(p["CPUWeight"], "20")
        self.assertEqual(p["MemoryMax"], str(256 * 1024 * 1024))
        self.assertEqual(p["RuntimeMaxUSec"], "6min")
        self.assertIn(f"SB_JOB_ID={j['id']}", p["Environment"])
        self.assertIn("SB_AGENT=a1", p["Environment"])
        path = next(e for e in p["Environment"].split() if e.startswith("PATH="))[5:].split(":")
        self.assertEqual(path[0], jobs.SB_BIN, "sb is on a job's PATH")
        self.assertIn("/usr/bin", path, "the manager's PATH follows")
        self.assertIn("SB=" + os.path.join(jobs.SB_BIN, "sb"), p["Environment"])
        slice_file = os.path.join(os.environ["SB_SYSTEMD_USER_DIR"], "switchboard-jobs.slice")
        self.assertIn("CPUWeight=20", open(slice_file).read())
        done = self.settle(j["id"], ("finished", "failed", "lost"))
        self.assertEqual(done["state"], "finished", done["reason"])
        self.assertEqual(done["exit_code"], 0)
        self.assertIsNotNone(done["finished_at"])
        v = jobs.show(self.h, j["id"])
        self.assertIn("hello", v["log"])
        self.assertEqual(self.unit_props(j["unit"], ["LoadState"])["LoadState"], "not-found", "collected")
        self.assertEqual(jobs.list_jobs(self.h)["jobs"], [])
        self.assertEqual(jobs.list_jobs(self.h, include_all=True)["jobs"][0]["id"], j["id"])

    def test_exit_code_is_failed(self):
        j = jobs.submit(self.h, {"name": "bad", "argv": ["bash", "-c", "exit 3"], "mem_mib": 128, "hours": 0.1,
                                 "cwd": "/tmp"})
        done = self.settle(j["id"], ("finished", "failed", "lost"))
        self.assertEqual(done["state"], "failed")
        self.assertEqual(done["exit_code"], 3)
        self.assertIn("exit 3", done["reason"])

    def test_stop_running_job(self):
        j = jobs.submit(self.h, {"name": "long", "argv": ["sleep", "300"], "mem_mib": 128, "hours": 1, "cwd": "/tmp"})
        self.assertEqual(j["state"], "running")
        running = self.settle(j["id"], ("running",))
        self.assertTrue(running["pid"])
        s = jobs.stop(self.h, j["id"], "a1", "test over")
        self.assertEqual(s["state"], "stopped")
        self.assertIn("stopped by a1", s["reason"])
        self.assertEqual(self.unit_props(j["unit"], ["ActiveState"])["ActiveState"], "inactive")

    def test_launch_refused_when_halt_appears_on_the_host(self):
        # the flag appears on the host between placement and start (here: raised directly on the file system)
        os.makedirs(os.environ["SB_STATE"], exist_ok=True)
        self.h.s.x("INSERT INTO jobs(id,name,host,unit,cwd,argv,threads,mem_mib,hours,state,created_at,host_pref) VALUES"
                   "('job-h','h',NULL,'sb-job-job-h.service','/tmp','[\"true\"]',1,64,1,'queued','2026-01-01T00:00:00Z',NULL)")
        with open(os.path.join(os.environ["SB_STATE"], "HALT"), "w") as f:
            f.write("test\n")
        try:
            jobs.launch_queued(self.h)  # hub setting is clear, the host file is not
            self.assertEqual(jobs._row(self.h, "job-h")["state"], "refused")
        finally:
            os.remove(os.path.join(os.environ["SB_STATE"], "HALT"))

    def test_adopt_watches_and_sees_the_unit_leave(self):
        unit = f"sbtest-adopt-{uuid.uuid4().hex[:8]}"
        subprocess.run(["systemd-run", "--user", "--quiet", "--unit", unit, "sleep", "300"], check=True)
        try:
            j = jobs.adopt(self.h, {"unit": unit, "name": "legacy", "host": "here", "agent": "a1"})
            self.assertEqual(j["state"], "running")
            self.assertTrue(j["adopted"])
            with self.assertRaises(ValueError):
                jobs.adopt(self.h, {"unit": unit, "name": "legacy2", "host": "here"})
            res = hosts.halt(self.h, "tester", "test", ["here"], False)
            self.assertEqual(res["results"][0]["stopped"], [], "adopted units are never halted")
            hosts.resume(self.h, "tester")
            subprocess.run(["systemctl", "--user", "stop", unit], check=True)
            done = self.settle(j["id"], ("finished",))
            self.assertEqual(done["reason"], "unit left")
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)

    def test_fleet_view_lists_tracked_jobs(self):
        j = jobs.submit(self.h, {"name": "seen", "argv": ["sleep", "60"], "mem_mib": 128, "hours": 1, "cwd": "/tmp"})
        v = hosts.fleet_view(self.h)
        self.assertEqual([t["id"] for t in v["hosts"][0]["tracked"]], [j["id"]])
        self.assertEqual(hosts.summary(self.h)["hosts"][0]["jobs"], 1)
        jobs.stop(self.h, j["id"], "a1")


class AttributionTests(unittest.TestCase):
    def test_untracked_names_the_agent_terminal(self):
        cfg = {"protected_units": [], "workload_units": []}
        doc = {"processes": [
            {"pid": 50, "cpu": 80.0, "comm": "python3", "unit": None, "cwd": "/w", "ancestors": [40, 30, 20, 1]},
            {"pid": 30, "cpu": 60.0, "comm": "claude", "unit": None, "cwd": "/w", "ancestors": [20, 1]},
            {"pid": 70, "cpu": 70.0, "comm": "python3", "unit": "rosa.service", "cwd": "/w", "ancestors": [1]}]}
        u = hosts.untracked(cfg, doc, agent_pids={30: "a1"})
        self.assertEqual([(x["pid"], x["attribution"], x["agent"]) for x in u],
                         [(50, "agent a1 (terminal)", "a1"), (70, "rosa.service", None)])

    def test_agent_note_names_sb_run(self):
        note = shared.launch_note({"id": "a1", "project": "alpha"})
        self.assertIn("sb run --name NAME", note)
        self.assertIn("untracked", note)


if __name__ == "__main__":
    unittest.main()
