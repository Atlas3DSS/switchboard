"""Every project has the 3-floor default template (lead=PM Neon, middle=Fat Middle Carbon, basement=Basement Astra)
and a live wiki; a seat inherits a session used in the last 38 hours and starts clean otherwise."""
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
TMP = tempfile.mkdtemp(prefix="sb-nodes-")
os.environ["SB_STATE"] = os.path.join(TMP, "state")
os.environ["SB_SYSTEMD_USER_DIR"] = os.path.join(TMP, "units")
os.environ["SB_HOSTS"] = os.path.join(TMP, "hosts.json")
os.environ.setdefault("SB_WORKSPACE", os.path.join(TMP, "ws"))

from switchboard import fleet, nodes, provider_ban  # noqa: E402
from switchboard.hub import Hub  # noqa: E402
from switchboard.store import Store, iso_from_epoch  # noqa: E402


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class NodeTests(unittest.TestCase):
    def setUp(self):
        self.h = Hub(Store(os.path.join(tempfile.mkdtemp(dir=TMP), "hub.db")))
        self.h.s.upsert_project({"id": "alpha", "name": "Alpha", "goal": "ship alpha", "next_step": "write the parser"})

    def agent(self, aid, model, hours_ago, provider="claude"):
        self.h.s.add_agent({"id": aid, "project": "alpha", "title": aid, "provider": provider, "account": "one",
                            "mode": "terminal", "session_id": "s-" + aid, "cwd": TMP, "state": "idle"})
        self.h.s.set_agent(aid, model=model, last_activity=iso_from_epoch(time.time() - hours_ago * 3600))

    def seat(self, role):
        canon = nodes.norm_role(role)
        return next(s for s in nodes.seats(self.h, "alpha")["seats"] if s["role"] == canon)

    def test_an_idle_project_still_has_its_seats_with_the_default_models(self):
        st = nodes.seats(self.h, "alpha")
        self.assertEqual([(s["role"], s["provider"], s["model"], s["state"], s["pickup"]) for s in st["seats"]],
                         [("lead", "antigravity", "gemini-4-neon-xhigh", "empty", "clean start"),
                          ("middle", "antigravity", "gemini-4-carbon-high", "empty", "clean start"),
                          ("basement", "codex", "gpt-6.3-astra", "empty", "clean start")])
        self.assertEqual(self.seat("lead")["title"], "PM (Top Floor) · Neon")
        self.assertEqual(self.seat("middle")["title"], "Fat Middle (Carbon)")
        self.assertEqual(self.seat("basement")["title"], "Basement (Astra)")

    def test_seats_fill_from_the_projects_agents_and_inherit_only_recent_sessions(self):
        self.agent("base", "gpt-6.3-astra", 1, provider="codex")
        self.agent("front", "gemini-4-neon-xhigh", 40, provider="antigravity")  # older than 38 h: a clean start
        self.agent("mid", "gemini-4-carbon-high", 2, provider="antigravity")
        self.agent("spare", "gemini-4-neon-high", 90, provider="antigravity")
        self.assertEqual((self.seat("basement")["agent"], self.seat("basement")["pickup"]), ("base", "inherit session"))
        self.assertEqual((self.seat("lead")["agent"], self.seat("lead")["state"], self.seat("lead")["pickup"]),
                         ("front", "stale", "clean start"))
        self.assertEqual(self.seat("middle")["agent"], "mid")
        self.assertEqual(self.h.lead_of("alpha"), "front")  # a message to the project reaches PM (Top Floor)
        self.assertEqual([x["agent"] for x in nodes.seats(self.h, "alpha")["extras"]], ["spare"])

    def test_a_big_model_never_lands_in_a_middle_seat(self):
        self.agent("boss", "gemini-4-neon-xhigh", 1, provider="antigravity")
        self.agent("astra", "gpt-6.3-astra", 1, provider="codex")
        self.agent("third", "gemini-4-neon-high", 1, provider="antigravity")
        self.assertIsNone(self.seat("middle")["agent"])
        self.agent("carb", "gemini-4-carbon-high", 1, provider="antigravity")
        self.assertEqual(self.seat("middle")["agent"], "carb")
        self.assertEqual(self.seat("basement")["agent"], "astra")  # Astra suits Basement, never Fat Middle
        self.assertEqual(len(nodes.seats(self.h, "alpha")["extras"]), 1)

    def test_owner_swaps_a_seats_model_and_agent(self):
        self.agent("boss", "gpt-6.3-astra", 1, provider="codex")
        self.agent("worker", "gpt-5.5", 1, provider="codex")
        nodes.set_seat(self.h, "alpha", "lead", {"agent": "worker", "model": "gpt-5.5", "provider": "codex"})
        lead = self.seat("lead")
        self.assertEqual((lead["agent"], lead["model"], lead["provider"], lead["chosen"]), ("worker", "gpt-5.5", "codex", True))
        self.assertEqual(self.seat("basement")["agent"], "boss")
        with self.assertRaises(ValueError):
            nodes.set_seat(self.h, "alpha", "lead", {"agent": "nobody"})
        nodes.set_seat(self.h, "alpha", "lead", {"agent": "", "model": "", "provider": ""})
        self.assertEqual(self.seat("lead")["model"], "gemini-4-neon-xhigh")

    def test_wiki_has_goals_last_deliverable_nodes_and_sessions(self):
        self.agent("boss", "gemini-4-neon-xhigh", 1, provider="antigravity")
        w1 = fleet.work_add(self.h, {"title": "parser", "agent": "boss", "project": "alpha"})
        fleet.work_add(self.h, {"title": "docs", "project": "alpha"})
        self.h.s.x("UPDATE work SET status='done', done_at=? WHERE id=?", (iso_from_epoch(time.time()), w1["id"]))
        w = nodes.wiki(self.h, "alpha", talk=False)
        self.assertEqual(w["goals"]["goal"], "ship alpha")
        self.assertEqual(w["last_deliverable"]["work"]["title"], "parser")
        self.assertEqual([x["title"] for x in w["goals"]["open_work"]], ["docs"])
        self.assertEqual(w["sessions"]["live"][0]["seat"], "lead")
        md = nodes.markdown(w)
        for want in ("## Goals", "next step: write the parser", "## Last deliverable", "PM (Top Floor) · Neon", "## Sessions"):
            self.assertIn(want, md)
        self.assertIn("alpha", [r["project"] for r in nodes.index(self.h)["projects"]])

    def test_brief_names_the_role_and_carries_the_wiki(self):
        b = nodes.brief(self.h, "alpha", "basement")
        self.assertIn("You are the Basement (Astra) of project Alpha", b)
        self.assertIn("clean context", b)
        self.assertIn("ship alpha", b)

    def test_briefs_carry_the_same_facts_in_each_account_types_shape(self):
        self.assertIn("<project_wiki>", nodes.brief(self.h, "alpha", "lead", provider="antigravity"))
        codex = nodes.brief(self.h, "alpha", "basement", provider="codex")
        self.assertTrue(codex.startswith("## Role"))
        self.assertIn("## Rules\n- ", codex)
        small = nodes.brief(self.h, "alpha", "middle", provider="deepseek")
        self.assertNotIn("## Memory", small)
        for b in (codex, small):
            self.assertIn("ship alpha", b)

    def test_a_seat_lands_on_the_account_with_room_and_moves_type_when_none_has(self):
        accts = [{"name": "one", "kind": "claude"}, {"name": "two", "kind": "claude"}, {"name": "oai", "kind": "codex"}]
        lim = lambda pct: {"read_at": "x", "stale": False, "error": None, "limits": [{"key": "weekly", "used": pct}]}
        # Fail-closed default ban skips claude and lands directly on codex
        with mock.patch.object(nodes.discovery, "accounts", return_value=accts):
            self.assertIsNone(nodes.pick_account(self.h, "claude", "claude-opus-5-5", {"one": lim(80), "two": lim(20)}))
            self.assertEqual(nodes.place(self.h, "middle", "claude", "claude-sonnet-5-5",
                                         {"one": lim(20), "two": lim(20), "oai": lim(10)}), ("codex", "gpt-6.2-sol", "oai"))
        # Legacy placement coverage with owner explicitly unbanning claude
        provider_ban.set_policy(self.h.s, {"banned": []}, actor="owner")
        with mock.patch.object(nodes.discovery, "accounts", return_value=accts):
            self.assertEqual(nodes.pick_account(self.h, "claude", "claude-opus-5-5", {"one": lim(80), "two": lim(20)}), "two")
            # Graceful drain-to-zero: 97% still drains same provider before falling back
            self.assertEqual(nodes.place(self.h, "middle", "claude", "claude-sonnet-5-5",
                                         {"one": lim(99), "two": lim(97), "oai": lim(10)}), ("claude", "claude-sonnet-5-5", "two"))
            # At 100% across all claude accounts, falls back to codex
            self.assertEqual(nodes.place(self.h, "middle", "claude", "claude-sonnet-5-5",
                                         {"one": lim(100), "two": lim(100), "oai": lim(10)}), ("codex", "gpt-6.2-sol", "oai"))
            self.assertEqual(nodes.place(self.h, "middle", "claude", "claude-sonnet-5-5",
                                         {"one": lim(100), "two": lim(100), "oai": lim(100)}), (None, None, None))

    def test_one_setting_moves_every_seat_without_its_own_choice_to_another_account_type(self):
        self.assertIsNone(nodes.seats(self.h, "alpha")["default_provider"])
        nodes.set_seat(self.h, "alpha", "basement", {"provider": "codex", "model": "gpt-6-astra"})
        nodes.set_default_provider(self.h, "antigravity")
        st = nodes.seats(self.h, "alpha")
        self.assertEqual([(s["role"], s["provider"], s["model"]) for s in st["seats"]],
                         [("lead", "antigravity", "gemini-4-neon-xhigh"),
                          ("middle", "antigravity", "gemini-4-carbon-high"),
                          ("basement", "codex", "gpt-6-astra")])
        self.assertEqual(st["default_provider"], "antigravity")
        accts = [{"name": "g", "kind": "antigravity"}]
        with mock.patch.object(nodes.discovery, "accounts", return_value=accts):  # a seat that starts lands there
            self.assertEqual(nodes.place(self.h, "lead", *nodes.seat_default(self.h, "lead"), {}),
                             ("antigravity", "gemini-4-neon-xhigh", "g"))
        with self.assertRaises(ValueError):
            nodes.set_default_provider(self.h, "llama")
        nodes.set_default_provider(self.h, "")
        self.assertEqual(self.seat("lead")["model"], "gemini-4-neon-xhigh")

    def test_provision_defaults_creates_the_3_floor_template_unstarted(self):
        accts = [{"name": "agy-1", "kind": "antigravity", "config_dir": ""}, {"name": "oai-1", "kind": "codex", "config_dir": ""}]
        with mock.patch.object(nodes.discovery, "accounts", return_value=accts), \
                mock.patch.object(nodes.accounts, "usage", return_value={}):
            r = nodes.provision_defaults(self.h, "alpha")
        self.assertEqual([(c["role"], c["agent"], c["provider"], c["model"]) for c in r["created"]],
                         [("lead", "alpha-pm", "antigravity", "gemini-4-neon-xhigh"),
                          ("middle", "alpha-middle", "antigravity", "gemini-4-carbon-high"),
                          ("basement", "alpha-basement", "codex", "gpt-6.3-astra")])
        self.assertEqual(self.h.lead_of("alpha"), "alpha-pm")
        self.assertIsNone(self.h.s.agent("alpha-pm")["last_activity"])  # unstarted, 0 processes

    def test_an_agent_held_in_reserve_fills_no_seat(self):
        self.agent("spare", "gemini-4-neon-xhigh", 1, provider="antigravity")
        self.assertEqual(self.seat("lead")["agent"], "spare")  # a Neon agent takes the empty PM seat by itself
        st = nodes.set_reserve(self.h, "alpha", "spare")
        self.assertIsNone(self.seat("lead")["agent"])
        self.assertEqual([(x["agent"], x["reserve"]) for x in st["extras"]], [("spare", True)])
        self.assertEqual(self.h.lead_of("alpha"), "spare")  # alone on the project, it still answers for it
        self.agent("worker", "gemini-4-carbon-high", 2, provider="antigravity")
        self.assertEqual(self.h.lead_of("alpha"), "worker")  # with anyone else there, a message never lands on it
        nodes.set_reserve(self.h, "alpha", "spare", False)
        self.assertEqual(self.seat("lead")["agent"], "spare")
        with self.assertRaises(ValueError):
            nodes.set_reserve(self.h, "alpha", "nobody")

    def test_pickup_inherits_a_recent_session_clears_an_old_one_and_starts_an_empty_seat(self):
        self.agent("boss", "gemini-4-neon-xhigh", 1, provider="antigravity")
        self.agent("worker", "gemini-4-carbon-high", 50, provider="antigravity")
        self.assertEqual(nodes.pickup(self.h, "alpha", "lead")["action"], "inherited")
        self.assertEqual(self.h.s.messages("boss"), [])
        r = nodes.pickup(self.h, "alpha", "middle")
        self.assertEqual((r["agent"], r["action"]), ("worker", "rebriefed"))
        bodies = sorted(m["body"] for m in self.h.s.messages("worker"))
        self.assertIn("You are the Fat Middle (Carbon) of project Alpha", bodies[0])
        def made(b):
            self.h.s.add_agent({"id": "alpha-basement", "project": "alpha", "title": "Basement (Astra)", "provider": "codex",
                                "account": "oai", "mode": "terminal", "session_id": None, "cwd": TMP, "state": "idle"})
            return {"id": "alpha-basement"}
        with mock.patch.object(nodes, "place", return_value=("codex", "gpt-6.3-astra", "oai")), \
                mock.patch.object(self.h, "create_agent", side_effect=made) as mk:
            r = nodes.pickup(self.h, "alpha", "basement")
        self.assertEqual((r["action"], r["agent"], r["moved"]), ("started", "alpha-basement", False))
        self.assertIn("You are the Basement (Astra)", mk.call_args[0][0]["prompt"])
        self.assertEqual(self.seat("basement")["chosen"], True)

    def test_fold_retires_idle_agents_outside_the_seats_and_hands_their_work_to_the_lead(self):
        self.agent("boss", "gemini-4-neon-xhigh", 1, provider="antigravity")
        self.agent("worker", "gpt-6.3-astra", 1, provider="codex")
        self.agent("spare", "gemini-4-neon-high", 5, provider="antigravity")
        self.agent("midturn", "gemini-4-neon-high", 6, provider="antigravity")
        w = fleet.work_add(self.h, {"title": "spare's item", "agent": "spare", "project": "alpha"})
        self.h.s.enqueue("midturn", "still to do", frm="owner")
        r = nodes.fold(self.h, "alpha")
        self.assertEqual(([f["agent"] for f in r["folded"]], r["left_busy"]), (["spare"], ["midturn"]))
        self.assertTrue(self.h.s.agent("spare")["gone"])
        self.assertFalse(self.h.s.agent("worker")["gone"])
        self.assertEqual(self.h.s.one("SELECT agent FROM work WHERE id=?", (w["id"],))["agent"], "boss")

    def test_recap_shows_the_conversation_that_ended_until_the_owner_dismisses_it(self):
        from switchboard import memory
        self.agent("boss", "gemini-4-neon-xhigh", 1, provider="antigravity")
        a = self.h.s.agent("boss")
        self.assertIsNone(memory.recap(self.h.s, a))
        outline = {"sections": [{"h": "ASKED", "points": [{"t": "fix it", "m": [1]}]},
                                {"h": "DONE", "points": [{"t": "parser fixed", "m": [4]}]}]}
        self.h.s.x("INSERT INTO memory_sessions(project,agent,provider,session_id,why,state,summary,outline,last_said,created_at) "
                   "VALUES('alpha','boss','antigravity','old-session','cleared automatically','done','Fixed the parser.',?,'All done.','2026-11-10T00:00:00Z')",
                   (json.dumps(outline),))
        r = memory.recap(self.h.s, a)
        self.assertEqual((r["summary"], r["sections"], r["last_said"]),
                         ("Fixed the parser.", [{"h": "DONE", "points": ["parser fixed"]}], "All done."))
        self.assertEqual(self.h.agent_view(a)["recap"]["n"], r["n"])
        memory.recap_seen(self.h.s, "boss", r["n"])
        self.assertIsNone(memory.recap(self.h.s, a))

    def test_standardize_renames_pins_and_adds_an_unpinged_pm_neon(self):
        self.agent("brain", "gpt-6.3-astra", 1, provider="codex")
        self.agent("doer", "gemini-4-carbon-high", 2, provider="antigravity")
        self.h.s.upsert_project({"id": "alpha", "lead": "brain"})  # an Astra lead moves to Basement; PM (Top Floor) is Neon
        sid = self.h.s.agent("brain")["session_id"]
        with mock.patch.object(nodes, "place", return_value=("antigravity", "gemini-4-neon-xhigh", "agy-1")), \
                mock.patch.object(nodes.discovery, "accounts", return_value=[{"name": "agy-1", "kind": "antigravity", "config_dir": ""}]):
            r = nodes.standardize(self.h, "alpha")
        self.assertEqual({x["agent"]: x["now"] for x in r["renamed"]}, {"brain": "Basement (Astra)", "doer": "Fat Middle (Carbon)"})
        self.assertEqual(self.h.s.agent("brain")["session_id"], sid)  # the conversation is untouched
        lead = self.h.s.agent(r["created"]["agent"])
        self.assertEqual((lead["id"], lead["title"], lead["model"]), ("alpha-pm", "PM (Top Floor) · Neon", "gemini-4-neon-xhigh"))
        self.assertEqual(self.h.s.messages("alpha-pm"), [])  # made, not pinged
        self.assertEqual((self.seat("lead")["agent"], self.seat("lead")["pickup"]), ("alpha-pm", "clean start"))
        self.agent("newer", "gpt-6.3-astra", 0, provider="codex")
        self.assertEqual(self.seat("basement")["agent"], "brain")  # pinned: a more recent Astra does not take the seat
        self.h.send({"to": "alpha", "body": "hello pm", "from": "owner"})
        bodies = [m["body"] for m in sorted(self.h.s.messages("alpha-pm"), key=lambda m: m["created_at"])]
        self.assertEqual(len(bodies), 2)
        self.assertTrue(any("You are the PM (Top Floor) · Neon of project Alpha" in b for b in bodies))



