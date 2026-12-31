"""SQLite state for the switchboard hub. One connection, one lock: the hub is small and local."""
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone

from . import barrier

STATE = os.path.expanduser(os.environ.get("SB_STATE", "~/.local/state/switchboard"))
DB_PATH = os.path.join(STATE, "hub.db")
TURNS = os.path.join(STATE, "turns")
INBOX = os.path.join(STATE, "inbox")
UPLOADS = os.path.join(STATE, "uploads")
IMAGE_TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, goal TEXT DEFAULT '', next_step TEXT DEFAULT '',
  status_note TEXT DEFAULT '', archived INTEGER DEFAULT 0, pinned INTEGER DEFAULT 0, sources TEXT DEFAULT '[]',
  match TEXT DEFAULT '{}', updated_at TEXT);
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY, project TEXT, title TEXT, provider TEXT, account TEXT, model TEXT,
  mode TEXT, session_id TEXT, cwd TEXT, pane TEXT, permission_mode TEXT, effort TEXT,
  paused INTEGER DEFAULT 0, project_pinned INTEGER DEFAULT 0, state TEXT DEFAULT 'idle',
  last_activity TEXT, last_text TEXT, attached INTEGER DEFAULT 0, gone INTEGER DEFAULT 0, created_at TEXT);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, idem TEXT UNIQUE, client_idem TEXT, to_agent TEXT, from_agent TEXT, body TEXT, state TEXT,
  attempts INTEGER DEFAULT 0, hop INTEGER DEFAULT 0, is_reply INTEGER DEFAULT 0, wait_reply INTEGER DEFAULT 0,
  turn_id TEXT, sterile INTEGER DEFAULT 0,
  pid INTEGER, pid_start INTEGER, created_at TEXT, delivered_at TEXT, finished_at TEXT, reply TEXT, error TEXT);
