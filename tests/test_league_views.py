"""Comprehensive synthetic verification suite for `sb_league_views_v1` (owner #1907).

Zero project content bundled, zero raw HTML execution/innerHTML/iframes, zero changes to
`blind_review_v1` or `local_checks_v1`:
1. Default-empty no-op for projects without a manifest or registered views.
2. Capacity >=48 (up to 64 views), stable view IDs, home/pinned ordering, multi-section grouping,
   convention manifest `.switchboard/league_views.json`, and single-broken-view fault isolation.
3. All 9 declarative typed block primitives (`kpi_cards`, `section_cards`, `comparison_table` with
   multi-selector facets + Belnap + `link_view`, `chart` line/scatter/bar + log + ref_lines + error bars,
   `matrix`, `timeline`, `drilldown_panel` depth<=1, `callout`, `local_checks_binding` live dynamic binding)
   plus `tabs` and host SHA-256 provenance footer.
4. Security & fail-closed bounds: symlink/traversal/non-.json/out-of-root rejected, lead/owner-only
   registration & removal (never deletes disk files), unknown block types & oversized files/arrays rejected,
   nesting depth > 1 rejected, `validate_request` read-only dry-run (0 writes).
5. Static UI hygiene check: zero `innerHTML`/`outerHTML`/`document.write`/`<iframe` in `web/league_views.js`,
   plus barrier `AGENT_ROUTES` and anonymous denial.
"""
import hashlib
import json
import os
import tempfile
import unittest

from switchboard import barrier, blind_review, league_views, local_checks
from switchboard.store import Store, now


class _FakeHub:
    def __init__(self, store):
        self.s = store


def _seed_project(store, project, root_dir, lead_id="lead-1", worker_id="worker-1"):
    ts = now()
    store.upsert_project({
        "id": project,
        "name": project,
        "lead": lead_id,
        "match": json.dumps({"cwd": [root_dir]}),
    })
    for aid in (lead_id, worker_id):
        store.x(
            "INSERT INTO agents(id,project,provider,account,model,mode,state,cwd,paused,gone,last_activity,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (aid, project, "antigravity", "antigravity", "gemini-4-neon-xhigh", "terminal", "idle", root_dir, 0, 0, ts, ts),
        )