class MarkTests(unittest.TestCase):
    """The owner's pins from an agent's pane: lead, illustrator, architect."""
    setUp, agent, seat = NodeTests.setUp, NodeTests.agent, NodeTests.seat

    def test_pinning_the_lead_moves_where_a_message_to_the_project_lands(self):
        self.agent("front", "claude-opus-5-5", 1)
        self.agent("neon", "gemini-pro-orchestrator-neon", 5, provider="antigravity")
        self.assertEqual(self.h.lead_of("alpha"), "front")
        self.assertEqual(nodes.marks(self.h, "alpha")["front"]["lead"], "auto")
        r = nodes.set_mark(self.h, "alpha", "lead", "neon")
        self.assertEqual((r["lead"], r["marks"]["neon"]["lead"], self.seat("lead")["agent"]), ("neon", "on", "neon"))
        self.assertNotIn("lead", r["marks"].get("front", {}))
        self.assertEqual(self.h.agent_view(self.h.s.agent("neon"))["marks"], {"lead": "on"})
        r = nodes.set_mark(self.h, "alpha", "lead", "neon", on=False)  # unpinned: the hub chooses again
        self.assertEqual((r["lead"], r["marks"]["front"]["lead"]), ("front", "auto"))

    def test_lead_and_architect_can_be_one_agent_and_the_illustrator_keeps_out_of_the_seats(self):
        self.agent("front", "claude-opus-5-5", 1)
        self.agent("brain", "claude-fable-5-2", 1)
        self.agent("pen", "claude-haiku-5-5", 1)
        nodes.set_mark(self.h, "alpha", "lead", "front")
        r = nodes.set_mark(self.h, "alpha", "architect", "front")
        self.assertEqual(r["marks"]["front"], {"lead": "on", "architect": "on"})  # one agent may be both
        self.assertEqual((self.seat("lead")["agent"], self.seat("architect")["agent"]), ("front", "front"))
        self.assertEqual(self.seat("tasker")["agent"], "pen")
        r = nodes.set_mark(self.h, "alpha", "illustrator", "pen")
        self.assertEqual(r["marks"]["pen"], {"illustrator": "on"})
        self.assertIsNone(self.seat("tasker")["agent"])
        self.assertNotIn("pen", [x["agent"] for x in nodes.fold(self.h, "alpha")["folded"]])
        self.assertFalse(self.h.s.agent("pen").get("gone"))
        with self.assertRaises(ValueError):
            nodes.set_mark(self.h, "alpha", "boss", "pen")
        with self.assertRaises(ValueError):
            nodes.set_mark(self.h, "alpha", "lead", "nobody")

    def test_project_pin_persists_and_orders_pinned_first(self):
        self.h.s.upsert_project({"id": "zebra", "name": "Zebra"})
        self.assertFalse(self.h.s.project("zebra")["pinned"])
        self.h.s.upsert_project({"id": "zebra", "pinned": True})
        self.assertTrue(self.h.s.project("zebra")["pinned"])
        # Unrelated upsert preserves pinned flag
        self.h.s.upsert_project({"id": "zebra", "goal": "keep pin"})
        self.assertTrue(self.h.s.project("zebra")["pinned"])
        # Store.projects() orders pinned ahead of unpinned
        ids = [p["id"] for p in self.h.s.projects()]
        self.assertEqual(ids[0], "zebra")
        # project_view exposes pinned
        pv = self.h.project_view(self.h.s.project("zebra"), [])
        self.assertTrue(pv["pinned"])
        self.h.s.upsert_project({"id": "zebra", "pinned": False})
        self.assertFalse(self.h.s.project("zebra")["pinned"])


if __name__ == "__main__":
    unittest.main()