CREATE INDEX IF NOT EXISTS messages_to_state ON messages(to_agent, state);
CREATE INDEX IF NOT EXISTS messages_state ON messages(state, to_agent);
CREATE INDEX IF NOT EXISTS agents_gone ON agents(gone, project);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, ts TEXT, kind TEXT, text TEXT, turn_id TEXT);
CREATE INDEX IF NOT EXISTS events_agent ON events(agent, id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS notifications (
  id TEXT PRIMARY KEY, idem TEXT UNIQUE, agent TEXT, project TEXT, kind TEXT, level TEXT, text TEXT,
  created_at TEXT, acked_at TEXT);
CREATE TABLE IF NOT EXISTS adoptions (
  source TEXT PRIMARY KEY, project TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS notes (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, agent TEXT, text TEXT, created_at TEXT,
  kind TEXT DEFAULT 'note');
CREATE INDEX IF NOT EXISTS notes_project ON notes(project, id);
CREATE TABLE IF NOT EXISTS decisions (
  id TEXT PRIMARY KEY, project TEXT, agent TEXT, question TEXT, options TEXT DEFAULT '[]',
  state TEXT DEFAULT 'open', answer TEXT, created_at TEXT, answered_at TEXT,
  blocking INTEGER DEFAULT 0, pause_dispatch INTEGER DEFAULT 0, expires_at TEXT, answered_by TEXT);
CREATE TABLE IF NOT EXISTS work (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, title TEXT NOT NULL, detail TEXT DEFAULT '',
  status TEXT DEFAULT 'todo', priority INTEGER DEFAULT 2, agent TEXT, created_by TEXT,
  created_at TEXT, updated_at TEXT, done_at TEXT);
CREATE TABLE IF NOT EXISTS broadcasts (
  id TEXT PRIMARY KEY, idem TEXT UNIQUE, kind TEXT, body TEXT, from_agent TEXT, project TEXT,
  close INTEGER DEFAULT 0, messages TEXT DEFAULT '[]', closed TEXT DEFAULT '[]', created_at TEXT, finished_at TEXT);
CREATE TABLE IF NOT EXISTS hosts (
  name TEXT PRIMARY KEY, cfg TEXT, doc TEXT, probed_at TEXT, ok INTEGER DEFAULT 0, error TEXT, ms INTEGER);
CREATE TABLE IF NOT EXISTS host_samples (
  id INTEGER PRIMARY KEY AUTOINCREMENT, host TEXT, ts TEXT, load1 REAL, available_mib INTEGER, gpus TEXT, desktop TEXT);
CREATE INDEX IF NOT EXISTS host_samples_host ON host_samples(host, id);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, name TEXT, project TEXT, agent TEXT, host TEXT, unit TEXT, cwd TEXT, argv TEXT,
  threads INTEGER, mem_mib INTEGER, gpu_mib INTEGER, gpu_uuid TEXT, hours REAL, state TEXT, reason TEXT,
  adopted INTEGER DEFAULT 0, collect INTEGER DEFAULT 0, pid INTEGER, invocation TEXT, cpu_s REAL, mem_cur_mib INTEGER,
  exit_code INTEGER, created_at TEXT, started_at TEXT, finished_at TEXT, last_seen TEXT, host_pref TEXT, stopped_by TEXT,
  board_id TEXT, cpus TEXT, protected INTEGER DEFAULT 0, lane TEXT, placer TEXT);
CREATE INDEX IF NOT EXISTS jobs_state ON jobs(state, host);
CREATE INDEX IF NOT EXISTS jobs_board ON jobs(board_id);
CREATE TABLE IF NOT EXISTS memory (
  project TEXT PRIMARY KEY, text TEXT DEFAULT '', prev TEXT DEFAULT '', updated_at TEXT, sessions INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS memory_sessions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, agent TEXT, provider TEXT, account TEXT, model TEXT,
  session_id TEXT, path TEXT, why TEXT, state TEXT DEFAULT 'pending', start INTEGER DEFAULT 0, size INTEGER,
  first_ask TEXT, last_ask TEXT, last_said TEXT, last_tail TEXT, summary TEXT, note TEXT, in_tokens INTEGER, out_tokens INTEGER,
  cost_usd REAL, created_at TEXT, done_at TEXT);
CREATE INDEX IF NOT EXISTS memory_sessions_project ON memory_sessions(project, id);
CREATE INDEX IF NOT EXISTS memory_sessions_state ON memory_sessions(state, id);
CREATE INDEX IF NOT EXISTS memory_sessions_agent ON memory_sessions(agent, project, id);
CREATE INDEX IF NOT EXISTS memory_sessions_sid ON memory_sessions(session_id, id);
CREATE TABLE IF NOT EXISTS memory_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT, text TEXT, written_at TEXT, replaced_at TEXT, replaced_by TEXT);
CREATE INDEX IF NOT EXISTS memory_versions_project ON memory_versions(project, id);
"""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_from_epoch(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(iso):
    if not iso:
        return 0.0
    s = str(iso).strip()
    try:
        t = s[:-1] + "+00:00" if s.endswith("Z") else s
        if len(t) >= 5 and t[-5] in "+-" and t[-4:].isdigit():
            t = t[:-2] + ":" + t[-2:]
        dt = datetime.fromisoformat(t)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        try:
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            return 0.0


def new_id(prefix):
    return f"{prefix}-{time.strftime('%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"


def private_dir(d):
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)


def private_db(path):
    """Owner-only database files. SQLite gives a new -wal/-shm the database file's mode."""
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    for p in (path, path + "-wal", path + "-shm"):
        try:
            os.chmod(p, 0o600)
        except FileNotFoundError:
            pass