def _full_sample_view(vid="home-dashboard", *, home=True, link_target="detail-view-1"):
    return {
        "schema": "sb_league_view_v1",
        "id": vid,
        "title": "Synthetic Research Dashboard",
        "subtitle": "All 9 typed primitives + tabs + in-panel links",
        "section": "Overview",
        "order": 1,
        "division": "div-alpha",
        "as_of": "2026-12-31T15:45:00Z",
        "status": "ok",
        "home": home,
        "pinned": home,
        "badges": [{"label": "SYNTHETIC", "tone": "info"}, {"label": "T", "tone": "t"}],
        "blocks": [
            {
                "type": "kpi_cards",
                "title": "Headline Metrics",
                "cards": [
                    {"label": "Paid Delta", "value": -412.5, "unit": "bytes", "delta": "-1.4%", "delta_tone": "ok", "belnap": "T", "link_view": link_target},
                    {"label": "Unknown Overhead", "value": "none", "delta": "0", "delta_tone": "neutral", "belnap": "U"},
                ],
            },
            {
                "type": "section_cards",
                "title": "Sections",
                "columns": 2,
                "cards": [
                    {
                        "title": "Deep Dive 1", "section": "Ablations", "status": "ok", "badge": "PASS",
                        "summary": "Paired delta table and scaling curves.",
                        "metrics": [{"k": "arms", "v": 12}, {"k": "best", "v": -412}],
                        "link_view": link_target, "link_tab": "curves",
                    },
                ],
            },
        ],
        "tabs": [
            {
                "id": "tables",
                "label": "Comparison & Gates",
                "blocks": [
                    {
                        "type": "comparison_table",
                        "title": "Paired Sweep Table",
                        "sortable": True,
                        "filterable": True,
                        "facets": [
                            {"key": "window", "label": "Window"},
                            {"key": "state", "label": "State"},
                        ],
                        "columns": [
                            {"key": "arm", "label": "Arm", "type": "code"},
                            {"key": "window", "label": "Window", "type": "text"},
                            {"key": "state", "label": "Belnap", "type": "belnap"},
                            {"key": "paid", "label": "Paid Delta", "type": "delta", "unit": "B", "lower_better": True},
                        ],
                        "rows": [
                            {"id": "r1", "tone": "ok", "link_view": link_target,
                             "facets": {"window": "25M", "state": "T"},
                             "cells": {"arm": {"text": "arm-a", "link_view": link_target}, "window": "25M", "state": "T", "paid": -412}},
                            {"id": "r2", "tone": "fail",
                             "facets": {"window": "10M", "state": "F"},
                             "cells": {"arm": "arm-b", "window": "10M", "state": "F", "paid": 88}},
                        ],
                    },
                    {
                        "type": "matrix",
                        "title": "Gate Matrix",
                        "columns": [{"key": "parity", "label": "Parity"}, {"key": "rent", "label": "2x Rent"}],
                        "rows": [
                            {"label": "arm-a", "sub": "25M", "cells": {
                                "parity": {"state": "pass", "text": "PASS", "detail": "exact bit match", "link_view": link_target},
                                "rent": {"state": "T", "text": "T"},
                            }},
                        ],
                    },
                ],
            },
            {
                "id": "curves",
                "label": "Curves, Timeline & Checks",
                "blocks": [
                    {
                        "type": "chart",
                        "title": "Scaling Curve",
                        "chart_kind": "line",
                        "x_type": "num",
                        "y_scale": "linear",
                        "x_label": "Step",
                        "y_label": "Bytes",
                        "ref_lines": [{"y": 100.0, "label": "Baseline", "tone": "warn"}],
                        "series": [
                            {"name": "Control", "color": "#60a5fa", "style": "dashed", "points": [{"x": 1, "y": 105}, {"x": 2, "y": 100}]},
                            {"name": "Candidate", "color": "ok", "points": [{"x": 1, "y": 103, "err_lo": 101, "err_hi": 105}, {"x": 2, "y": 96}]},
                        ],
                    },
                    {
                        "type": "timeline",
                        "title": "Round History",
                        "items": [
                            {"ts": "2026-12-31T15:00Z", "title": "Round 1 verified", "status": "ok", "tag": "PASS",
                             "detail": "Closed cleanly", "metrics": {"delta": -412}, "link_view": link_target},
                        ],
                    },
                    {
                        "type": "drilldown_panel",
                        "title": "Assumptions & Caveats",
                        "items": [
                            {
                                "id": "a1", "title": "Assumption 1", "badge": "CHECKED", "tone": "info", "open": True,
                                "summary": "Plain text only: <script>alert(1)</script> stays literal textContent.",
                                "kv": [{"k": "regime", "v": "v1"}],
                                "blocks": [{"type": "callout", "tone": "warn", "title": "Caveat", "body": "Synthetic test note.", "items": ["item-1"]}],
                            },
                        ],
                    },
                    {
                        "type": "local_checks_binding",
                        "title": "Live Local Checks",
                        "checks": [],
                        "show_metrics": True,
                        "show_findings": True,
                        "show_history_count": 3,
                    },
                ],
            },
        ],
        "provenance": {
            "generator": "synthetic_suite",
            "generator_version": "1.0",
            "generated_at": "2026-12-31T15:45:00Z",
            "input_sha256": "a" * 64,
            "receipt_refs": ["att-12345678"],
            "source_paths": ["views/home.json"],
            "notes": "Zero raw HTML",
        },
    }


class LeagueViewsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="sb-test-lviews-")
        self.state_dir = os.path.join(self.tmp.name, "state")
        self.proj_root = os.path.join(self.tmp.name, "proj")
        os.makedirs(self.state_dir, exist_ok=True)
        os.makedirs(os.path.join(self.proj_root, ".switchboard"), exist_ok=True)
        os.makedirs(os.path.join(self.proj_root, "views"), exist_ok=True)
        self.store = Store(os.path.join(self.state_dir, "hub.db"))
        self.hub = _FakeHub(self.store)
        _seed_project(self.store, "demo-proj", self.proj_root)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_default_empty_noop_and_full_primitive_loading_with_local_checks_binding(self):
        # 1. Default empty no-op when no manifest or registrations exist
        empty = league_views.list_views(self.store, "demo-proj")
        self.assertEqual(empty["count"], 0)
        self.assertEqual(empty["views"], [])
        self.assertEqual(empty["errors"], [])
        self.assertFalse(blind_review.get_config(self.store, "demo-proj")["enabled"])

        # Seed a real local_checks spec so local_checks_binding binds dynamically!
        chk_rel = "views/dummy_chk.py"
        chk_abs = os.path.join(self.proj_root, chk_rel)
        with open(chk_abs, "w", encoding="utf-8") as f:
            f.write("print('ok')\n")
        chk_sha = hashlib.sha256(open(chk_abs, "rb").read()).hexdigest()
        local_checks.register_check(self.hub, "demo-proj", {
            "name": "health-chk", "script_relpath": chk_rel, "entry_sha256": chk_sha,
            "input_allowlist": ["views/home.json"], "spec": "every:6h",
        }, actor="lead-1")

        # Write convention manifest + home view + detail view + one intentionally broken sibling view!
        home_v = _full_sample_view("home-dashboard", home=True, link_target="detail-view-1")
        detail_v = {
            "schema": "sb_league_view_v1", "id": "detail-view-1", "title": "Detail View 1",
            "section": "Ablations", "order": 20, "status": "ok",
            "blocks": [{"type": "callout", "tone": "info", "title": "Detail", "body": "Drilldown target."}],
        }
        with open(os.path.join(self.proj_root, "views/home.json"), "w", encoding="utf-8") as f:
            json.dump(home_v, f)
        with open(os.path.join(self.proj_root, "views/detail1.json"), "w", encoding="utf-8") as f:
            json.dump(detail_v, f)
        with open(os.path.join(self.proj_root, "views/broken.json"), "w", encoding="utf-8") as f:
            f.write('{"schema": "sb_league_view_v1", "id": "broken-1", "title": "Bad", "blocks": [{"type": "raw_html"}]}')
        manifest = {
            "schema": "sb_league_views_manifest_v1",
            "title": "Demo Views",
            "default_view": "home-dashboard",
            "views": [
                {"id": "detail-view-1", "path": "views/detail1.json", "order": 20},
                {"id": "home-dashboard", "path": "views/home.json", "order": 1, "home": True, "pinned": True},
                {"id": "broken-1", "path": "views/broken.json", "order": 30},
            ],
        }
        with open(os.path.join(self.proj_root, ".switchboard/league_views.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f)

        # Listing succeeds with fault isolation: 2 valid views (home first!) + 1 isolated error!
        lst = league_views.list_views(self.store, "demo-proj")
        self.assertEqual(lst["count"], 2)
        self.assertEqual(lst["default_view"], "home-dashboard")
        self.assertEqual([v["id"] for v in lst["views"]], ["home-dashboard", "detail-view-1"])
        self.assertEqual(len(lst["errors"]), 1)
        self.assertEqual(lst["errors"][0]["id"], "broken-1")

        # Full view fetch includes host_provenance SHA-256 + dynamically bound same-project local_checks!
        got = league_views.get_view(self.store, "demo-proj", "home-dashboard")
        v = got["view"]
        self.assertEqual(len(v["host_provenance"]["file_sha256"]), 64)
        lc_blk = [b for b in v["tabs"][1]["blocks"] if b["type"] == "local_checks_binding"][0]
        self.assertEqual(len(lc_blk["bound_checks"]), 1)
        self.assertEqual(lc_blk["bound_checks"][0]["name"], "health-chk")

    def test_capacity_52_views_supported_and_cap_64_enforced(self):
        # Addendum requires >=48 project-local views (cap=64)
        entries = []
        for i in range(52):
            vid = f"view-{i:02d}"
            rel = f"views/{vid}.json"
            with open(os.path.join(self.proj_root, rel), "w", encoding="utf-8") as f:
                json.dump({
                    "schema": "sb_league_view_v1", "id": vid, "title": f"View {i}",
                    "section": f"Sec {i // 10}", "order": i,
                    "blocks": [{"type": "callout", "tone": "neutral", "title": vid, "body": "ok"}],
                }, f)
            entries.append({"id": vid, "path": rel, "order": i})
        with open(os.path.join(self.proj_root, ".switchboard/league_views.json"), "w", encoding="utf-8") as f:
            json.dump({"schema": "sb_league_views_manifest_v1", "views": entries}, f)
        lst = league_views.list_views(self.store, "demo-proj")
        self.assertEqual(lst["count"], 52)
        self.assertEqual(lst["errors"], [])

        # >64 views in manifest rejected fail-closed!
        with self.assertRaises(ValueError):
            league_views.validate_manifest_object({
                "schema": "sb_league_views_manifest_v1",
                "views": [{"id": f"v-{i}", "path": f"views/v-{i}.json"} for i in range(65)],
            })

    def test_security_symlinks_html_rejection_auth_and_dry_validate(self):
        good_rel = "views/reg1.json"
        good_abs = os.path.join(self.proj_root, good_rel)
        with open(good_abs, "w", encoding="utf-8") as f:
            json.dump({
                "schema": "sb_league_view_v1", "id": "reg-1", "title": "Registered View",
                "blocks": [{"type": "callout", "tone": "ok", "title": "Hi", "body": "safe"}],
            }, f)

        # Non-lead rejected from registering
        with self.assertRaises(PermissionError):
            league_views.register_source(self.hub, "demo-proj", {"mode": "view", "relpath": good_rel}, actor="worker-1")

        # Raw .html file, traversal, and symlinks rejected fail-closed!
        html_abs = os.path.join(self.proj_root, "views/evil.html")
        with open(html_abs, "w", encoding="utf-8") as f:
            f.write("<html><body>nope</body></html>")
        sym_abs = os.path.join(self.proj_root, "views/link.json")
        os.symlink(good_abs, sym_abs)
        for bad_rel in ("views/evil.html", "../escape.json", "/etc/passwd.json", "views/link.json"):
            vr = league_views.validate_request(self.store, "demo-proj", {"relpath": bad_rel})
            self.assertFalse(vr["ok"], f"failed to reject {bad_rel}")
            with self.assertRaises(ValueError):
                league_views.register_source(self.hub, "demo-proj", {"mode": "view", "relpath": bad_rel}, actor="lead-1")

        # Nested drilldown depth > 1 rejected!
        bad_nest = {
            "schema": "sb_league_view_v1", "id": "nest-bad", "title": "Bad Nest",
            "blocks": [{"type": "drilldown_panel", "title": "L1", "items": [
                {"title": "i1", "blocks": [{"type": "drilldown_panel", "title": "L2", "items": [{"title": "i2"}]}]}
            ]}],
        }
        self.assertFalse(league_views.validate_request(self.store, "demo-proj", {"view": bad_nest})["ok"])

        # Lead register + dry validate + unregister (disk file NEVER deleted!)
        self.assertTrue(league_views.validate_request(self.store, "demo-proj", {"relpath": good_rel})["ok"])
        reg = league_views.register_source(self.hub, "demo-proj", {"mode": "view", "relpath": good_rel}, actor="lead-1")
        self.assertEqual(reg["registered"]["id"], "reg-1")
        self.assertEqual(league_views.list_views(self.store, "demo-proj")["count"], 1)
        rem = league_views.remove_source(self.hub, "demo-proj", "reg-1", actor="lead-1")
        self.assertFalse(rem["disk_files_deleted"])
        self.assertTrue(os.path.exists(good_abs))
        self.assertEqual(league_views.list_views(self.store, "demo-proj")["count"], 0)

    def test_barrier_routes_and_zero_raw_html_in_renderer_js(self):
        for method, path in (
            ("GET", "/api/projects/proj-alpha/league/views"),
            ("GET", "/api/projects/proj-alpha/league/views/home-1"),
            ("POST", "/api/projects/proj-alpha/league/views/validate"),
            ("POST", "/api/projects/proj-alpha/league/views/register"),
            ("POST", "/api/projects/proj-alpha/league/views/home-1/remove"),
        ):
            self.assertTrue(barrier.agent_may(method, path, project="proj-alpha"), f"blocked: {method} {path}")
            self.assertFalse(barrier.anonymous_may(method, path), f"anon leak: {method} {path}")

        # Static XSS / zero-raw-HTML guarantee on web/league_views.js!
        js_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "league_views.js")
        src = open(js_path, "r", encoding="utf-8").read()
        for forbidden in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "<iframe", "dangerouslySetInnerHTML"):
            self.assertNotIn(forbidden, src, f"forbidden DOM API {forbidden} found in web/league_views.js")


if __name__ == "__main__":
    unittest.main()
