"""Project-local declarative typed League Research Views (`sb_league_views_v1`, owner #1907).

Renders rich project-local research dashboards directly inside Switchboard's existing League button
(`#/league/<project>`) from validated, strictly project-local regular JSON files:
- Zero project content bundled into Switchboard releases.
- Zero raw HTML execution, zero `innerHTML`, zero `<iframe>`, zero external tabs.
- Same-project isolation, no symlinks along any path segment, no traversal, no Box mounts.
- Fail-closed bounds per view (one broken/oversized view never breaks sibling views or League).
- Native read-only dynamic binding to same-project `sb_local_checks_v1` latest status & results.
- Default-empty / no-op for projects with no manifest or registered views.
"""
import hashlib
import json
import math
import os
import re
import stat

from . import barrier, local_checks, nodes
from .store import iso_from_epoch, now

SCHEMA_VERSION = "sb_league_views_v1"
MANIFEST_SCHEMA = "sb_league_views_manifest_v1"
VIEW_SCHEMA = "sb_league_view_v1"
CONVENTION_MANIFEST_REL = ".switchboard/league_views.json"

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
COLOR_RE = re.compile(r"^(?:#[0-9a-fA-F]{3,8}|[a-z][a-z0-9_-]{0,23})$")

MAX_VIEWS_PER_PROJECT = 64
MAX_MANIFEST_BYTES = 512 * 1024
MAX_VIEW_BYTES = 2 * 1024 * 1024
MAX_BLOCKS_PER_VIEW = 48
MAX_TABS_PER_VIEW = 12
MAX_BADGES = 16
MAX_KPI_CARDS = 24
MAX_SECTION_CARDS = 64
MAX_TABLE_COLS = 32
MAX_TABLE_ROWS = 500
MAX_TABLE_FACETS = 8
MAX_CHART_SERIES = 16
MAX_CHART_POINTS_PER_SERIES = 2000
MAX_CHART_POINTS_TOTAL = 8000
MAX_CHART_REF_LINES = 12
MAX_MATRIX_COLS = 32
MAX_MATRIX_ROWS = 200
MAX_TIMELINE_ITEMS = 200
MAX_DRILLDOWN_ITEMS = 64
MAX_DRILLDOWN_NESTED_BLOCKS = 8
MAX_DRILLDOWN_KV = 32
MAX_CALLOUT_ITEMS = 32
MAX_PROVENANCE_REFS = 64
MAX_TITLE_CHARS = 160
MAX_LABEL_CHARS = 120
MAX_TEXT_CHARS = 1000

ALLOWED_VIEW_STATUSES = frozenset({"ok", "warn", "fail", "unknown", "draft", "info", "neutral"})
ALLOWED_TONES = frozenset({"neutral", "ok", "warn", "fail", "info", "highlight", "t", "f", "b", "u"})
ALLOWED_BELNAP = frozenset({"T", "F", "B", "U"})
ALLOWED_COL_TYPES = frozenset({"text", "num", "delta", "pct", "badge", "belnap", "code"})
ALLOWED_ALIGN = frozenset({"left", "right", "center"})
ALLOWED_CHART_KINDS = frozenset({"line", "scatter", "bar"})
ALLOWED_MATRIX_STATES = frozenset({"pass", "fail", "warn", "unknown", "na", "info", "T", "F", "B", "U"})
ALLOWED_BLOCK_TYPES = frozenset({
    "kpi_cards",
    "section_cards",
    "comparison_table",
    "chart",
    "matrix",
    "timeline",
    "drilldown_panel",
    "callout",
    "local_checks_binding",
})
FORBIDDEN_PREFIXES = ("/mnt/storage/Box",)