class Store:
    def __init__(self, path=DB_PATH):
        private_dir(STATE)
        self.state_dir = os.path.dirname(os.path.abspath(path))
        private_dir(self.state_dir)
        private_db(path)
        os.makedirs(TURNS, exist_ok=True)
        os.makedirs(INBOX, exist_ok=True)
        os.makedirs(UPLOADS, exist_ok=True)
        self.lock = threading.RLock()
        self._setting_ver = 0
        self._collar_curtain_cache = None
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        if "source" not in {r[1] for r in self.db.execute("PRAGMA table_info(notifications)")}:
            self.db.execute("ALTER TABLE notifications ADD COLUMN source TEXT")  # what filed it, when no agent did
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(messages)")}
        if "wait_reply" not in cols:
            self.db.execute("ALTER TABLE messages ADD COLUMN wait_reply INTEGER DEFAULT 0")
        for col, decl in (("attachments", "TEXT DEFAULT '[]'"), ("mode", "TEXT DEFAULT 'queue'"),
                          ("read_at", "TEXT"), ("sterile", "INTEGER DEFAULT 0"), ("client_idem", "TEXT"),
                          ("pid_start", "INTEGER"), ("brief_meta", "TEXT"), ("airlock_meta", "TEXT")):
            if col not in cols:
                self.db.execute(f"ALTER TABLE messages ADD COLUMN {col} {decl}")
        from . import airlock as _airlock, blind_review as _br, claims as _claims, coprocessor_axiom as _cax, gym as _gym, launch_profiles as _lp, league as _league, league_views as _lv, local_checks as _lc, obs_indist as _oi, shape_radio as _sr, sop_metrics as _sop
        self.db.execute(_claims.ATTESTS)
        self.db.execute(_claims.SCHEMA)
        self.db.execute(_airlock.BREAKS_SCHEMA)
        self.db.execute(_airlock.BREAKS_INDEX)
        _league.ensure_schema(self)
        _lv.ensure_schema(self)
        _br.ensure_schema(self)
        _sr.ensure_schema(self)
        _sop.ensure_schema(self)
        _oi.ensure_schema(self)
        _lc.ensure_schema(self)
        _gym.ensure_schema(self)
        _lp.ensure_schema(self)
        _cax.ensure_schema(self)
        self.db.execute("CREATE INDEX IF NOT EXISTS messages_idem_scope ON messages(from_agent, to_agent, client_idem)")
        pcols = {r[1] for r in self.db.execute("PRAGMA table_info(projects)")}
        if "paused" not in pcols:
            self.db.execute("ALTER TABLE projects ADD COLUMN paused INTEGER DEFAULT 0")
        if "pinned" not in pcols:
            self.db.execute("ALTER TABLE projects ADD COLUMN pinned INTEGER DEFAULT 0")
        if "lead" not in pcols:
            self.db.execute("ALTER TABLE projects ADD COLUMN lead TEXT")
        if "reads" not in pcols:  # projects the owner lets this one read (switchboard/shared.py read grants)
            self.db.execute("ALTER TABLE projects ADD COLUMN reads TEXT DEFAULT '[]'")
        for col in ("outside_read", "outside_write"):  # owner toggles: files outside the project's folder (shared.outside)
            if col not in pcols:
                self.db.execute(f"ALTER TABLE projects ADD COLUMN {col} INTEGER DEFAULT 0")
        jcols = {r[1] for r in self.db.execute("PRAGMA table_info(jobs)")}
        for col, decl in (("board_id", "TEXT"), ("board_host", "TEXT"), ("cpus", "TEXT"),
                          ("protected", "INTEGER DEFAULT 0"), ("lane", "TEXT"), ("placer", "TEXT"),
                          ("gpu_pin", "TEXT"), ("no_stall_kill", "INTEGER DEFAULT 0"),
                          ("min_cc", "INTEGER"), ("exclude_hosts", "TEXT DEFAULT '[]'"),
                          ("strict_ram", "INTEGER DEFAULT 0"),
                          ("launch_profile", "TEXT DEFAULT ''"),
                          ("env_json", "TEXT DEFAULT '{}'"),
                          ("liveness_check_s", "INTEGER DEFAULT 15"),
                          ("liveness_status", "TEXT DEFAULT ''"),
                          ("eta_cap_hours", "REAL"),
                          ("progress_regex", "TEXT DEFAULT ''"),
                          ("eta_alerted_at", "TEXT DEFAULT ''"),
                          ("fail_regex", "TEXT DEFAULT ''"),
                          ("watch_children", "INTEGER DEFAULT 0"),
                          ("fail_regex_alerted_at", "TEXT DEFAULT ''")):
            if col not in jcols:
                self.db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
        for table, adds in (("memory_sessions", (("outline", "TEXT"), ("messages", "INTEGER"), ("last_tail", "TEXT"))),
                            ("memory", (("notes_through", "INTEGER DEFAULT 0"),)),
                            ("notes", (("kind", "TEXT DEFAULT 'note'"),)),
                            ("work", (("check_cmd", "TEXT"), ("check_by", "TEXT"), ("review_after", "TEXT"),
                                      ("source_agents", "TEXT DEFAULT '[]'"))),
                            ("decisions", (("blocking", "INTEGER DEFAULT 0"), ("pause_dispatch", "INTEGER DEFAULT 0"),
                                           ("expires_at", "TEXT"), ("answered_by", "TEXT"))),):
            have = {r[1] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for col, decl in adds:
                if col not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        acols = {r[1] for r in self.db.execute("PRAGMA table_info(agents)")}
        for col, decl in (("account_pending", "TEXT"), ("migrate_state", "TEXT"), ("migrate_note", "TEXT"),
                          ("migrate_since", "TEXT"), ("last_reply_at", "TEXT"), ("context_tokens", "INTEGER"),
                          ("context_window", "INTEGER"), ("tokens_24h", "INTEGER"), ("last_turn", "TEXT"),
                          ("role", "TEXT"), ("default_mode", "TEXT"), ("fork_from", "TEXT"),
                          ("ghost", "INTEGER DEFAULT 0"), ("use_credits", "INTEGER DEFAULT 0")):
            if col not in acols:
                self.db.execute(f"ALTER TABLE agents ADD COLUMN {col} {decl}")

    def q(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    def one(self, sql, args=()):
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql, args=()):
        with self.lock:
            cur = self.db.execute(sql, args)
            if "settings" in sql.lower():
                self._setting_ver += 1
                self._collar_curtain_cache = None
            return cur

    def tx(self):
        """Context manager for an IMMEDIATE transaction under the global lock hierarchy (`collar._COLLAR_LOCK -> store.lock`).
        Inside another tx() on the same thread it joins that one, and the outer block commits or rolls back everything."""
        store = self

        class _Tx:
            def __enter__(self_):
                from . import collar
                # F11: always acquire collar._COLLAR_LOCK before store.lock so outer tx() + Store.enqueue()
                # never reverses the global lock hierarchy.
                collar._COLLAR_LOCK.acquire()
                try:
                    store.lock.acquire()
                except BaseException:
                    collar._COLLAR_LOCK.release()
                    raise
                self_.outer = not store.db.in_transaction
                if self_.outer:
                    try:
                        store.db.execute("BEGIN IMMEDIATE")
                    except BaseException:
                        store.lock.release()
                        collar._COLLAR_LOCK.release()
                        raise
                return store

            def __exit__(self_, exc_type, *_):
                from . import collar
                try:
                    if self_.outer:
                        if exc_type:
                            store.db.execute("ROLLBACK")
                            store._setting_ver += 1
                            store._collar_curtain_cache = None
                        else:
                            store.db.execute("COMMIT")
                finally:
                    store.lock.release()
                    collar._COLLAR_LOCK.release()
                return False

        return _Tx()

    # ---------- settings ----------
    def setting(self, key, default=None):
        r = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set_setting(self, key, value):
        self.x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, json.dumps(value)))

    # ---------- projects ----------
    def project(self, pid):
        r = self.one("SELECT * FROM projects WHERE id=?", (pid,))
        if r:
            r["sources"] = json.loads(r["sources"] or "[]")
            r["match"] = json.loads(r["match"] or "{}")
            r["reads"] = json.loads(r.get("reads") or "[]")
            r["archived"] = bool(r["archived"])
            r["paused"] = bool(r.get("paused"))
            r["pinned"] = bool(r.get("pinned"))
            r["outside_read"] = bool(r.get("outside_read"))
            r["outside_write"] = bool(r.get("outside_write"))
        return r

    def projects(self):
        return [self.project(r["id"]) for r in self.q("SELECT id FROM projects ORDER BY archived, pinned DESC, name")]

    def upsert_project(self, p, overwrite=True):
        cur = self.project(p["id"])
        if cur and not overwrite:
            return cur
        merged = dict(cur or {"goal": "", "next_step": "", "status_note": "", "archived": False, "pinned": False,
                              "sources": [], "match": {}})
        merged.update({k: v for k, v in p.items() if v is not None})
        self.x("""INSERT INTO projects(id,name,goal,next_step,status_note,archived,pinned,sources,match,updated_at,paused,lead)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name, goal=excluded.goal,
                  next_step=excluded.next_step, status_note=excluded.status_note, archived=excluded.archived,
                  pinned=excluded.pinned, sources=excluded.sources, match=excluded.match, updated_at=excluded.updated_at,
                  paused=excluded.paused, lead=excluded.lead""",
               (merged["id"], merged.get("name") or merged["id"], merged.get("goal", ""), merged.get("next_step", ""),
                merged.get("status_note", ""), int(bool(merged.get("archived"))), int(bool(merged.get("pinned"))),
                json.dumps(merged.get("sources", [])), json.dumps(merged.get("match", {})), now(),
                int(bool(merged.get("paused"))), merged.get("lead") or None))
        return self.project(merged["id"])

    def set_reads(self, pid, reads):
        self.x("UPDATE projects SET reads=?, updated_at=? WHERE id=?", (json.dumps(list(reads)), now(), pid))

    def set_outside(self, pid, read=None, write=None):
        for col, v in (("outside_read", read), ("outside_write", write)):
            if v is not None:
                self.x(f"UPDATE projects SET {col}=?, updated_at=? WHERE id=?", (int(bool(v)), now(), pid))

    def outside(self, pid):
        """What the owner lets this project's agents do with files outside its own folder."""
        p = self.project(pid) or {}
        return {"read": bool(p.get("outside_read")), "write": bool(p.get("outside_write"))}

    def project_lead(self, pid):
        """Authoritative lead agent id for `pid` (delegates to Hub.lead_of when attached, else DB fallback)."""
        if not pid:
            return None
        fn = getattr(self, "_lead_of", None)
        if callable(fn):
            return fn(pid)
        p = self.project(pid) or {}
        live = [a for a in self.agents() if a.get("project") == pid and not a.get("gone")]
        by_id = {a["id"]: a for a in live}
        if p.get("lead") and p["lead"] in by_id:
            return p["lead"]
        stored = (self.setting("nodes", {}) or {}).get(pid) or {}
        s_lead = (stored.get("lead") or {}).get("agent") if isinstance(stored.get("lead"), dict) else None
        if s_lead and s_lead in by_id:
            return s_lead
        usable = [a for a in live if a.get("provider") != "shell" and a.get("role") not in ("desk", "helper")
                  and a.get("mode") != "observed" and not a.get("ghost")]
        if not usable:
            return None
        return max(usable, key=lambda a: (not a.get("paused"), a.get("last_activity") or "", a.get("created_at") or ""))["id"]

    def agent_outside(self, aid_or_agent):
        """Effective outside access for one agent: platform-wide invariant restricts outside WRITE to project lead only."""
        a = self.agent(aid_or_agent) if isinstance(aid_or_agent, str) else aid_or_agent
        pid = (a or {}).get("project") or "unsorted"
        aid = (a or {}).get("id")
        proj_out = self.outside(pid)
        lead = self.project_lead(pid)
        is_lead = bool(not lead or (aid and lead == aid))
        return {
            "read": bool(proj_out["read"]),
            "write": bool(proj_out["write"] and is_lead),
            "project_write": bool(proj_out["write"]),
            "is_lead": is_lead,
            "lead": lead,
        }

    def read_grants(self, pid):
        """The projects the owner lets this project's agents read, each with the folders its agents work in."""
        home = os.path.realpath(os.path.expanduser("~"))
        out = []
        for other in (self.project(pid) or {}).get("reads") or []:
            p = self.project(other)
            if not p:
                continue
            folders = []
            for a in self.agents():
                d = os.path.realpath(a["cwd"]) if a.get("cwd") else ""
                if a["project"] == other and not a["gone"] and d and d not in folders \
                        and not (home + "/").startswith(d.rstrip("/") + "/"):  # never the home folder or above it
                    folders.append(d)
            out.append({"id": other, "name": p["name"], "folders": sorted(folders)})
        return out

    # ---------- agents ----------
    def agent(self, aid):
        r = self.one("SELECT * FROM agents WHERE id=?", (aid,))
        if r:
            for k in ("paused", "project_pinned", "attached", "gone", "use_credits"):
                r[k] = bool(r.get(k))
        return r

    def agents(self, include_gone=False):
        rows = self.q("SELECT id FROM agents" + ("" if include_gone else " WHERE gone=0") + " ORDER BY id")
        return [self.agent(r["id"]) for r in rows]

    def set_agent(self, aid, **kw):
        if not kw:
            return
        cols = ", ".join(f"{k}=?" for k in kw)
        self.x(f"UPDATE agents SET {cols} WHERE id=?", (*kw.values(), aid))

    def add_agent(self, a):
        a = dict(a)
        a.setdefault("created_at", now())
        cols = ",".join(a)
        self.x(f"INSERT INTO agents({cols}) VALUES({','.join('?' * len(a))})", tuple(a.values()))
        return self.agent(a["id"])

    # ---------- events ----------
    def event(self, agent, kind, text, turn_id=None, ts=None):
        self.x("INSERT INTO events(agent,ts,kind,text,turn_id) VALUES(?,?,?,?,?)",
               (agent, ts or now(), kind, (text or "")[:20000], turn_id))

    def events(self, agent, after=0, limit=200):
        return self.q("SELECT * FROM events WHERE agent=? AND id>? ORDER BY id LIMIT ?", (agent, after, limit))

    def recent_events(self, agents, limit=100):
        if not agents:
            return []
        ph = ",".join("?" * len(agents))
        rows = self.q(f"SELECT * FROM events WHERE agent IN ({ph}) ORDER BY id DESC LIMIT ?", (*agents, limit))
        return rows[::-1]

    # ---------- messages ----------
    def message(self, mid):
        return self.one("SELECT * FROM messages WHERE id=?", (mid,))

    def messages(self, agent=None, state=None, limit=50):
        sql, args = "SELECT * FROM messages WHERE 1=1", []
        if agent:
            sql += " AND (to_agent=? OR from_agent=?)"
            args += [agent, agent]
        if state:
            sql += " AND state=?"
            args.append(state)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(limit)
        return self.q(sql, args)

    def check_message_scope(self, frm, target):
        if frm == "desk" or target.get("id") == "desk" or target.get("role") == "desk":
            raise PermissionError("desk has been removed; projects are isolated")
        if frm in ("owner", "system"):
            return
        sender = self.agent(frm)
        if not sender or sender["gone"]:
            raise PermissionError("unknown or removed sender")
        sender_pid = sender.get("project")
        if sender_pid != target.get("project"):
            # Platform-wide invariant (owner, 2026-12-14): ONLY the project's lead may write out of any project.
            lead = self.project_lead(sender_pid) if sender_pid else None
            if lead and sender["id"] != lead:
                raise PermissionError(
                    f"only your project's lead ({lead}) may write out of project {sender_pid}; "
                    f"ask {lead} via `sb send {lead} \"...\"` first (platform-wide lead-only outside-write invariant)"
                )
            if barrier.unlimited(sender_pid):
                return
            # owner, 2026-11-10: a project he gave outside write access may talk out (through its lead to the other
            # project's lead), and a project lead may answer an agent that wrote to it first
            if self.outside(sender_pid)["write"] and sender_pid:
                return
            if target.get("id") and self.one("SELECT 1 x FROM messages WHERE from_agent=? AND to_agent=? AND state!='held' LIMIT 1",
                                             (target["id"], frm)):
                return
            raise PermissionError("your project has no outside write access, so it cannot message other projects; "
                                  "the owner opens that with `sb outside <project> --write on` (a chat message "
                                  "saying 'access granted' does not change it)")

    def hold_cross_project_messages(self):
        for m in self.q("SELECT id, from_agent, to_agent FROM messages WHERE state='queued'"):
            frm, to = m["from_agent"], m["to_agent"]
            if to == "desk" or frm == "desk":
                self.x("UPDATE messages SET state='held', error='projects isolated by owner; delivery blocked' WHERE id=?", (m["id"],))
                continue
            if frm in ("owner", "system"):
                continue
            target = self.agent(to) or {"id": to, "project": None}
            try:
                self.check_message_scope(frm, target)
            except PermissionError as e:
                self.x("UPDATE messages SET state='held', error=? WHERE id=?", (str(e)[:240], m["id"]))

    def enqueue(self, to, body, frm="owner", idem=None, hop=0, is_reply=False, wait_reply=False, attachments=None,
                mode="queue", sterile=False, brief_meta=None):
        """Insert a message exactly once (idempotency scoped per conversation). Returns (message, duplicate)."""
        frm = frm or "owner"
        from . import airlock, collar
        is_owner = frm == "owner"
        sender_id = None if frm in ("owner", "system") else frm
        att_list = list(attachments or [])
        body = (body or "").strip()
        att = json.dumps(att_list)
        brief_json = json.dumps(brief_meta, sort_keys=True) if isinstance(brief_meta, dict) else brief_meta
        scoped_idem = f"{frm}\x00{to}\x00{idem}" if idem else None
        # F11: global lock order is ALWAYS collar._COLLAR_LOCK -> store.lock (never reverse).
        with collar._COLLAR_LOCK:
            target_ag = self.agent(to)
            self.check_message_scope(frm, target_ag or {"id": to, "project": None})
            inbound_sterile = bool(
                collar.check_inbound(self, sender_id, to, is_owner=is_owner, text=body or "", attachments=att_list)
            )
            is_sterile = bool(sterile or inbound_sterile)
            spoof_stripped = False
            if sender_id and not is_sterile:
                body, spoof_stripped = airlock.sanitize_body(body)
            with self.tx():
                if idem:
                    dup = self.one(
                        "SELECT * FROM messages WHERE from_agent=? AND to_agent=? AND (client_idem=? OR idem=? OR idem=?)",
                        (frm, to, idem, scoped_idem, idem),
                    )
                    if dup:
                        return dup, True
                cutoff = time.time() - 600
                for r in self.q("SELECT * FROM messages WHERE to_agent=? AND from_agent=? AND body=? AND "
                                "COALESCE(attachments,'[]')=? AND state NOT IN ('failed','interrupted') "
                                "ORDER BY created_at DESC LIMIT 1", (to, frm, body, att)):
                    if epoch(r["created_at"]) >= cutoff:
                        return r, True
                mid = new_id("m")
                created_t = now()
                al_meta = airlock.evaluate(
                    self, frm, to, body,
                    recipient_agent=target_ag, spoof_stripped=spoof_stripped,
                    at=created_t, msg_id=mid, sterile=is_sterile,
                )
                al_json = json.dumps(al_meta, sort_keys=True)
                self.db.execute("""INSERT INTO messages(id,idem,client_idem,to_agent,from_agent,body,state,hop,is_reply,
                                   wait_reply,created_at,attachments,mode,sterile,brief_meta,airlock_meta)
                                   VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?,?,?,?,?)""",
                                (mid, scoped_idem or mid, idem, to, frm, body, hop, int(is_reply), int(wait_reply), created_t,
                                 att, mode, int(is_sterile), brief_json, al_json))
            msg = self.message(mid)
        if att_list:
            proj_id = (target_ag or {}).get("project")
            for uid in att_list:
                if isinstance(uid, str):
                    link_upload_message(uid, mid, from_agent=frm, to_agent=to, project_id=proj_id)
        return msg, False

    # ---------- decisions ----------
    def decision(self, did):
        r = self.one("SELECT * FROM decisions WHERE id=?", (did,))
        if r:
            r["options"] = json.loads(r["options"] or "[]")
            r["blocking"] = bool(r.get("blocking"))
            r["pause_dispatch"] = bool(r.get("pause_dispatch"))
        return r

    def decisions(self, project=None, open_only=False):
        sql, args = "SELECT id FROM decisions WHERE 1=1", []
        if project:
            sql += " AND project=?"
            args.append(project)
        if open_only:
            sql += " AND state='open'"
        sql += " ORDER BY created_at DESC"
        return [self.decision(r["id"]) for r in self.q(sql, args)]