BOUNDARIES = {
    "schema": SCHEMA_VERSION,
    "manifest_schema": MANIFEST_SCHEMA,
    "view_schema": VIEW_SCHEMA,
    "convention_manifest": CONVENTION_MANIFEST_REL,
    "default_empty_noop": True,
    "raw_html_allowed": False,
    "iframe_allowed": False,
    "project_content_bundled_in_sb": False,
    "symlinks_or_traversal_allowed": False,
    "cross_project_data": False,
    "max_views_per_project": MAX_VIEWS_PER_PROJECT,
    "max_manifest_bytes": MAX_MANIFEST_BYTES,
    "max_view_bytes": MAX_VIEW_BYTES,
    "max_blocks_per_view": MAX_BLOCKS_PER_VIEW,
    "max_tabs_per_view": MAX_TABS_PER_VIEW,
    "max_table_rows": MAX_TABLE_ROWS,
    "max_table_facets": MAX_TABLE_FACETS,
    "max_chart_points_total": MAX_CHART_POINTS_TOTAL,
    "max_matrix_rows": MAX_MATRIX_ROWS,
    "max_timeline_items": MAX_TIMELINE_ITEMS,
    "allowed_block_types": sorted(ALLOWED_BLOCK_TYPES),
    "supports_in_panel_view_links": True,
    "supports_local_checks_binding": True,
    "modifies_blind_review": False,
    "modifies_local_checks": False,
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS league_view_sources (
  project TEXT NOT NULL,
  source_id TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'view',
  relpath TEXT NOT NULL,
  project_root TEXT NOT NULL,
  registered_by TEXT NOT NULL DEFAULT 'owner',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (project, source_id)
);
CREATE INDEX IF NOT EXISTS league_view_sources_proj ON league_view_sources(project, mode, source_id);
"""

# Lightweight (path -> (mtime_ns, size, sha256, raw_obj)) read cache so UI polling stays <2ms
_FILE_CACHE = {}
_FILE_CACHE_MAX = 256


def ensure_schema(store):
    """Idempotently create `league_view_sources` metadata table."""
    with store.lock:
        store.db.executescript(SCHEMA)


def _require_lead_or_owner(hub, project, actor):
    if not actor or actor in ("owner", "system"):
        return
    ag = hub.s.agent(actor)
    if not ag:
        raise PermissionError(f"unknown actor {actor!r} cannot register/modify league views")
    if barrier.unlimited(ag.get("project")):
        return
    if (ag.get("project") or "") != project:
        raise PermissionError(f"actor {actor!r} cannot modify league views in project {project!r}")
    p = hub.s.project(project) or {}
    if p.get("lead") == actor:
        return
    st = nodes.seats(hub, project)
    for seat in st.get("seats") or []:
        if seat.get("role") == "lead" and seat.get("agent") == actor:
            return
    raise PermissionError(f"only the lead of project {project!r} or owner may register/modify league views")


def _safe_str(v, max_len, path, *, required=False):
    if v is None:
        if required:
            raise ValueError(f"{path}: required string is missing")
        return ""
    if not isinstance(v, (str, int, float, bool)):
        raise ValueError(f"{path}: expected scalar string/number, got {type(v).__name__}")
    s = str(v).strip()
    if required and not s:
        raise ValueError(f"{path}: required string is empty")
    if len(s) > max_len:
        raise ValueError(f"{path}: string length {len(s)} exceeds cap {max_len}")
    return s


def _safe_id(v, path, *, required=True):
    s = _safe_str(v, 64, path, required=required)
    if s and not ID_RE.fullmatch(s):
        raise ValueError(f"{path}: invalid id {s!r} (expected ^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$)")
    return s


def _safe_num(v, path):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{path}: expected finite number, got {type(v).__name__}")
    if isinstance(v, float) and not math.isfinite(v):
        raise ValueError(f"{path}: non-finite number rejected")
    return v


def _safe_scalar(v, path, max_len=MAX_TEXT_CHARS):
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return _safe_num(v, path)
    if isinstance(v, str):
        if len(v) > max_len:
            raise ValueError(f"{path}: string length {len(v)} exceeds cap {max_len}")
        return v
    raise ValueError(f"{path}: expected scalar value, got {type(v).__name__}")


def _safe_tone(v, path, default="neutral"):
    if v is None or v == "":
        return default
    t = str(v).strip().lower()
    if t not in ALLOWED_TONES:
        raise ValueError(f"{path}: invalid tone {v!r}")
    return t


def _safe_link_fields(obj, path):
    out = {}
    lv = obj.get("link_view")
    if lv is not None and str(lv).strip():
        out["link_view"] = _safe_id(lv, f"{path}.link_view", required=True)
    lt = obj.get("link_tab")
    if lt is not None and str(lt).strip():
        out["link_tab"] = _safe_id(lt, f"{path}.link_tab", required=True)
    return out


def _verify_json_file(project_root, relpath, max_bytes):
    """Fail-closed path validation: regular JSON file inside `project_root`, zero symlinks/traversal/Box."""
    root_real = os.path.realpath(project_root)
    if not root_real or root_real == "/" or not os.path.isdir(root_real):
        raise ValueError("invalid project root")
    if any(root_real.startswith(fp) for fp in FORBIDDEN_PREFIXES):
        raise ValueError("forbidden project root mount")
    if not isinstance(relpath, str) or not relpath.strip() or "\x00" in relpath:
        raise ValueError("relpath must be a non-empty relative POSIX path")
    rel = relpath.strip()
    if rel.startswith("/") or "\\" in rel:
        raise ValueError(f"relpath {rel!r} must be relative POSIX path")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"relpath {rel!r} contains forbidden traversal or empty segment")
    if not rel.lower().endswith(".json"):
        raise ValueError(f"relpath {rel!r} must be a .json file (raw HTML/markup files are forbidden)")

    cur = root_real
    for seg in parts:
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            raise ValueError(f"relpath {rel!r} traverses a symlink (rejected)")
    try:
        st = os.lstat(cur)
    except OSError:
        raise FileNotFoundError(f"file not found: {rel!r}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"relpath {rel!r} is not a regular file")
    if st.st_size < 2 or st.st_size > max_bytes:
        raise ValueError(f"file {rel!r} size {st.st_size} bytes exceeds cap ({max_bytes} B)")
    real_cur = os.path.realpath(cur)
    if not (real_cur == cur and real_cur.startswith(root_real + os.sep)):
        raise ValueError(f"relpath {rel!r} escapes project root")
    if any(real_cur.startswith(fp) for fp in FORBIDDEN_PREFIXES):
        raise ValueError(f"relpath {rel!r} hits forbidden mount")
    return cur, st


def _load_json_cached(abs_path, st, max_bytes):
    key = abs_path
    sig = (st.st_mtime_ns, st.st_size)
    cached = _FILE_CACHE.get(key)
    if cached and cached[0] == sig:
        return cached[1], cached[2]
    with open(abs_path, "rb") as f:
        raw = f.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(f"file exceeds byte cap ({max_bytes} B)")
    sha = hashlib.sha256(raw).hexdigest()
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise ValueError(f"invalid UTF-8 JSON: {e}")
    if len(_FILE_CACHE) >= _FILE_CACHE_MAX:
        _FILE_CACHE.clear()
    _FILE_CACHE[key] = (sig, sha, obj)
    return sha, obj


# ---------- Strict Typed Block & Schema Validation ----------

def _validate_block(raw, path, depth=0):
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: block must be a JSON object")
    btype = str(raw.get("type") or "").strip().lower()
    if btype not in ALLOWED_BLOCK_TYPES:
        raise ValueError(f"{path}.type: unsupported block type {btype!r} (allowed: {sorted(ALLOWED_BLOCK_TYPES)})")
    if depth > 0 and btype == "drilldown_panel":
        raise ValueError(f"{path}: nested drilldown_panel exceeds max depth 1")

    out = {"type": btype}
    if raw.get("id"):
        out["id"] = _safe_id(raw.get("id"), f"{path}.id", required=True)
    if raw.get("title"):
        out["title"] = _safe_str(raw.get("title"), MAX_TITLE_CHARS, f"{path}.title")
    if raw.get("subtitle"):
        out["subtitle"] = _safe_str(raw.get("subtitle"), MAX_TEXT_CHARS, f"{path}.subtitle")

    if btype == "kpi_cards":
        cards = raw.get("cards")
        if not isinstance(cards, list) or not cards or len(cards) > MAX_KPI_CARDS:
            raise ValueError(f"{path}.cards: expected 1..{MAX_KPI_CARDS} cards")
        clean = []
        for i, c in enumerate(cards):
            cp = f"{path}.cards[{i}]"
            if not isinstance(c, dict):
                raise ValueError(f"{cp}: must be object")
            item = {
                "label": _safe_str(c.get("label"), MAX_LABEL_CHARS, f"{cp}.label", required=True),
                "value": _safe_scalar(c.get("value"), f"{cp}.value", MAX_LABEL_CHARS),
            }
            if c.get("unit"):
                item["unit"] = _safe_str(c.get("unit"), 40, f"{cp}.unit")
            if c.get("delta") is not None and c.get("delta") != "":
                item["delta"] = _safe_scalar(c.get("delta"), f"{cp}.delta", 80)
                item["delta_tone"] = _safe_tone(c.get("delta_tone"), f"{cp}.delta_tone", "neutral")
            if c.get("sub"):
                item["sub"] = _safe_str(c.get("sub"), 240, f"{cp}.sub")
            if c.get("tooltip"):
                item["tooltip"] = _safe_str(c.get("tooltip"), 400, f"{cp}.tooltip")
            if c.get("belnap"):
                bn = str(c.get("belnap")).strip().upper()
                if bn not in ALLOWED_BELNAP:
                    raise ValueError(f"{cp}.belnap: invalid Belnap state {bn!r}")
                item["belnap"] = bn
            item.update(_safe_link_fields(c, cp))
            clean.append(item)
        out["cards"] = clean
        return out

    if btype == "section_cards":
        cards = raw.get("cards")
        if not isinstance(cards, list) or not cards or len(cards) > MAX_SECTION_CARDS:
            raise ValueError(f"{path}.cards: expected 1..{MAX_SECTION_CARDS} section cards")
        cols = raw.get("columns")
        if cols is not None:
            if not isinstance(cols, int) or cols not in (1, 2, 3, 4):
                raise ValueError(f"{path}.columns: expected integer 1..4")
            out["columns"] = cols
        clean = []
        for i, c in enumerate(cards):
            cp = f"{path}.cards[{i}]"
            if not isinstance(c, dict):
                raise ValueError(f"{cp}: must be object")
            item = {
                "title": _safe_str(c.get("title"), MAX_TITLE_CHARS, f"{cp}.title", required=True),
                "summary": _safe_str(c.get("summary") or "", MAX_TEXT_CHARS, f"{cp}.summary"),
                "status": _safe_tone(c.get("status"), f"{cp}.status", "neutral"),
            }
            if c.get("section") or c.get("group"):
                item["section"] = _safe_str(c.get("section") or c.get("group"), MAX_LABEL_CHARS, f"{cp}.section")
            if c.get("badge"):
                item["badge"] = _safe_str(c.get("badge"), 64, f"{cp}.badge")
            if c.get("metrics") is not None:
                ms = c.get("metrics")
                if not isinstance(ms, list) or len(ms) > 12:
                    raise ValueError(f"{cp}.metrics: expected list of <=12 {{k,v}} pairs")
                item["metrics"] = [
                    {"k": _safe_str(m.get("k"), 64, f"{cp}.metrics[{j}].k", required=True),
                     "v": _safe_scalar(m.get("v"), f"{cp}.metrics[{j}].v", 120)}
                    for j, m in enumerate(ms) if isinstance(m, dict)
                ]
            item.update(_safe_link_fields(c, cp))
            clean.append(item)
        out["cards"] = clean
        return out

    if btype == "comparison_table":
        cols = raw.get("columns")
        if not isinstance(cols, list) or not cols or len(cols) > MAX_TABLE_COLS:
            raise ValueError(f"{path}.columns: expected 1..{MAX_TABLE_COLS} columns")
        clean_cols = []
        col_keys = set()
        for i, c in enumerate(cols):
            cp = f"{path}.columns[{i}]"
            if not isinstance(c, dict):
                raise ValueError(f"{cp}: must be object")
            k = _safe_str(c.get("key"), 64, f"{cp}.key", required=True)
            col_keys.add(k)
            ctype = str(c.get("type") or "text").strip().lower()
            if ctype not in ALLOWED_COL_TYPES:
                raise ValueError(f"{cp}.type: invalid column type {ctype!r}")
            align = str(c.get("align") or ("right" if ctype in ("num", "delta", "pct") else "left")).strip().lower()
            if align not in ALLOWED_ALIGN:
                raise ValueError(f"{cp}.align: invalid align {align!r}")
            cc = {
                "key": k,
                "label": _safe_str(c.get("label") or k, MAX_LABEL_CHARS, f"{cp}.label", required=True),
                "type": ctype,
                "align": align,
            }
            if c.get("unit"):
                cc["unit"] = _safe_str(c.get("unit"), 32, f"{cp}.unit")
            if isinstance(c.get("lower_better"), bool):
                cc["lower_better"] = c["lower_better"]
            clean_cols.append(cc)

        facets = raw.get("facets") or []
        if not isinstance(facets, list) or len(facets) > MAX_TABLE_FACETS:
            raise ValueError(f"{path}.facets: expected list of <= {MAX_TABLE_FACETS} facets")
        clean_facets = []
        for i, fc in enumerate(facets):
            fp = f"{path}.facets[{i}]"
            if isinstance(fc, str):
                fk = _safe_str(fc, 64, fp, required=True)
                clean_facets.append({"key": fk, "label": fk, "all_label": "All"})
            elif isinstance(fc, dict):
                fk = _safe_str(fc.get("key"), 64, f"{fp}.key", required=True)
                clean_facets.append({
                    "key": fk,
                    "label": _safe_str(fc.get("label") or fk, 64, f"{fp}.label", required=True),
                    "all_label": _safe_str(fc.get("all_label") or "All", 32, f"{fp}.all_label"),
                })
            else:
                raise ValueError(f"{fp}: facet must be string or object")

        rows = raw.get("rows")
        if not isinstance(rows, list) or len(rows) > MAX_TABLE_ROWS:
            raise ValueError(f"{path}.rows: expected list of 0..{MAX_TABLE_ROWS} rows")
        clean_rows = []
        for i, r in enumerate(rows):
            rp = f"{path}.rows[{i}]"
            if not isinstance(r, dict):
                raise ValueError(f"{rp}: row must be object")
            cells = r.get("cells")
            if not isinstance(cells, dict):
                raise ValueError(f"{rp}.cells: must be object")
            clean_cells = {}
            for ck, cv in cells.items():
                cks = _safe_str(ck, 64, f"{rp}.cells key", required=True)
                if isinstance(cv, dict):
                    cobj = {"text": _safe_scalar(cv.get("text"), f"{rp}.cells[{cks}].text", MAX_TEXT_CHARS)}
                    if cv.get("value") is not None:
                        cobj["value"] = _safe_scalar(cv.get("value"), f"{rp}.cells[{cks}].value", MAX_LABEL_CHARS)
                    if cv.get("tone"):
                        cobj["tone"] = _safe_tone(cv.get("tone"), f"{rp}.cells[{cks}].tone")
                    if cv.get("sub"):
                        cobj["sub"] = _safe_str(cv.get("sub"), 200, f"{rp}.cells[{cks}].sub")
                    if cv.get("belnap"):
                        bn = str(cv.get("belnap")).strip().upper()
                        if bn not in ALLOWED_BELNAP:
                            raise ValueError(f"{rp}.cells[{cks}].belnap: invalid {bn!r}")
                        cobj["belnap"] = bn
                    cobj.update(_safe_link_fields(cv, f"{rp}.cells[{cks}]"))
                    clean_cells[cks] = cobj
                else:
                    clean_cells[cks] = _safe_scalar(cv, f"{rp}.cells[{cks}]", MAX_TEXT_CHARS)
            rr = {"cells": clean_cells}
            if r.get("id"):
                rr["id"] = _safe_str(r.get("id"), 80, f"{rp}.id")
            if r.get("tone"):
                rr["tone"] = _safe_tone(r.get("tone"), f"{rp}.tone")
            if isinstance(r.get("facets"), dict):
                rr["facets"] = {
                    _safe_str(k, 64, f"{rp}.facets key", required=True): _safe_scalar(v, f"{rp}.facets[{k}]", 120)
                    for k, v in list(r["facets"].items())[:MAX_TABLE_FACETS * 2]
                }
            rr.update(_safe_link_fields(r, rp))
            clean_rows.append(rr)

        out["sortable"] = bool(raw.get("sortable", True))
        out["filterable"] = bool(raw.get("filterable", True))
        out["columns"] = clean_cols
        out["facets"] = clean_facets
        out["rows"] = clean_rows
        return out

    if btype == "chart":
        ckind = str(raw.get("chart_kind") or "line").strip().lower()
        if ckind not in ALLOWED_CHART_KINDS:
            raise ValueError(f"{path}.chart_kind: must be one of {sorted(ALLOWED_CHART_KINDS)}")
        series = raw.get("series")
        if not isinstance(series, list) or not series or len(series) > MAX_CHART_SERIES:
            raise ValueError(f"{path}.series: expected 1..{MAX_CHART_SERIES} series")
        x_type = str(raw.get("x_type") or ("category" if ckind == "bar" else "num")).strip().lower()
        if x_type not in ("num", "category"):
            raise ValueError(f"{path}.x_type: must be 'num' or 'category'")
        y_scale = str(raw.get("y_scale") or "linear").strip().lower()
        if y_scale not in ("linear", "log"):
            raise ValueError(f"{path}.y_scale: must be 'linear' or 'log'")
        height = int(raw.get("height") or 260)
        height = max(140, min(height, 560))

        clean_series = []
        total_pts = 0
        for i, s in enumerate(series):
            sp = f"{path}.series[{i}]"
            if not isinstance(s, dict):
                raise ValueError(f"{sp}: must be object")
            pts = s.get("points")
            if not isinstance(pts, list) or len(pts) > MAX_CHART_POINTS_PER_SERIES:
                raise ValueError(f"{sp}.points: expected 0..{MAX_CHART_POINTS_PER_SERIES} points")
            total_pts += len(pts)
            if total_pts > MAX_CHART_POINTS_TOTAL:
                raise ValueError(f"{path}: total chart points exceed cap ({MAX_CHART_POINTS_TOTAL})")
            clean_pts = []
            for j, pt in enumerate(pts):
                pp = f"{sp}.points[{j}]"
                if not isinstance(pt, dict):
                    raise ValueError(f"{pp}: point must be object")
                xv = _safe_num(pt.get("x"), f"{pp}.x") if x_type == "num" else _safe_str(pt.get("x"), 80, f"{pp}.x", required=True)
                yv = _safe_num(pt.get("y"), f"{pp}.y")
                if y_scale == "log" and yv <= 0:
                    raise ValueError(f"{pp}.y: log scale requires y > 0")
                pobj = {"x": xv, "y": yv}
                if pt.get("label"):
                    pobj["label"] = _safe_str(pt.get("label"), 160, f"{pp}.label")
                if pt.get("err_lo") is not None:
                    pobj["err_lo"] = _safe_num(pt.get("err_lo"), f"{pp}.err_lo")
                if pt.get("err_hi") is not None:
                    pobj["err_hi"] = _safe_num(pt.get("err_hi"), f"{pp}.err_hi")
                clean_pts.append(pobj)
            sobj = {
                "name": _safe_str(s.get("name"), MAX_LABEL_CHARS, f"{sp}.name", required=True),
                "style": "dashed" if str(s.get("style") or "").lower() == "dashed" else "solid",
                "points": clean_pts,
            }
            if s.get("color"):
                col = str(s.get("color")).strip()
                if not COLOR_RE.fullmatch(col):
                    raise ValueError(f"{sp}.color: invalid color token {col!r}")
                sobj["color"] = col
            clean_series.append(sobj)

        ref_lines = []
        raw_refs = raw.get("ref_lines") or []
        if not isinstance(raw_refs, list) or len(raw_refs) > MAX_CHART_REF_LINES:
            raise ValueError(f"{path}.ref_lines: expected list of <= {MAX_CHART_REF_LINES}")
        for i, rl in enumerate(raw_refs):
            rp = f"{path}.ref_lines[{i}]"
            if not isinstance(rl, dict):
                raise ValueError(f"{rp}: must be object")
            ref_lines.append({
                "y": _safe_num(rl.get("y"), f"{rp}.y"),
                "label": _safe_str(rl.get("label") or "", 80, f"{rp}.label"),
                "tone": _safe_tone(rl.get("tone"), f"{rp}.tone", "neutral"),
            })

        out.update({
            "chart_kind": ckind,
            "height": height,
            "x_type": x_type,
            "y_scale": y_scale,
            "x_label": _safe_str(raw.get("x_label") or "", 80, f"{path}.x_label"),
            "y_label": _safe_str(raw.get("y_label") or "", 80, f"{path}.y_label"),
            "ref_lines": ref_lines,
            "series": clean_series,
        })
        if raw.get("y_domain") is not None:
            yd = raw.get("y_domain")
            if not isinstance(yd, list) or len(yd) != 2:
                raise ValueError(f"{path}.y_domain: expected [min, max]")
            lo, hi = _safe_num(yd[0], f"{path}.y_domain[0]"), _safe_num(yd[1], f"{path}.y_domain[1]")
            if hi <= lo:
                raise ValueError(f"{path}.y_domain: max must exceed min")
            out["y_domain"] = [lo, hi]
        return out

    if btype == "matrix":
        cols = raw.get("columns")
        if not isinstance(cols, list) or not cols or len(cols) > MAX_MATRIX_COLS:
            raise ValueError(f"{path}.columns: expected 1..{MAX_MATRIX_COLS} columns")
        clean_cols = []
        for i, c in enumerate(cols):
            cp = f"{path}.columns[{i}]"
            if not isinstance(c, dict):
                raise ValueError(f"{cp}: must be object")
            k = _safe_str(c.get("key"), 64, f"{cp}.key", required=True)
            clean_cols.append({"key": k, "label": _safe_str(c.get("label") or k, MAX_LABEL_CHARS, f"{cp}.label", required=True)})

        rows = raw.get("rows")
        if not isinstance(rows, list) or len(rows) > MAX_MATRIX_ROWS:
            raise ValueError(f"{path}.rows: expected 0..{MAX_MATRIX_ROWS} rows")
        clean_rows = []
        for i, r in enumerate(rows):
            rp = f"{path}.rows[{i}]"
            if not isinstance(r, dict):
                raise ValueError(f"{rp}: must be object")
            cells = r.get("cells")
            if not isinstance(cells, dict):
                raise ValueError(f"{rp}.cells: must be object")
            clean_cells = {}
            for ck, cv in cells.items():
                cks = _safe_str(ck, 64, f"{rp}.cells key", required=True)
                if isinstance(cv, str):
                    st_v = cv.strip()
                    st_norm = st_v if st_v in ("T", "F", "B", "U") else st_v.lower()
                    if st_norm not in ALLOWED_MATRIX_STATES:
                        raise ValueError(f"{rp}.cells[{cks}]: invalid matrix state {cv!r}")
                    clean_cells[cks] = {"state": st_norm, "text": st_v}
                elif isinstance(cv, dict):
                    st_raw = str(cv.get("state") or "unknown").strip()
                    st_norm = st_raw if st_raw in ("T", "F", "B", "U") else st_raw.lower()
                    if st_norm not in ALLOWED_MATRIX_STATES:
                        raise ValueError(f"{rp}.cells[{cks}].state: invalid matrix state {st_raw!r}")
                    co = {"state": st_norm}
                    if cv.get("text"):
                        co["text"] = _safe_str(cv.get("text"), 80, f"{rp}.cells[{cks}].text")
                    if cv.get("detail"):
                        co["detail"] = _safe_str(cv.get("detail"), 400, f"{rp}.cells[{cks}].detail")
                    co.update(_safe_link_fields(cv, f"{rp}.cells[{cks}]"))
                    clean_cells[cks] = co
                else:
                    raise ValueError(f"{rp}.cells[{cks}]: must be string or object")
            rr = {"label": _safe_str(r.get("label"), MAX_LABEL_CHARS, f"{rp}.label", required=True), "cells": clean_cells}
            if r.get("sub"):
                rr["sub"] = _safe_str(r.get("sub"), 200, f"{rp}.sub")
            clean_rows.append(rr)
        out["columns"] = clean_cols
        out["rows"] = clean_rows
        return out

    if btype == "timeline":
        items = raw.get("items")
        if not isinstance(items, list) or len(items) > MAX_TIMELINE_ITEMS:
            raise ValueError(f"{path}.items: expected 0..{MAX_TIMELINE_ITEMS} timeline items")
        clean_items = []
        for i, it in enumerate(items):
            ip = f"{path}.items[{i}]"
            if not isinstance(it, dict):
                raise ValueError(f"{ip}: must be object")
            st_raw = str(it.get("status") or "neutral").strip()
            st_norm = st_raw.lower() if st_raw.lower() in ALLOWED_TONES else "neutral"
            obj = {
                "ts": _safe_str(it.get("ts") or "", 64, f"{ip}.ts", required=True),
                "title": _safe_str(it.get("title"), MAX_TITLE_CHARS, f"{ip}.title", required=True),
                "status": st_norm,
            }
            if it.get("tag"):
                obj["tag"] = _safe_str(it.get("tag"), 64, f"{ip}.tag")
            if it.get("detail"):
                obj["detail"] = _safe_str(it.get("detail"), MAX_TEXT_CHARS, f"{ip}.detail")
            if isinstance(it.get("metrics"), dict):
                obj["metrics"] = {
                    _safe_str(k, 64, f"{ip}.metrics key", required=True): _safe_scalar(v, f"{ip}.metrics[{k}]", 120)
                    for k, v in list(it["metrics"].items())[:12]
                }
            obj.update(_safe_link_fields(it, ip))
            clean_items.append(obj)
        out["items"] = clean_items
        return out

    if btype == "drilldown_panel":
        items = raw.get("items")
        if not isinstance(items, list) or not items or len(items) > MAX_DRILLDOWN_ITEMS:
            raise ValueError(f"{path}.items: expected 1..{MAX_DRILLDOWN_ITEMS} drilldown items")
        clean_items = []
        for i, it in enumerate(items):
            ip = f"{path}.items[{i}]"
            if not isinstance(it, dict):
                raise ValueError(f"{ip}: must be object")
            obj = {
                "title": _safe_str(it.get("title"), MAX_TITLE_CHARS, f"{ip}.title", required=True),
                "open": bool(it.get("open", False)),
                "tone": _safe_tone(it.get("tone"), f"{ip}.tone", "neutral"),
            }
            if it.get("id"):
                obj["id"] = _safe_id(it.get("id"), f"{ip}.id")
            if it.get("badge"):
                obj["badge"] = _safe_str(it.get("badge"), 64, f"{ip}.badge")
            if it.get("summary"):
                obj["summary"] = _safe_str(it.get("summary"), MAX_TEXT_CHARS, f"{ip}.summary")
            if it.get("kv") is not None:
                kvs = it.get("kv")
                if not isinstance(kvs, list) or len(kvs) > MAX_DRILLDOWN_KV:
                    raise ValueError(f"{ip}.kv: expected list of <= {MAX_DRILLDOWN_KV} pairs")
                obj["kv"] = [
                    {"k": _safe_str(p.get("k"), 80, f"{ip}.kv[{j}].k", required=True),
                     "v": _safe_scalar(p.get("v"), f"{ip}.kv[{j}].v", MAX_TEXT_CHARS)}
                    for j, p in enumerate(kvs) if isinstance(p, dict)
                ]
            if it.get("blocks") is not None:
                nblks = it.get("blocks")
                if not isinstance(nblks, list) or len(nblks) > MAX_DRILLDOWN_NESTED_BLOCKS:
                    raise ValueError(f"{ip}.blocks: expected list of <= {MAX_DRILLDOWN_NESTED_BLOCKS} blocks")
                obj["blocks"] = [_validate_block(nb, f"{ip}.blocks[{j}]", depth=depth + 1) for j, nb in enumerate(nblks)]
            obj.update(_safe_link_fields(it, ip))
            clean_items.append(obj)
        out["items"] = clean_items
        return out

    if btype == "callout":
        out["tone"] = _safe_tone(raw.get("tone"), f"{path}.tone", "info")
        out["body"] = _safe_str(raw.get("body") or "", MAX_TEXT_CHARS, f"{path}.body")
        raw_items = raw.get("items") or []
        if not isinstance(raw_items, list) or len(raw_items) > MAX_CALLOUT_ITEMS:
            raise ValueError(f"{path}.items: expected list of <= {MAX_CALLOUT_ITEMS} strings")
        out["items"] = [_safe_str(x, MAX_TEXT_CHARS, f"{path}.items[{i}]", required=True) for i, x in enumerate(raw_items)]
        return out

    if btype == "local_checks_binding":
        raw_checks = raw.get("checks") or []
        if not isinstance(raw_checks, list) or len(raw_checks) > 32:
            raise ValueError(f"{path}.checks: expected list of <= 32 check names")
        out["checks"] = [_safe_id(c, f"{path}.checks[{i}]") for i, c in enumerate(raw_checks)]
        out["show_metrics"] = bool(raw.get("show_metrics", True))
        out["show_findings"] = bool(raw.get("show_findings", True))
        out["show_history_count"] = max(0, min(int(raw.get("show_history_count") if raw.get("show_history_count") is not None else 5), 20))
        return out

    raise ValueError(f"{path}: unhandled block type {btype!r}")


def validate_view_object(raw):
    """Strictly validate one declarative `sb_league_view_v1` JSON object (pure typed data, zero HTML)."""
    if not isinstance(raw, dict):
        raise ValueError("view must be a JSON object")
    if raw.get("schema") != VIEW_SCHEMA:
        raise ValueError(f"schema must be {VIEW_SCHEMA!r}, got {raw.get('schema')!r}")
    vid = _safe_id(raw.get("id"), "view.id", required=True)
    title = _safe_str(raw.get("title"), MAX_TITLE_CHARS, "view.title", required=True)
    subtitle = _safe_str(raw.get("subtitle") or "", MAX_TEXT_CHARS, "view.subtitle")
    section = _safe_str(raw.get("section") or raw.get("group") or "", MAX_LABEL_CHARS, "view.section")
    order = int(raw.get("order") if raw.get("order") is not None else 100)
    division = _safe_id(raw.get("division"), "view.division", required=False)
    as_of = _safe_str(raw.get("as_of") or "", 64, "view.as_of")
    status = str(raw.get("status") or "ok").strip().lower()
    if status not in ALLOWED_VIEW_STATUSES:
        raise ValueError(f"view.status: invalid status {status!r}")
    pinned = bool(raw.get("pinned", False) or raw.get("home", False))
    home = bool(raw.get("home", False))

    raw_badges = raw.get("badges") or []
    if not isinstance(raw_badges, list) or len(raw_badges) > MAX_BADGES:
        raise ValueError(f"view.badges: expected list of <= {MAX_BADGES}")
    badges = []
    for i, b in enumerate(raw_badges):
        if isinstance(b, str):
            badges.append({"label": _safe_str(b, 64, f"view.badges[{i}]", required=True), "tone": "neutral"})
        elif isinstance(b, dict):
            badges.append({
                "label": _safe_str(b.get("label"), 64, f"view.badges[{i}].label", required=True),
                "tone": _safe_tone(b.get("tone"), f"view.badges[{i}].tone", "neutral"),
            })
        else:
            raise ValueError(f"view.badges[{i}]: must be string or object")

    raw_blocks = raw.get("blocks") or []
    raw_tabs = raw.get("tabs") or []
    if not isinstance(raw_blocks, list):
        raise ValueError("view.blocks must be a list")
    if not isinstance(raw_tabs, list) or len(raw_tabs) > MAX_TABS_PER_VIEW:
        raise ValueError(f"view.tabs must be a list of <= {MAX_TABS_PER_VIEW} tabs")

    total_blocks = len(raw_blocks)
    clean_blocks = [_validate_block(b, f"view.blocks[{i}]", depth=0) for i, b in enumerate(raw_blocks)]
    clean_tabs = []
    seen_tab_ids = set()
    for ti, t in enumerate(raw_tabs):
        tp = f"view.tabs[{ti}]"
        if not isinstance(t, dict):
            raise ValueError(f"{tp}: tab must be object")
        tid = _safe_id(t.get("id"), f"{tp}.id", required=True)
        if tid in seen_tab_ids:
            raise ValueError(f"{tp}.id: duplicate tab id {tid!r}")
        seen_tab_ids.add(tid)
        tlabel = _safe_str(t.get("label") or tid, 64, f"{tp}.label", required=True)
        tblks = t.get("blocks") or []
        if not isinstance(tblks, list):
            raise ValueError(f"{tp}.blocks: must be list")
        total_blocks += len(tblks)
        if total_blocks > MAX_BLOCKS_PER_VIEW:
            raise ValueError(f"total blocks across view exceed cap ({MAX_BLOCKS_PER_VIEW})")
        clean_tabs.append({
            "id": tid,
            "label": tlabel,
            "blocks": [_validate_block(nb, f"{tp}.blocks[{j}]", depth=0) for j, nb in enumerate(tblks)],
        })

    if total_blocks > MAX_BLOCKS_PER_VIEW:
        raise ValueError(f"total blocks ({total_blocks}) exceed cap ({MAX_BLOCKS_PER_VIEW})")
    if not clean_blocks and not clean_tabs:
        raise ValueError("view must contain at least one block or tab")

    raw_prov = raw.get("provenance") or {}
    if not isinstance(raw_prov, dict):
        raise ValueError("view.provenance must be an object")
    prov = {
        "generator": _safe_str(raw_prov.get("generator") or "", 120, "view.provenance.generator"),
        "generator_version": _safe_str(raw_prov.get("generator_version") or "", 64, "view.provenance.generator_version"),
        "generated_at": _safe_str(raw_prov.get("generated_at") or "", 64, "view.provenance.generated_at"),
        "notes": _safe_str(raw_prov.get("notes") or "", MAX_TEXT_CHARS, "view.provenance.notes"),
    }
    in_sha = str(raw_prov.get("input_sha256") or "").strip().lower()
    if in_sha:
        if not HEX64_RE.fullmatch(in_sha):
            raise ValueError("view.provenance.input_sha256 must be 64 lowercase hex chars")
        prov["input_sha256"] = in_sha
    for rk in ("receipt_refs", "source_paths"):
        rv = raw_prov.get(rk) or []
        if not isinstance(rv, list) or len(rv) > MAX_PROVENANCE_REFS:
            raise ValueError(f"view.provenance.{rk}: expected list of <= {MAX_PROVENANCE_REFS}")
        prov[rk] = [_safe_str(x, 200, f"view.provenance.{rk}[{i}]", required=True) for i, x in enumerate(rv)]

    return {
        "schema": VIEW_SCHEMA,
        "id": vid,
        "title": title,
        "subtitle": subtitle,
        "section": section,
        "group": section,
        "order": order,
        "division": division,
        "as_of": as_of,
        "status": status,
        "pinned": pinned,
        "home": home,
        "badges": badges,
        "blocks": clean_blocks,
        "tabs": clean_tabs,
        "provenance": prov,
    }


def validate_manifest_object(raw):
    """Strictly validate one `sb_league_views_manifest_v1` JSON object."""
    if not isinstance(raw, dict):
        raise ValueError("manifest must be a JSON object")
    if raw.get("schema") != MANIFEST_SCHEMA:
        raise ValueError(f"manifest.schema must be {MANIFEST_SCHEMA!r}, got {raw.get('schema')!r}")
    title = _safe_str(raw.get("title") or "", MAX_TITLE_CHARS, "manifest.title")
    default_view = _safe_id(raw.get("default_view"), "manifest.default_view", required=False)
    views = raw.get("views")
    if not isinstance(views, list) or len(views) > MAX_VIEWS_PER_PROJECT:
        raise ValueError(f"manifest.views: expected list of 0..{MAX_VIEWS_PER_PROJECT} entries")
    clean = []
    seen = set()
    for i, item in enumerate(views):
        ip = f"manifest.views[{i}]"
        if not isinstance(item, dict):
            raise ValueError(f"{ip}: must be object")
        vid = _safe_id(item.get("id"), f"{ip}.id", required=True)
        if vid in seen:
            raise ValueError(f"{ip}.id: duplicate view id {vid!r}")
        seen.add(vid)
        path = _safe_str(item.get("path"), 240, f"{ip}.path", required=True)
        if path.startswith("/") or "\\" in path or any(s in ("", ".", "..") for s in path.split("/")):
            raise ValueError(f"{ip}.path: must be safe project-relative POSIX path")
        if not path.lower().endswith(".json"):
            raise ValueError(f"{ip}.path: must be a .json file")
        sec = _safe_str(item.get("section") or item.get("group") or "", MAX_LABEL_CHARS, f"{ip}.section")
        clean.append({
            "id": vid,
            "path": path,
            "order": int(item.get("order") if item.get("order") is not None else (i + 1) * 10),
            "section": sec,
            "pinned": bool(item.get("pinned", False) or item.get("home", False)),
            "home": bool(item.get("home", False)),
        })
    return {"schema": MANIFEST_SCHEMA, "title": title, "default_view": default_view, "views": clean}


# ---------- Dynamic Same-Project Local Checks Binding ----------

def _enrich_local_checks_blocks(store, project, blocks):
    """Attach live same-project `sb_local_checks_v1` status/latest/runs to `local_checks_binding` blocks."""
    has_binding = any(
        b.get("type") == "local_checks_binding"
        or (b.get("type") == "drilldown_panel" and any(
            nb.get("type") == "local_checks_binding"
            for it in (b.get("items") or []) for nb in (it.get("blocks") or [])
        ))
        for b in (blocks or [])
    )
    if not has_binding:
        return
    try:
        st_all = local_checks.status_view(store, project)
        all_checks = {c["name"]: c for c in (st_all.get("checks") or [])}
    except Exception:
        all_checks = {}

    def _fill(blk):
        want = blk.get("checks") or []
        names = [n for n in want if n in all_checks] if want else sorted(all_checks.keys())
        missing = [n for n in want if n not in all_checks]
        hist_n = int(blk.get("show_history_count") or 0)
        bound = []
        for nm in names:
            c = all_checks[nm]
            try:
                lv = local_checks.latest_view(store, project, nm)
            except Exception:
                lv = {}
            recent = []
            if hist_n > 0:
                try:
                    rv = local_checks.runs_view(store, project, nm, limit=hist_n)
                    recent = [
                        {
                            "id": r["id"], "status": r["status"], "result_status": r["result_status"],
                            "result_summary": r["result_summary"], "result_hash": r["result_hash"],
                            "prior_result_hash": r["prior_result_hash"], "result_changed": r["result_changed"],
                            "finished_at": r["finished_at"], "created_at": r["created_at"], "error": r["error"],
                        }
                        for r in (rv.get("runs") or [])
                    ]
                except Exception:
                    recent = []
            lc = lv.get("last_completed") or {}
            res = lc.get("result") or {}
            bound.append({
                "name": nm,
                "enabled": c["enabled"],
                "paused": c["paused"],
                "spec": c["spec"],
                "check_version": c["check_version"],
                "entry_sha256": c["entry_sha256"],
                "last_status": c["last_status"],
                "last_run_at": c["last_run_at"],
                "next_run_at": c["next_run_at"],
                "last_completed_run_id": c["last_completed_run_id"],
                "last_completed_result_hash": c["last_completed_result_hash"],
                "prior_result_hash": lv.get("prior_result_hash"),
                "result_changed": bool(lc.get("result_changed")),
                "result_status": lc.get("result_status") or "",
                "result_summary": lc.get("result_summary") or "",
                "metrics": (res.get("metrics") or {}) if blk.get("show_metrics", True) else {},
                "findings": (res.get("findings") or []) if blk.get("show_findings", True) else [],
                "latest_attempt": lv.get("latest_attempt"),
                "recent_runs": recent,
            })
        blk["bound_checks"] = bound
        blk["missing_checks"] = missing
        blk["bound_at"] = now()

    for b in blocks:
        if b.get("type") == "local_checks_binding":
            _fill(b)
        elif b.get("type") == "drilldown_panel":
            for it in (b.get("items") or []):
                for nb in (it.get("blocks") or []):
                    if nb.get("type") == "local_checks_binding":
                        _fill(nb)


# ---------- Project Discovery, Registration, Validation & Read Views ----------

def _collect_project_view_descriptors(store, project):
    """Collect convention manifest + SQLite registered views for `project` (strictly project-local, fail-closed)."""
    ensure_schema(store)
    roots = local_checks.resolve_project_roots(store, project)
    primary_root = roots[0] if roots else None

    entries = {}  # view_id -> descriptor
    errors = []
    default_view = ""

    def _add_manifest(root_dir, relpath, source_tag):
        nonlocal default_view
        try:
            abs_p, st = _verify_json_file(root_dir, relpath, MAX_MANIFEST_BYTES)
            msha, mraw = _load_json_cached(abs_p, st, MAX_MANIFEST_BYTES)
            m = validate_manifest_object(mraw)
            if m["default_view"] and not default_view:
                default_view = m["default_view"]
            for v in m["views"]:
                if len(entries) >= MAX_VIEWS_PER_PROJECT and v["id"] not in entries:
                    errors.append({"source": source_tag, "id": v["id"], "error": f"max views cap ({MAX_VIEWS_PER_PROJECT}) reached"})
                    continue
                entries[v["id"]] = {
                    "id": v["id"],
                    "relpath": v["path"],
                    "project_root": root_dir,
                    "order": v["order"],
                    "section": v["section"],
                    "pinned": v["pinned"],
                    "home": v["home"],
                    "source": source_tag,
                    "manifest_sha256": msha,
                }
        except FileNotFoundError:
            if source_tag != "convention_manifest":
                errors.append({"source": source_tag, "relpath": relpath, "error": "manifest file not found"})
        except Exception as e:
            errors.append({"source": source_tag, "relpath": relpath, "error": str(e)})

    # 1. Convention manifest `.switchboard/league_views.json` (zero-registration default-empty no-op when absent)
    if primary_root:
        _add_manifest(primary_root, CONVENTION_MANIFEST_REL, "convention_manifest")

    # 2. Lead/owner-registered manifests & standalone views
    reg_rows = store.q("SELECT * FROM league_view_sources WHERE project=? ORDER BY mode ASC, source_id ASC", (project,))
    for r in reg_rows:
        if r["mode"] == "manifest":
            _add_manifest(r["project_root"], r["relpath"], f"registered_manifest:{r['source_id']}")
        else:
            if len(entries) >= MAX_VIEWS_PER_PROJECT and r["source_id"] not in entries:
                errors.append({"source": f"registered:{r['source_id']}", "error": f"max views cap ({MAX_VIEWS_PER_PROJECT}) reached"})
                continue
            entries[r["source_id"]] = {
                "id": r["source_id"],
                "relpath": r["relpath"],
                "project_root": r["project_root"],
                "order": 100,
                "section": "",
                "pinned": False,
                "home": False,
                "source": f"registered:{r['source_id']}",
            }

    return entries, default_view, errors


def _load_one_view(store, project, desc, *, enrich=False):
    abs_p, st = _verify_json_file(desc["project_root"], desc["relpath"], MAX_VIEW_BYTES)
    fsha, raw = _load_json_cached(abs_p, st, MAX_VIEW_BYTES)
    view = validate_view_object(raw)
    if desc["id"] and view["id"] != desc["id"]:
        raise ValueError(f"view id mismatch: manifest/registration expects {desc['id']!r}, file declares {view['id']!r}")
    if desc.get("section") and not view["section"]:
        view["section"] = desc["section"]
        view["group"] = desc["section"]
    if desc.get("order") is not None and desc["source"] != f"registered:{desc['id']}":
        view["order"] = int(desc["order"])
    if desc.get("pinned"):
        view["pinned"] = True
    if desc.get("home"):
        view["home"] = True
        view["pinned"] = True

    if enrich:
        _enrich_local_checks_blocks(store, project, view["blocks"])
        for t in view["tabs"]:
            _enrich_local_checks_blocks(store, project, t["blocks"])

    host_prov = {
        "relpath": desc["relpath"],
        "file_sha256": fsha,
        "size_bytes": int(st.st_size),
        "mtime": iso_from_epoch(st.st_mtime),
        "source": desc["source"],
    }
    view["host_provenance"] = host_prov
    return view


def list_views(store, project):
    """Return project-scoped metadata list of all valid & errored Research Views (default empty when none)."""
    entries, default_view, errors = _collect_project_view_descriptors(store, project)
    items = []
    for vid, desc in entries.items():
        try:
            v = _load_one_view(store, project, desc, enrich=False)
            items.append({
                "id": v["id"],
                "title": v["title"],
                "subtitle": v["subtitle"],
                "section": v["section"],
                "group": v["section"],
                "order": v["order"],
                "division": v["division"],
                "as_of": v["as_of"],
                "status": v["status"],
                "pinned": v["pinned"],
                "home": v["home"],
                "badges": v["badges"],
                "tab_count": len(v["tabs"]),
                "block_count": len(v["blocks"]) + sum(len(t["blocks"]) for t in v["tabs"]),
                "relpath": v["host_provenance"]["relpath"],
                "file_sha256": v["host_provenance"]["file_sha256"],
                "mtime": v["host_provenance"]["mtime"],
                "source": v["host_provenance"]["source"],
                "ok": True,
            })
        except Exception as e:
            errors.append({"id": vid, "relpath": desc["relpath"], "source": desc["source"], "error": str(e)})

    items.sort(key=lambda x: (0 if x["home"] else (1 if x["pinned"] else 2), int(x["order"]), x["section"].lower(), x["title"].lower(), x["id"]))
    if not default_view and items:
        home_item = next((x for x in items if x["home"]), None) or next((x for x in items if x["pinned"]), None) or items[0]
        default_view = home_item["id"]

    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "default_view": default_view,
        "count": len(items),
        "views": items,
        "errors": errors,
        "boundaries": dict(BOUNDARIES),
    }


def get_view(store, project, view_id):
    """Return one fully validated, enriched project-local Research View (pure typed JSON + host SHA-256)."""
    vid = _safe_id(view_id, "view_id", required=True)
    entries, _, _ = _collect_project_view_descriptors(store, project)
    desc = entries.get(vid)
    if not desc:
        raise LookupError(f"league view {vid!r} not found in project {project!r}")
    view = _load_one_view(store, project, desc, enrich=True)
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "view": view,
        "boundaries": dict(BOUNDARIES),
    }


def validate_request(store, project, body):
    """Strictly read-only dry-run validator for a project-relative file or inline manifest/view JSON (0 writes)."""
    ensure_schema(store)
    if not isinstance(body, dict):
        raise ValueError("validate body must be a JSON object")
    try:
        if body.get("relpath"):
            root = local_checks._pick_project_root(store, project, body.get("project_root"))
            rel = str(body["relpath"]).strip()
            mode = str(body.get("mode") or "").strip().lower()
            cap = MAX_MANIFEST_BYTES if mode == "manifest" else MAX_VIEW_BYTES
            abs_p, st = _verify_json_file(root, rel, cap)
            sha, obj = _load_json_cached(abs_p, st, cap)
            schema = obj.get("schema") if isinstance(obj, dict) else None
            if mode == "manifest" or schema == MANIFEST_SCHEMA:
                m = validate_manifest_object(obj)
                # Also dry-validate every referenced view file!
                child_errors = []
                child_ok = []
                for entry in m["views"]:
                    try:
                        cabs, cst = _verify_json_file(root, entry["path"], MAX_VIEW_BYTES)
                        csha, cobj = _load_json_cached(cabs, cst, MAX_VIEW_BYTES)
                        cv = validate_view_object(cobj)
                        if cv["id"] != entry["id"]:
                            raise ValueError(f"id mismatch: manifest={entry['id']!r} file={cv['id']!r}")
                        child_ok.append({"id": cv["id"], "relpath": entry["path"], "file_sha256": csha})
                    except Exception as ce:
                        child_errors.append({"id": entry["id"], "relpath": entry["path"], "error": str(ce)})
                return {
                    "schema": SCHEMA_VERSION,
                    "ok": len(child_errors) == 0,
                    "kind": "manifest",
                    "relpath": rel,
                    "file_sha256": sha,
                    "view_count": len(m["views"]),
                    "valid_views": child_ok,
                    "errors": child_errors,
                }
            v = validate_view_object(obj)
            return {
                "schema": SCHEMA_VERSION,
                "ok": True,
                "kind": "view",
                "id": v["id"],
                "relpath": rel,
                "file_sha256": sha,
                "block_count": len(v["blocks"]) + sum(len(t["blocks"]) for t in v["tabs"]),
                "tab_count": len(v["tabs"]),
                "errors": [],
            }
        if isinstance(body.get("manifest"), dict):
            m = validate_manifest_object(body["manifest"])
            return {"schema": SCHEMA_VERSION, "ok": True, "kind": "manifest", "view_count": len(m["views"]), "errors": []}
        if isinstance(body.get("view"), dict):
            v = validate_view_object(body["view"])
            return {
                "schema": SCHEMA_VERSION, "ok": True, "kind": "view", "id": v["id"],
                "block_count": len(v["blocks"]) + sum(len(t["blocks"]) for t in v["tabs"]),
                "tab_count": len(v["tabs"]), "errors": [],
            }
        raise ValueError("validate requires relpath, view, or manifest")
    except Exception as e:
        return {"schema": SCHEMA_VERSION, "ok": False, "errors": [{"error": str(e)}]}


def register_source(hub, project, body, *, actor="owner"):
    """Lead/owner-only registration of a project-relative manifest or view JSON path."""
    ensure_schema(hub.s)
    _require_lead_or_owner(hub, project, actor)
    if not isinstance(body, dict):
        raise ValueError("register body must be a JSON object")
    mode = str(body.get("mode") or "view").strip().lower()
    if mode not in ("view", "manifest"):
        raise ValueError("mode must be 'view' or 'manifest'")
    relpath = str(body.get("relpath") or "").strip()
    root = local_checks._pick_project_root(hub.s, project, body.get("project_root"))
    cap = MAX_MANIFEST_BYTES if mode == "manifest" else MAX_VIEW_BYTES
    abs_p, st = _verify_json_file(root, relpath, cap)
    sha, obj = _load_json_cached(abs_p, st, cap)
    if mode == "manifest":
        validate_manifest_object(obj)
        sid = _safe_id(body.get("id") or "manifest", "id", required=True)
    else:
        v = validate_view_object(obj)
        sid = _safe_id(body.get("id") or v["id"], "id", required=True)
        if sid != v["id"]:
            raise ValueError(f"registered id {sid!r} must match view.id {v['id']!r}")

    existing_cnt = int((hub.s.one("SELECT COUNT(*) n FROM league_view_sources WHERE project=?", (project,)) or {}).get("n") or 0)
    already = hub.s.one("SELECT 1 n FROM league_view_sources WHERE project=? AND source_id=?", (project, sid))
    if not already and existing_cnt >= MAX_VIEWS_PER_PROJECT:
        raise ValueError(f"project {project!r} reached max registered sources ({MAX_VIEWS_PER_PROJECT})")

    ts = now()
    with hub.s.tx():
        hub.s.x(
            """INSERT INTO league_view_sources(project, source_id, mode, relpath, project_root, registered_by, created_at, updated_at)
               VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(project, source_id) DO UPDATE SET
                 mode=excluded.mode, relpath=excluded.relpath, project_root=excluded.project_root,
                 registered_by=excluded.registered_by, updated_at=excluded.updated_at""",
            (project, sid, mode, relpath, root, actor, ts, ts),
        )
    return {
        "schema": SCHEMA_VERSION,
        "project": project,
        "registered": {"id": sid, "mode": mode, "relpath": relpath, "file_sha256": sha, "registered_by": actor},
    }


def remove_source(hub, project, source_id, *, actor="owner"):
    """Lead/owner-only unregister of a registered league view source (never deletes files on disk)."""
    ensure_schema(hub.s)
    _require_lead_or_owner(hub, project, actor)
    sid = _safe_id(source_id, "source_id", required=True)
    row = hub.s.one("SELECT * FROM league_view_sources WHERE project=? AND source_id=?", (project, sid))
    if not row:
        raise LookupError(f"registered league view source {sid!r} not found in project {project!r}")
    with hub.s.tx():
        hub.s.x("DELETE FROM league_view_sources WHERE project=? AND source_id=?", (project, sid))
    return {"schema": SCHEMA_VERSION, "project": project, "removed": sid, "disk_files_deleted": False}