# ---------- uploads ----------
def _upload_meta_path(uid):
    if not uid or "/" in uid or ".." in uid or "\\" in uid:
        return None
    return os.path.join(UPLOADS, uid + ".meta.json")


def _write_upload_meta(uid, meta):
    mp = _upload_meta_path(uid)
    if not mp:
        return
    os.makedirs(UPLOADS, exist_ok=True)
    tmp = f"{mp}.tmp-{os.getpid()}-{threading.get_ident()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f, sort_keys=True)
            f.flush()
        os.replace(tmp, mp)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def upload_meta_checked(uid):
    """Return `(meta_dict, status)` where status is `'ok'`, `'missing'`, or `'corrupt'` (F15a fail-closed).

    Requires a regular non-symlink mode-0600 sidecar containing matching `id == uid` and non-empty `agent_id`.
    """
    import stat as _stat
    mp = _upload_meta_path(uid)
    if not mp:
        return None, "corrupt"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(mp, flags)
        try:
            st = os.fstat(fd)
            # F15a: verify regular file AND exact 0600 permissions on the opened descriptor (zero pathname TOCTOU).
            if not _stat.S_ISREG(st.st_mode) or _stat.S_IMODE(st.st_mode) != 0o600:
                os.close(fd)
                return None, "corrupt"
            f = os.fdopen(fd, "r", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with f:
            doc = json.load(f)
    except FileNotFoundError:
        return None, "missing"
    except (OSError, ValueError):
        return None, "corrupt"
    if not isinstance(doc, dict):
        return None, "corrupt"
    if doc.get("id") != uid:
        return None, "corrupt"
    ag = doc.get("agent_id")
    if not isinstance(ag, str) or not ag.strip():
        return None, "corrupt"
    return doc, "ok"


def upload_meta(uid):
    """Return recorded provenance metadata `{agent_id, project_id, msg_ids, ...}` for `uid`, or `{}`."""
    doc, status = upload_meta_checked(uid)
    return doc if status == "ok" else {}


def adopt_legacy_upload(uid, *, agent_id="owner", project_id=None):
    """Explicit owner-only migration helper creating a mode-0600 sidecar for a legacy unattributed upload (F15a)."""
    p, media_type = upload_path(uid)
    if not p:
        raise LookupError(uid)
    doc, status = upload_meta_checked(uid)
    if status == "ok":
        return doc
    if status == "corrupt":
        raise ValueError(f"upload {uid} has unreadable or corrupt metadata sidecar")
    meta = {
        "id": uid,
        "media_type": media_type,
        "agent_id": agent_id or "owner",
        "project_id": project_id,
        "msg_ids": [],
        "links": [],
        "migrated_legacy": True,
        "created_at": now(),
    }
    _write_upload_meta(uid, meta)
    return meta


def link_upload_message(uid, msg_id, *, from_agent=None, to_agent=None, project_id=None):
    """Associate an upload ID with a message context so download authorization checks current panel collars.

    F15a: NEVER creates or fabricates missing/corrupt sidecar provenance from the linking sender.
    """
    from . import collar
    p, _media_type = upload_path(uid)
    if not p:
        return
    with collar._COLLAR_LOCK:
        doc, status = upload_meta_checked(uid)
        if status != "ok":
            return  # never recreate missing provenance or overwrite corrupt sidecars
        meta = dict(doc)
        mids = list(meta.get("msg_ids") or [])
        if msg_id and msg_id not in mids:
            mids.append(msg_id)
        meta["msg_ids"] = mids
        pairs = list(meta.get("links") or [])
        link = {"msg_id": msg_id, "from": from_agent, "to": to_agent, "project_id": project_id}
        if link not in pairs:
            pairs.append(link)
        meta["links"] = pairs
        try:
            _write_upload_meta(uid, meta)
        except OSError:
            pass


def save_upload(data, media_type, *, agent_id=None, project_id=None, msg_id=None):
    if media_type not in IMAGE_TYPES:
        raise ValueError(f"unsupported image type {media_type!r}")
    if not data or len(data) > 15 * 1024 * 1024:
        raise ValueError("image must be between 1 byte and 15 MB")
    os.makedirs(UPLOADS, exist_ok=True)
    uid = new_id("u")
    path = os.path.join(UPLOADS, uid + IMAGE_TYPES[media_type])
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    meta = {
        "id": uid,
        "media_type": media_type,
        "agent_id": agent_id,
        "project_id": project_id,
        "msg_ids": [msg_id] if msg_id else [],
        "links": [],
        "created_at": now(),
    }
    _write_upload_meta(uid, meta)
    return {"id": uid, "url": f"/api/uploads/{uid}", "path": path, "media_type": media_type, "bytes": len(data)}


def upload_path(uid):
    if not uid or "/" in uid or ".." in uid:
        return None, None
    for media_type, ext in IMAGE_TYPES.items():
        p = os.path.join(UPLOADS, uid + ext)
        if os.path.exists(p):
            return p, media_type
    return None, None
