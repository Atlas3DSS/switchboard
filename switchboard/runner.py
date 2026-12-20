"""Turn delivery.

managed agents: one headless CLI process per turn, detached (survives a hub restart), stdout to
turns/<turn>.jsonl, which the hub tails. observed agents (tmux panes): a one-line pointer is typed into
the pane only while the session is idle, and delivery is confirmed from the session transcript, never
from the screen. Nothing is ever re-typed: a pointer that does not land is marked held.
"""
import base64
import json
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid

from . import airlock, barrier, collar, discovery, provider_ban, shared
from .terminals import file_flags, hub_url, launch_cwd
import base64

from .store import INBOX, TURNS, epoch, new_id, now, upload_path

CODEX_LIMITS = {"astra": 1, "sol": 2}
ACCOUNT_TURN_CAP = 4
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SB_BIN = os.path.join(ROOT, "bin")


def compose_prompt(msgs, store=None, recipient=None):
    def _env(m):
        if m.get("sterile"):
            return ""
        if "_airlock_envelope" in m:
            return m["_airlock_envelope"] or ""
        meta = airlock.parse_meta(m.get("airlock_meta"))
        if meta and meta.get("active"):
            return meta.get("envelope") or ""
        if store is not None:
            ev = airlock.evaluate(
                store, m.get("from_agent"), m.get("to_agent"), m.get("body") or "",
                recipient_agent=recipient, msg_id=m.get("id"), sterile=bool(m.get("sterile")),
            )
            return ev.get("envelope") or "" if ev.get("active") else ""
        return ""

    if len(msgs) == 1 and msgs[0].get("sterile"):
        return msgs[0]["body"]
    if len(msgs) == 1 and msgs[0]["from_agent"] == "owner":
        env = _env(msgs[0])
        return airlock.wrap_text(env, msgs[0]["body"]) if env else msgs[0]["body"]
    parts = []
    for m in msgs:
        who = "the owner" if m["from_agent"] == "owner" else f"agent {m['from_agent']}"
        tag = " (reply to your earlier message; no reply needed)" if m["is_reply"] else ""
        part = f"[switchboard message {m['id']} from {who}{tag}]\n{m['body']}"
        env = _env(m)
        if env:
            part = airlock.wrap_text(env, part)
        parts.append(part)
    footer = ("\n\n(Your final answer to this turn is delivered back to each sender automatically; do not "
              "`sb send` a reply. To start a new conversation with another agent: `sb send <agent> \"text\"`; "
              "to ask the owner a question: `sb ask \"question\" --options a,b`; `sb agents` lists agents.)")
    return "\n\n".join(parts) + (footer if any(m["from_agent"] != "owner" for m in msgs) else "")


def switchboard_note(agent):
    if agent.get("role") == "desk":
        return ROUTER_NOTE + "\n\n" + (agent.get("_summary") or "")
    return (f"You are agent '{agent['id']}' on the owner's Switchboard (http://127.0.0.1:8802), project "
            f"'{agent.get('project') or 'unsorted'}'. The owner reads and answers you there, not in a terminal, so "
            "end every turn with a clear, self-contained reply. Message other agents only with "
            "`sb send <agent> \"text\"` (add --wait to get the reply), list them with `sb agents`, and ask the owner "
            "a decision with `sb ask \"question\" --options a,b`. Never use tmux send-keys to reach an agent. "
            "Background tasks end when your turn ends, so put long-running work in systemd user units and check "
            "on it in later turns. " + shared.OWNER_RELAY_POLICY)


ROUTER_MAX_CONTEXT = 40_000
ROUTER_NOTE = shared.OWNER_RELAY_POLICY + "\n\n" + (
    "You are Switchboard, the owner's only chat window. Your one job: get them to the right project agent fast. "
    "Answer in one to three short sentences, no preamble (a status brief, below, may be longer). The live project list below is current; trust it over "
    "anything you remember. When they want a project or an agent, end your answer with [[open:<project-id>/<agent-id>]] "
    "(or [[open:<project-id>]] for the whole project); the page turns that into a button that opens its terminal panes. "
    "Do not do project work yourself and do not run tools, except the `sb` commands described here, and `sb send "
    "<agent> \"...\"` once when they explicitly ask you to pass a message on (then say so). If nothing fits, "
    "name the closest project or suggest \"+ Agent\" on its card.\n\n"
    "ALL AGENTS AT ONCE: when the owner wants every active agent told something (\"tell everyone...\", \"everybody stop "
    "and...\"), run `sb broadcast \"<their instruction, addressed to the agents>\"` once (--project <id> for one "
    "project). When they want to wrap up, shut down, stop for the night or call it a day, run `sb wrapup` once (their "
    "extra instructions, if any, as its text). Add --close only when they say to close, exit or shut the terminals "
    "too (each closes after it reports); add --now only when they say right now or immediately (it interrupts working "
    "agents). Running terminals only are reached; stopped ones are not woken. Each agent answers when its current "
    "step ends; reply in one line with how many got it, and that their reports will be in the brief.\n\n"
    "STATUS: when the owner asks for an update, status, summary, or what is going on, run `sb brief` (--hours N for "
    "another window; default 24) and answer only from it, as an executive summary: one bottom-line sentence; then "
    "one line per project with real activity (done · in flight · blocked), linked as [[open:<project-id>]]; then "
    "\"Needs you:\" with open decisions, agents waiting on a prompt and undelivered messages, if any; then, if a "
    "wrap-up is in progress, who has reported and who has not. Under 20 lines, plain words. Never invent progress "
    "the brief does not show; say \"no report yet\".\n\n"
    "CROSS-PROJECT RELAY: agents cannot message or pull in agents on other projects; they ask you instead (\"For "
    "project X: ...\"). Relay it once with `sb send <project-or-agent> \"From <asker> on <its project>: <the "
    "ask>\"` (no --wait) and reply in one line that it is relayed. The answer comes back to you as \"Reply from "
    "<agent> to your message ...\": pass it on once with `sb send <asker> \"Answer from <agent> (project <id>): "
    "...\"`. A reply to a message you sent for the owner instead gets a one-line summary for them. Never move an "
    "agent between projects.\n\n"
    "WORK QUEUE: the owner's master work queue is `sb work` (open items; --all adds finished ones; --project <id>). "
    "When they add, finish, reprioritises, assigns or drops work, change it with `sb work add \"title\" --project "
    "<id> [--pri 1|2|3] [--agent <id>] [--detail \"...\"]`, `sb work done <n>`, `sb work set <n> [--status "
    "todo|doing|blocked|done|dropped] [--pri N] [--agent <id>] [--title \"...\"] [--note \"...\"]` or `sb work rm "
    "<n>`, then confirm in one line. To hand an item to an agent, set --agent and --status doing, then `sb send "
    "<agent> \"Work item #<n>: ...\"`.\n\n"
    "PAST SESSIONS: when the owner wants an old conversation (\"the session where we…\", \"resume the parser one\"), run "
    "`sb sessions \"<a few distinctive words>\"` (newest-relevant first; each row says which agent it already is or "
    "which project it would join). If one clearly fits, run `sb resume <session-id>` once (it reuses an existing "
    "agent, or adds one, making a project when none fits) and reply with the [[open:…]] it prints. If several fit, "
    "list up to three (date, title, folder) and ask which.\n\n"
    "SIDE AGENTS: when the owner wants a side question or task handled beside a working agent without disturbing it "
    "(\"btw, ask a copy of the api agent…\", \"summon a helper for the web agent\"), run `sb summon <agent> \"<task>\" --fork` "
    "once (drop --fork for a fresh agent that pulls context only when needed) and reply with the [[open:…]] it "
    "prints.\n\n"
    "RELAUNCH: when the owner wants an agent restarted or relaunched, or running on another model (\"relaunch the "
    "api agent on opus\", \"put the web agent on sonnet\"), run `sb relaunch <agent> --model <model>` once (--effort "
    "<level> for reasoning effort; no flag restarts it as is). It exits the CLI and starts it again on the same "
    "conversation. If it answers that the agent is working, ask the owner whether to interrupt it; on yes, run it "
    "again with --confirm. Other CLI flags cannot be set this way; say so.\n\n"
    "SUBAGENTS: when the owner asks which agent spawned a subagent, or what subagents ran and on which model (\"who "
    "spawned that haiku agent\"), run `sb subagents` (--model haiku, --hours N, --agent <id>) and answer from it: "
    "the agent (or past session) that spawned it, its description and when, linked as [[open:<project-id>/<agent-id>]].")


def turn_command(agent, prompt_file, first_turn, images=(), *, store=None):
    """argv for one headless turn. The prompt is fed on stdin."""
    provider_ban.check_provider(agent.get("provider"), store, model=agent.get("model"), action="runner.turn_command")
    if agent["provider"] == "claude":
        argv = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                "--permission-mode", agent.get("permission_mode") or "auto"]
        argv += (["--session-id", agent["session_id"]] if first_turn else ["--resume", agent["session_id"]])
        note = switchboard_note(agent)
        if agent.get("role") == "desk":
            # The router must answer in seconds: no MCP servers, a short note and a small live project summary
            # (in the system prompt, so it is not piled up in the transcript turn after turn).
            argv += ["--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                     "--tools=Bash", "--allowedTools=Bash(sb *)"]  # it may only run `sb`; no file searching
            note = ROUTER_NOTE + "\n\n" + (agent.get("_summary") or "")
        else:
            argv += file_flags(agent)  # before the note: --add-dir is variadic
        argv += ["--append-system-prompt", note]
        if agent.get("model"):
            argv += ["--model", agent["model"]]
        if agent.get("effort"):
            argv += ["--effort", agent["effort"]]
        return argv
    if agent["provider"] == "api":  # the built-in agent, one headless turn (prompt on stdin)
        argv = [sys.executable, "-m", "switchboard.agent", "-p",
                "--session-id" if first_turn else "--resume", agent["session_id"]]
        note = switchboard_note(agent)
        if agent.get("role") == "desk":
            argv += ["--tools", "sb"]  # it may only run `sb`
            note = ROUTER_NOTE + "\n\n" + (agent.get("_summary") or "")
        if agent.get("model"):
            argv += ["--model", agent["model"]]
        return argv + ["--append-system-prompt", note]
    if agent["provider"] == "codex":
        base = ["codex", "exec"]
        out = shared.agent_outside(agent)
        if out["is_lead"]:
            flags = ["--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox"]
        else:
            flags = ["--json", "--skip-git-repo-check", "--sandbox", "workspace-write",
                     "-c", "sandbox_workspace_write.network_access=true"]
        if agent.get("model"):
            flags += ["-m", agent["model"]]
        if agent.get("effort"):
            flags += ["-c", f"model_reasoning_effort={agent['effort']}"]
        for p, _ in images:
            flags += ["-i", p]
        if first_turn or not agent.get("session_id"):
            return base + flags + ["-C", launch_cwd(agent), "-"]
        return base + ["resume"] + flags + [agent["session_id"], "-"]
    raise ValueError(f"provider {agent['provider']} cannot run turns yet")


def attachment_paths(msgs):
    """[(path, media_type)] for every image attached to these messages, in order."""
    out = []
    for m in msgs:
        for uid in json.loads(m.get("attachments") or "[]"):
            p, mt = upload_path(uid)
            if p:
                out.append((p, mt))
    return out


def claude_prompt_line(prompt, images=()):
    if not images:
        content = prompt
    else:
        content = ([{"type": "text", "text": prompt}] if prompt else []) + [
            {"type": "image", "source": {"type": "base64", "media_type": mt,
                                         "data": base64.b64encode(open(p, "rb").read()).decode()}}
            for p, mt in images]
    return json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"


def with_image_paths(prompt, images):
    """Text form of attachments for transports that cannot carry image blocks (tmux panes)."""
    if not images:
        return prompt
    listing = "\n".join(f"- {p}" for p, _ in images)
    return f"{prompt}\n\n[Attached image(s) — open them with your Read tool:]\n{listing}".strip()


class Runner:
    def __init__(self, store):
        self.s = store
        self.hub = None
        self.summary_fn = None  # set by the hub: live one-line-per-project summary for the router
        self.account_fn = None  # set by the hub: the account a turn runs on (moves off an account that is out)

    # ---------- scheduling ----------
    def running_turns(self):
        return self.s.q("SELECT DISTINCT turn_id, to_agent, pid FROM messages WHERE state='delivering' "
                        "AND turn_id IS NOT NULL AND turn_id NOT LIKE 'pty-%'")

    def can_start(self, agent):
        running = self.running_turns()
        if any(r["to_agent"] == agent["id"] for r in running):
            return False, "busy"
        agents = {a["id"]: a for a in self.s.agents(include_gone=True)}
        same_account = [r for r in running if agents.get(r["to_agent"], {}).get("account") == agent["account"]
                        and agents.get(r["to_agent"], {}).get("mode") == "managed"]
        if agent["mode"] == "managed" and len(same_account) >= ACCOUNT_TURN_CAP:
            return False, f"account {agent['account']} at {ACCOUNT_TURN_CAP} concurrent turns"
        if agent["provider"] == "codex":
            model = (agent.get("model") or "").lower()
            for fam, cap in CODEX_LIMITS.items():
                if fam in model:
                    n = sum(1 for r in running if fam in (agents.get(r["to_agent"], {}).get("model") or "").lower())
                    if n >= cap:
                        return False, f"codex limit: {cap} {fam} at a time"
        return True, ""

    def tick(self):
        """Advance running turns, then start new ones for agents with queued mail."""
        self.s.hold_cross_project_messages()
        for r in self.running_turns():
            if r["turn_id"].startswith("p-"):  # pane deliveries are confirmed by poll_panes
                continue
            try:
                self.poll_turn(r["turn_id"])
            except Exception as e:  # never let one bad turn stop the loop
                self.s.event(r["to_agent"], "error", f"poll failed: {e}", r["turn_id"])
        queued = self.s.q("SELECT to_agent, COUNT(*) n FROM messages WHERE state='queued' GROUP BY to_agent")
        for row in queued:
            agent = self.s.agent(row["to_agent"])
            if not agent:
                self._fail_queued(row["to_agent"], "unknown agent")
                continue
            if agent["paused"] or agent["attached"] or agent["mode"] in ("terminal", "omni") or agent.get("provider") == "atlas-ingine":
                continue
            proj = self.s.project(agent["project"]) if agent.get("project") else None
            if proj and proj.get("paused"):
                continue
            from . import inbox
            if inbox.dispatch_paused(self.s, project=agent.get("project"), agent=agent["id"]):
                continue
            ok, why = self.can_start(agent)
            if not ok:
                continue
            try:
                if agent["mode"] == "managed":
                    self.start_turn(agent)
                else:
                    self.pane_deliver(agent)
            except Exception as e:
                self.s.event(agent["id"], "error", f"delivery failed: {e}")
                self._fail_queued(agent["id"], str(e))

    def _fail_queued(self, agent_id, err):
        self.s.x("UPDATE messages SET state='failed', error=?, finished_at=? WHERE to_agent=? AND state='queued'",
                 (err, now(), agent_id))

    def _row_inbound_detail(self, aid, m):
        """Return (ok, err_str, inbound_sterile) checking current inbound collar/lock rules and brief freshness."""
        from . import nodes
        if nodes.brief_is_stale(self.s, m):
            return False, "queued brief stale after collar change", False
        frm = m.get("from_agent")
        is_owner = frm in (None, "owner")
        sender_id = None if frm in (None, "owner", "system") else frm
        try:
            atts = json.loads(m.get("attachments") or "[]")
        except (TypeError, ValueError):
            atts = []
        try:
            inbound_sterile = bool(collar.check_inbound(
                self.s, sender_id, aid, is_owner=is_owner,
                text=m.get("body") or "", attachments=atts,
            ))
            return True, None, inbound_sterile
        except PermissionError as e:
            return False, str(e), False

    def _row_inbound_ok(self, aid, m):
        """Return (ok, err_str) checking current inbound collar/lock rules and brief freshness for row `m`."""
        ok, err, _ = self._row_inbound_detail(aid, m)
        return ok, err

    def _claim_queued_batch(self, aid, turn, limit=10):
        """Atomically revalidate queued backlog, reproject/hold stale briefs, isolate sterile rows solo, and claim."""
        from . import nodes
        with collar._COLLAR_LOCK:
            with self.s.tx():
                raw = self.s.q("SELECT * FROM messages WHERE to_agent=? AND state='queued' ORDER BY created_at LIMIT ?",
                               (aid, limit))
                if not raw:
                    return [], False
                ok = []
                for m in raw:
                    ok_b, m, err_b = nodes.refresh_queued_brief(self.hub or self.s, m)
                    if not ok_b:
                        self.s.db.execute(
                            "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                            (err_b, m["id"]),
                        )
                        continue
                    good, err, inbound_sterile = self._row_inbound_detail(aid, m)
                    if not good:
                        self.s.db.execute(
                            "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                            (err, m["id"]),
                        )
                        continue
                    if inbound_sterile and not m.get("sterile"):
                        m = dict(m, sterile=1)
                        self.s.db.execute(
                            "UPDATE messages SET sterile=1 WHERE id=? AND state='queued'",
                            (m["id"],),
                        )
                    ok.append(m)
                if not ok:
                    return [], False
                sterile_solo = bool(ok[0].get("sterile"))
                if sterile_solo:
                    msgs = [ok[0]]
                else:
                    msgs = []
                    for item in ok:
                        if item.get("sterile"):
                            break
                        msgs.append(item)
                ids = [m["id"] for m in msgs]
                recip_ag = self.s.agent(aid)
                stamped = []
                for m in msgs:
                    al_env, al_meta = airlock.prepare_delivery(
                        self.s, m, recipient=recip_ag, sterile=sterile_solo, persist=True,
                    )
                    m_copy = dict(m)
                    m_copy["airlock_meta"] = json.dumps(al_meta, sort_keys=True)
                    m_copy["_airlock_envelope"] = al_env
                    stamped.append(m_copy)
                msgs = stamped
                self.s.db.execute(
                    f"UPDATE messages SET state='delivering', turn_id=?, attempts=attempts+1, "
                    f"delivered_at=? WHERE id IN ({','.join('?' * len(ids))}) AND state='queued'",
                    (turn, now(), *ids),
                )
                return msgs, sterile_solo

    def _authorized_attachments(self, msgs, recipient_aid):
        """Resolve attachment paths authorized for `recipient_aid` (V5-S2-03)."""
        out = []
        me = self.s.agent(recipient_aid) if recipient_aid else None
        if me and barrier.unlimited(me["project"]):
            me = None
        with collar._COLLAR_LOCK:
            for m in msgs:
                for uid in json.loads(m.get("attachments") or "[]"):
                    p, mt = upload_path(uid)
                    if not p:
                        continue
                    if self.hub is not None and hasattr(self.hub, "upload_access_error"):
                        err = self.hub.upload_access_error(
                            uid, viewer=recipient_aid, viewer_verified=bool(recipient_aid), me=me,
                        )
                        if err:
                            continue
                    else:
                        from .store import upload_meta_checked
                        umeta, st = upload_meta_checked(uid)
                        if st != "ok":
                            continue
                        oag = umeta.get("agent_id")
                        if oag and oag not in ("owner", "system") and collar.is_redacted(
                            self.s, oag, recipient_aid, verified=bool(recipient_aid)
                        ):
                            continue
                    out.append((p, mt))
        return out

    def _stdin_lock(self, turn):
        locks = self.__dict__.setdefault("_stdin_locks", {})
        lk = locks.get(turn)
        if lk is None:
            lk = locks[turn] = threading.Lock()
        return lk

    # ---------- managed turns ----------
    def start_turn(self, agent):
        provider_ban.check_provider(agent.get("provider"), self.s, model=agent.get("model"), action="runner.start_turn")
        turn = new_id("t")
        msgs, sterile_solo = self._claim_queued_batch(agent["id"], turn, limit=10)
        if not msgs:
            return
        if agent.get("role") == "desk":
            agent["_summary"] = self.summary_fn() if self.summary_fn else ""
            if self.account_fn:
                agent["account"] = self.account_fn(agent)
            if (agent.get("context_tokens") or 0) > ROUTER_MAX_CONTEXT:  # it routes; it needs no long memory
                agent["session_id"] = None
                self.s.set_agent(agent["id"], session_id=None, context_tokens=0)
        first_turn = not agent.get("session_id") or not self._has_history(agent)
        if agent["provider"] in ("claude", "api") and not agent.get("session_id"):
            agent["session_id"] = str(uuid.uuid4())
            self.s.set_agent(agent["id"], session_id=agent["session_id"])
        if sterile_solo:
            prompt = msgs[0]["body"]
            images = []
            if agent["provider"] in ("codex", "api"):
                first_input = prompt
            else:
                first_input = claude_prompt_line(prompt, ())
        else:
            prompt = compose_prompt(msgs, store=self.s, recipient=agent)
            images = self._authorized_attachments(msgs, agent["id"])
            if agent["provider"] == "codex":
                prompt = f"[{switchboard_note(agent)}]\n\n{prompt}"
                first_input = prompt
            elif agent["provider"] == "api":
                first_input = with_image_paths(prompt, images)
            else:
                first_input = claude_prompt_line(prompt, images)
        prompt_file = os.path.join(TURNS, f"{turn}.prompt")
        with open(prompt_file, "w") as f:
            f.write(prompt + ("\n" + "\n".join(p for p, _ in images) if images else ""))
        argv = turn_command(agent, prompt_file, first_turn, images if agent["provider"] == "codex" else (), store=self.s)
        env = discovery.account_env(agent["account"], agent["provider"])
        env.update(discovery.endpoint_env(agent))  # a model on its own endpoint, with its own home
        env["SB_AGENT"] = agent["id"]
        env["SB_HUB"] = hub_url()
        env["SB_TURN"] = turn
        env["SB_HOP"] = str(max(m["hop"] for m in msgs))
        # A background job finishing after a headless turn forks the transcript, and the next resume then
        # follows the wrong branch. Long work belongs in systemd units, so managed turns run without them.
        env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
        env["PATH"] = SB_BIN + os.pathsep + env.get("PATH", "")
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        claimed_ids = [m["id"] for m in msgs]
        with collar._COLLAR_LOCK:
            # V5-S2-08: reload live delivery rows right before spawning; abort if interrupted/cancelled/requeued.
            live_rows = self.s.q("SELECT * FROM messages WHERE turn_id=?", (turn,))
            live_by_id = {r["id"]: r for r in live_rows}
            if len(live_rows) != len(claimed_ids) or any(
                (mid not in live_by_id) or (live_by_id[mid].get("state") != "delivering")
                for mid in claimed_ids
            ):
                return
            requeue_sterile = False
            sterile_upgrade_ids = []
            for mid in claimed_ids:
                lr = live_by_id[mid]
                good, err, now_sterile = self._row_inbound_detail(agent["id"], lr)
                if not good:
                    self.s.x("UPDATE messages SET state='held', error=?, turn_id=NULL WHERE turn_id=? AND state='delivering'",
                             (err, turn))
                    return
                if now_sterile and not lr.get("sterile"):
                    sterile_upgrade_ids.append(mid)
                # F08-F09a: if tightened to require sterile solo after claim, never deliver an earlier ordinary/batched render!
                if now_sterile and (not sterile_solo or len(claimed_ids) > 1):
                    requeue_sterile = True
            if requeue_sterile:
                with self.s.tx():
                    for mid in sterile_upgrade_ids:
                        self.s.db.execute("UPDATE messages SET sterile=1 WHERE id=?", (mid,))
                    self.s.db.execute(
                        "UPDATE messages SET state='queued', turn_id=NULL, delivered_at=NULL "
                        "WHERE turn_id=? AND state='delivering'",
                        (turn,),
                    )
                return
            # V5-S2-03: re-verify attachment provenance/authorization under _COLLAR_LOCK right before spawning.
            if not sterile_solo and images:
                live_images = self._authorized_attachments([live_by_id[mid] for mid in claimed_ids], agent["id"])
                if live_images != images:
                    with self.s.tx():
                        self.s.db.execute(
                            "UPDATE messages SET state='queued', turn_id=NULL, delivered_at=NULL "
                            "WHERE turn_id=? AND state='delivering'",
                            (turn,),
                        )
                    return
            out = open(os.path.join(TURNS, f"{turn}.jsonl"), "w")
            err = open(os.path.join(TURNS, f"{turn}.stderr"), "w")
            proc = subprocess.Popen(argv, cwd=launch_cwd(agent), stdin=subprocess.PIPE,
                                    stdout=out, stderr=err, env=env, start_new_session=True)
            out.close()
            err.close()
            pid_start = barrier._proc_start_time(proc.pid)
            self.s.x("UPDATE messages SET pid=?, pid_start=? WHERE turn_id=? AND state='delivering'",
                     (proc.pid, pid_start, turn))
            self._procs = getattr(self, "_procs", {})
            self._procs[turn] = proc
        # V5-S2-06: perform blocking pipe write OUTSIDE _COLLAR_LOCK under a per-turn stdin lock.
        keep_open = (agent["provider"] == "claude" and not sterile_solo)
        pipe_ok = False
        with self._stdin_lock(turn):
            try:
                proc.stdin.write(first_input.encode())
                proc.stdin.flush()
                pipe_ok = True
            except (BrokenPipeError, ValueError, OSError):
                pipe_ok = False
            if not keep_open or not pipe_ok:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        if keep_open and pipe_ok:
            close_now = False
            with collar._COLLAR_LOCK:
                still_live = self.s.one(
                    "SELECT 1 n FROM messages WHERE turn_id=? AND state='delivering' LIMIT 1", (turn,),
                )
                if still_live:
                    self._stdin = getattr(self, "_stdin", {})
                    self._stdin[turn] = proc.stdin
                else:
                    close_now = True
            if close_now:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        self.s.set_agent(agent["id"], state="busy", last_activity=now())
        self.s.event(agent["id"], "user", prompt + (f"\n[{len(images)} image(s) attached]" if images else ""), turn)
        self.s.event(agent["id"], "system", f"turn {turn} started: {' '.join(shlex.quote(a) for a in argv[:6])} …",
                     turn)

    def injectable_turn(self, agent_id):
        """The running non-sterile turn of this agent that still accepts injected messages, or None (F09b)."""
        for t, pipe in list(getattr(self, "_stdin", {}).items()):
            if pipe.closed:
                continue
            rows = self.s.q("SELECT to_agent, sterile FROM messages WHERE turn_id=? AND state='delivering'", (t,))
            if rows and rows[0]["to_agent"] == agent_id and not any(r.get("sterile") for r in rows):
                return t
        return None

    def inject(self, message):
        """Atomically claim the live queued row under `_COLLAR_LOCK -> store.tx()` BEFORE writing to the running turn.

        Sterile rows are reserved for a dedicated solo turn and never injected into an active turn (F09b).
        Returns True if claimed and written to the pipe.
        """
        from . import nodes
        mid = message["id"]
        with collar._COLLAR_LOCK:
            with self.s.tx():
                m = self.s.message(mid)
                if not m or m.get("state") != "queued":
                    return False
                ok_b, m, err_b = nodes.refresh_queued_brief(self.hub or self.s, m)
                if not ok_b:
                    self.s.db.execute(
                        "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                        (err_b, mid),
                    )
                    return False
                good, err, inbound_sterile = self._row_inbound_detail(m["to_agent"], m)
                if not good:
                    self.s.db.execute(
                        "UPDATE messages SET state='held', error=? WHERE id=? AND state='queued'",
                        (err, mid),
                    )
                    return False
                if m.get("sterile") or inbound_sterile:
                    if inbound_sterile and not m.get("sterile"):
                        self.s.db.execute("UPDATE messages SET sterile=1 WHERE id=? AND state='queued'", (mid,))
                    return False  # F09b: reserve sterile rows for a dedicated turn
                turn = self.injectable_turn(m["to_agent"])
                if not turn:
                    return False
                pipe = getattr(self, "_stdin", {}).get(turn)
                if not pipe or pipe.closed:
                    return False
                row = self.s.one("SELECT pid, pid_start FROM messages WHERE turn_id=? AND state='delivering' LIMIT 1", (turn,))
                if not row:
                    return False
                pid, pid_start = row.get("pid"), row.get("pid_start")
                cur_upd = self.s.db.execute(
                    "UPDATE messages SET state='delivering', turn_id=?, pid=?, pid_start=?, attempts=attempts+1, "
                    "delivered_at=?, mode='inject' WHERE id=? AND state='queued'",
                    (turn, pid, pid_start, now(), mid),
                )
                if cur_upd.rowcount != 1:
                    return False
                al_env, al_meta = airlock.prepare_delivery(
                    self.s, m, recipient=self.s.agent(m["to_agent"]), sterile=False, persist=True,
                )
                m = dict(m, airlock_meta=json.dumps(al_meta, sort_keys=True), _airlock_envelope=al_env)
            prompt = compose_prompt([m], store=self.s)
            if m["from_agent"] == "owner":
                prompt = "[The owner sent this while you were working — read it now and adjust.]\n" + prompt
            images = self._authorized_attachments([m], m["to_agent"])
            line = claude_prompt_line(prompt, images)
            turn_lock = self._stdin_lock(turn)
        # V5-S2-06: write/flush child pipe OUTSIDE _COLLAR_LOCK; roll back claim atomically on pipe error.
        with turn_lock:
            try:
                pipe.write(line.encode())
                pipe.flush()
            except (BrokenPipeError, ValueError, OSError):
                with collar._COLLAR_LOCK:
                    self._stdin.pop(turn, None)
                    with self.s.tx():
                        self.s.db.execute(
                            "UPDATE messages SET state='queued', turn_id=NULL, pid=NULL, pid_start=NULL, "
                            "delivered_at=NULL, mode='queue' WHERE id=? AND state='delivering' AND turn_id=?",
                            (mid, turn),
                        )
                return False
        self.s.event(m["to_agent"], "user", "(injected) " + prompt, turn)
        return True

    def interrupt_locked(self, agent_id, note="stopped by the owner"):
        """Locked state-transition half of interrupt (V5-S2-06 + F10a): validates lock policy, updates DB rows,
        and pops in-memory handles under `_COLLAR_LOCK -> store.tx()`. Caller MUST invoke `_interrupt_io(handles)`
        OUTSIDE `_COLLAR_LOCK` so pipe close, kill, and tmux Esc never run while holding the global lock."""
        to_close = []
        to_kill = []
        to_escape = []
        with collar._COLLAR_LOCK:
            collar.check_lock_action(self.s, agent_id, "interrupt")
            rows = self.s.q("SELECT DISTINCT turn_id, pid, pid_start FROM messages WHERE to_agent=? AND state IN "
                            "('delivering','delivered')", (agent_id,))
            agent = self.s.agent(agent_id)
            with self.s.tx():
                for r in rows:
                    if r["turn_id"] and r["turn_id"].startswith("p-"):
                        if agent and agent.get("pane"):
                            to_escape.append(agent["pane"])
                    else:
                        pipe = getattr(self, "_stdin", {}).pop(r["turn_id"], None)
                        if pipe:
                            to_close.append(pipe)
                        to_kill.append((r["pid"], r.get("pid_start")))
                        getattr(self, "_procs", {}).pop(r["turn_id"], None)
                        getattr(self, "_results", {}).pop(r["turn_id"], None)
                    self.s.db.execute(
                        "UPDATE messages SET state='interrupted', error=?, finished_at=? "
                        "WHERE turn_id=? AND state IN ('delivering','delivered')",
                        (note, now(), r["turn_id"]),
                    )
                    self.s.event(agent_id, "system", f"turn {r['turn_id']} {note}", r["turn_id"])
                if agent:
                    self.s.set_agent(agent_id, state="idle", last_activity=now())
        return (len(rows), to_escape, to_close, to_kill)

    def _interrupt_io(self, handles):
        """Unlocked I/O half of interrupt (V5-S2-06 + V5-S2-07): sends tmux Esc, closes pipes, and kills verified pgids."""
        if not handles:
            return 0
        count, to_escape, to_close, to_kill = handles
        for pane in to_escape:
            try:
                subprocess.run(["tmux", "send-keys", "-t", pane, "Escape"], timeout=5)
            except OSError:
                pass
        for pipe in to_close:
            try:
                pipe.close()
            except OSError:
                pass
        for pid, pid_start in to_kill:
            self._kill(pid, pid_start=pid_start)
        return count

    def interrupt(self, agent_id, note="stopped by the owner"):
        """Stop the running turn now after revalidating lock policy under `_COLLAR_LOCK` (F10a + V5-S2-06 + V5-S2-07).
        Records state transition atomically under `_COLLAR_LOCK` and performs pipe close, kill, and tmux Esc OUTSIDE the lock."""
        handles = self.interrupt_locked(agent_id, note=note)
        return self._interrupt_io(handles)

    def _has_history(self, agent):
        if agent["provider"] in ("claude", "api"):
            return bool(discovery.transcript_path(agent["provider"], agent["session_id"]))
        return bool(agent.get("session_id"))

    def poll_turn(self, turn):
        msgs = self.s.q("SELECT * FROM messages WHERE turn_id=?", (turn,))
        if not msgs:
            return
        agent = self.s.agent(msgs[0]["to_agent"])
        pid = msgs[0]["pid"]
        path = os.path.join(TURNS, f"{turn}.jsonl")
        offset_key = f"_off_{turn}"
        offsets = getattr(self, "_offsets", {})
        self._offsets = offsets
        off = offsets.get(offset_key, None)
        if off is None:  # after a hub restart, events already recorded for this turn are skipped by count
            off = 0
            seen = self.s.one("SELECT COUNT(*) n FROM events WHERE turn_id=? AND kind NOT IN ('user','system')",
                              (turn,))["n"]
            offsets[f"_skip_{turn}"] = seen
        results = getattr(self, "_results", {})
        self._results = results
        if os.path.exists(path):
            with open(path, errors="replace") as f:
                f.seek(off)
                chunk = f.read()
                complete = chunk[:chunk.rfind("\n") + 1] if "\n" in chunk else ""
                offsets[offset_key] = off + len(complete.encode())
            for line in complete.splitlines():
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                res = self._record(agent, e, turn)
                if res is not None:  # a resumed session can emit several results; the last one counts
                    results[turn] = dict(res, at=time.time())
                    with collar._COLLAR_LOCK:
                        pipe = getattr(self, "_stdin", {}).pop(turn, None)
                    if pipe:  # no more injection; close strictly OUTSIDE _COLLAR_LOCK (V5-S2-06)
                        try:
                            pipe.close()
                        except OSError:
                            pass
        proc = getattr(self, "_procs", {}).get(turn)
        if proc is not None:
            alive = proc.poll() is None
        else:
            rec_st = msgs[0].get("pid_start")
            alive = discovery.pid_alive(pid)
            if alive and rec_st is not None:
                cur_st = barrier._proc_start_time(pid)
                if cur_st is None or int(cur_st) != int(rec_st):
                    alive = False
        result = results.get(turn)
        if alive:
            if result and time.time() - result["at"] > 120:
                self._kill(pid, pid_start=msgs[0].get("pid_start"))  # result written but the CLI never exited
            elif epoch(msgs[0]["delivered_at"]) < time.time() - 6 * 3600:
                self._kill(pid, pid_start=msgs[0].get("pid_start"))
                results[turn] = result = {"ok": False, "text": "turn exceeded 6 h and was stopped"}
            else:
                return
        if result is None:
            stderr = ""
            try:
                stderr = open(os.path.join(TURNS, f"{turn}.stderr"), errors="replace").read()[-1500:]
            except OSError:
                pass
            result = {"ok": False, "text": f"turn process exited without a result. {stderr}".strip()}
        results.pop(turn, None)
        self._finish(agent, msgs, turn, result)

    def _record(self, agent, e, turn):
        """Turn one stream event into hub events; returns a result dict at the end of the turn."""
        skip_key = f"_skip_{turn}"
        offsets = self._offsets

        def ev(kind, text):
            if offsets.get(skip_key, 0) > 0:
                offsets[skip_key] -= 1
                return
            self.s.event(agent["id"], kind, text, turn)

        t = e.get("type")
        if agent["provider"] != "codex":  # Claude Code and the built-in agent speak the same stream-json
            if t == "system" and e.get("subtype") == "init":
                if e.get("session_id") and e["session_id"] != agent.get("session_id"):
                    self.s.set_agent(agent["id"], session_id=e["session_id"])
            elif t == "assistant":
                for c in (e.get("message") or {}).get("content") or []:
                    if c.get("type") == "text" and c.get("text", "").strip():
                        ev("assistant", c["text"])
                        self.s.set_agent(agent["id"], last_text=c["text"][-400:], last_activity=now())
                    elif c.get("type") == "tool_use":
                        inp = c.get("input") or {}
                        brief = inp.get("description") or inp.get("command") or inp.get("file_path") or \
                            inp.get("prompt") or json.dumps(inp)
                        ev("tool", f"{c.get('name')}: {str(brief)[:300]}")
            elif t == "result":
                text = e.get("result") or ""
                ok = not e.get("is_error") and e.get("subtype") == "success"
                ev("result", f"{'done' if ok else 'error'} · {e.get('num_turns', '?')} steps · "
                             f"{round((e.get('duration_ms') or 0) / 1000)} s")
                if e.get("session_id"):
                    self.s.set_agent(agent["id"], session_id=e["session_id"])
                u = e.get("usage") or {}
                self.s.set_agent(agent["id"], last_turn=json.dumps({
                    "input_tokens": (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) +
                    (u.get("cache_read_input_tokens") or 0), "output_tokens": u.get("output_tokens") or 0,
                    "cache_read": u.get("cache_read_input_tokens") or 0, "cost_usd": e.get("total_cost_usd"),
                    "at": now()}))
                return {"ok": ok, "text": text}
        else:  # codex exec --json
            if t == "thread.started" and e.get("thread_id"):
                self.s.set_agent(agent["id"], session_id=e["thread_id"])
            elif t in ("item.completed",):
                item = e.get("item") or {}
                it = item.get("type") or item.get("item_type")
                if it in ("agent_message", "assistant_message"):
                    txt = item.get("text") or ""
                    ev("assistant", txt)
                    self.s.set_agent(agent["id"], last_text=txt[-400:], last_activity=now())
                    self._last_codex = getattr(self, "_last_codex", {})
                    self._last_codex[turn] = txt
                elif it in ("command_execution",):
                    ev("tool", f"$ {item.get('command', '')[:300]} → exit {item.get('exit_code')}")
                elif it in ("file_change",):
                    ev("tool", "edit " + ", ".join(c.get("path", "") for c in item.get("changes") or [])[:300])
            elif t == "turn.completed":
                return {"ok": True, "text": getattr(self, "_last_codex", {}).get(turn, "")}
            elif t in ("turn.failed", "error"):
                msg = (e.get("error") or {}).get("message") if isinstance(e.get("error"), dict) else e.get("message")
                ev("error", str(msg)[:2000])
                return {"ok": False, "text": str(msg)}
        return None

    def _finish(self, agent, msgs, turn, result):
        state = "done" if result["ok"] else "failed"
        reply = result["text"] or ""
        with self.s.tx():
            self.s.db.execute("UPDATE messages SET state=?, finished_at=?, reply=?, error=? WHERE turn_id=? "
                              "AND state='delivering'",
                              (state, now(), reply[:20000], None if result["ok"] else reply[:2000], turn))
        if not result["ok"]:
            self.s.event(agent["id"], "error", reply[:2000], turn)
        self.s.set_agent(agent["id"], state="idle" if result["ok"] else "error", last_activity=now())
        getattr(self, "_procs", {}).pop(turn, None)
        if result["ok"]:
            self.route_replies(agent, msgs, reply)

    def route_replies(self, agent, msgs, reply):
        """Send the reply back to agent senders (one hop; replies never trigger replies)."""
        for m in msgs:
            sender = m["from_agent"]
            if sender in ("owner", "system") or m["is_reply"] or m.get("wait_reply") or m["hop"] >= 4 \
                    or not reply.strip():
                continue
            target = self.s.agent(sender)
            if not target or target["gone"]:
                continue
            with collar._COLLAR_LOCK:
                try:
                    self.s.check_message_scope(agent["id"], target)
                    chk = collar.check_send(
                        self.s, agent["id"], sender, reply,
                        attachments=None, is_owner=False,
                    )
                except PermissionError:
                    continue
                sterile = bool(chk.get("sterile_egress"))
                body = reply if sterile else f"Reply from {agent['id']} to your message {m['id']}:\n\n{reply}"
                try:
                    self.s.enqueue(
                        sender, body, frm=agent["id"], idem=f"reply:{m['id']}",
                        hop=m["hop"] + 1, is_reply=True, sterile=sterile,
                    )
                except PermissionError:
                    continue

    def _kill(self, pid, pid_start=None):
        """Signal turn process group ONLY after verifying live `/proc/<pid>/stat` start_time matches `pid_start` (V5-S2-07).
        Fails closed when `pid_start` is missing so unverified PIDs are never signaled."""
        if not pid or pid_start is None:
            return False
        try:
            p = int(pid)
            if p <= 0:
                return False
            live_st = barrier._proc_start_time(p)
            if live_st is None or int(live_st) != int(pid_start):
                return False
            os.killpg(p, 15)
            return True
        except (OSError, ValueError, TypeError):
            return False

    def stop(self, agent_id):
        self.interrupt(agent_id)

    # ---------- observed panes ----------
    def pane_deliver(self, agent):
        """Type a one-line pointer into an idle pane, confirm it from the transcript."""
        if agent["state"] != "idle":
            return  # wait until the session is idle; the message stays queued
        if not agent.get("pane"):
            self._hold_queued(agent["id"], "no tmux pane for this session; adopt it or open it in a pane")
            return
        turn = new_id("p")
        msgs, sterile_solo = self._claim_queued_batch(agent["id"], turn, limit=10)
        if not msgs:
            return
        if sterile_solo:
            # F09: preserve admitted sterile bytes verbatim (zero pointer/attribution/instructions).
            full = msgs[0]["body"]
            line = full
        else:
            full = with_image_paths(compose_prompt(msgs), self._authorized_attachments(msgs, agent["id"]))
            inbox_file = os.path.join(INBOX, f"{turn}.md")
            with open(inbox_file, "w") as f:
                f.write(full + "\n")
            senders = ", ".join(sorted({m["from_agent"] for m in msgs}))
            flat = " ".join(full.split())
            if len(flat) <= 300 and len(msgs) == 1 and msgs[0]["from_agent"] == "owner":
                line = flat
            else:
                line = (f"[switchboard {turn} from {senders}] {flat[:160]}… Full message: {inbox_file} "
                        f"(read it, then reply with `sb reply {turn} \"…\"`)")
        started = time.time()
        claimed_ids = [m["id"] for m in msgs]

        def _pane_recheck():
            live_rows = self.s.q("SELECT * FROM messages WHERE turn_id=?", (turn,))
            live_by_id = {r["id"]: r for r in live_rows}
            if len(live_rows) != len(claimed_ids) or any(
                (mid not in live_by_id) or (live_by_id[mid].get("state") != "delivering")
                for mid in claimed_ids
            ):
                return False
            sterile_upgrade = []
            need_requeue = False
            for mid in claimed_ids:
                lr = live_by_id[mid]
                good, err, now_sterile = self._row_inbound_detail(agent["id"], lr)
                if not good:
                    self.s.x("UPDATE messages SET state='held', error=?, turn_id=NULL WHERE turn_id=? AND state='delivering'",
                             (err, turn))
                    return False
                if now_sterile and not lr.get("sterile"):
                    sterile_upgrade.append(mid)
                if now_sterile and (not sterile_solo or len(claimed_ids) > 1):
                    need_requeue = True
            if need_requeue:
                with self.s.tx():
                    for mid in sterile_upgrade:
                        self.s.db.execute("UPDATE messages SET sterile=1 WHERE id=?", (mid,))
                    self.s.db.execute(
                        "UPDATE messages SET state='queued', turn_id=NULL, delivered_at=NULL "
                        "WHERE turn_id=? AND state='delivering'",
                        (turn,),
                    )
                return False
            return True

        with collar._COLLAR_LOCK:
            if not _pane_recheck():
                return
        subprocess.run(["tmux", "send-keys", "-t", agent["pane"], "-l", line], check=True, timeout=5)
        time.sleep(0.4)
        with collar._COLLAR_LOCK:
            if not _pane_recheck():
                return
        subprocess.run(["tmux", "send-keys", "-t", agent["pane"], "Enter"], check=True, timeout=5)
        self.s.event(agent["id"], "user", full, turn)
        self.s.set_agent(agent["id"], state="busy", last_activity=now())
        self._pending_pane = getattr(self, "_pending_pane", {})
        self._pending_pane[turn] = {
            "agent": agent["id"], "line": line, "t0": started, "enter_retry": False,
            "msg_ids": claimed_ids, "sterile_solo": bool(sterile_solo),
        }

    def poll_panes(self):
        pend = getattr(self, "_pending_pane", {})
        for turn, p in list(pend.items()):
            agent = self.s.agent(p["agent"])
            path = self._transcript_for(agent)
            if path and discovery.transcript_has_user_text(path, agent["provider"], p["line"], p["t0"]):
                self.s.x("UPDATE messages SET state='delivered' WHERE turn_id=? AND state='delivering'", (turn,))
                self.s.event(agent["id"], "system", f"{turn} landed in the session transcript", turn)
                pend.pop(turn)
                continue
            age = time.time() - p["t0"]
            if age > 20 and not p["enter_retry"]:
                def _poll_pane_allowed():
                    with collar._COLLAR_LOCK:
                        orig_ids = list(p.get("msg_ids") or [])
                        was_sterile = bool(p.get("sterile_solo"))
                        if orig_ids:
                            ph = ",".join("?" * len(orig_ids))
                            cur_ms = self.s.q(f"SELECT * FROM messages WHERE id IN ({ph})", orig_ids)
                            ok = (
                                len(cur_ms) == len(orig_ids)
                                and all(cm["state"] == "delivering" and cm.get("turn_id") == turn for cm in cur_ms)
                            )
                        else:
                            cur_ms = self.s.q("SELECT * FROM messages WHERE turn_id=?", (turn,))
                            ok = bool(cur_ms) and all(cm["state"] == "delivering" for cm in cur_ms)
                        if ok:
                            for cm in cur_ms:
                                good, _err, now_sterile = self._row_inbound_detail(agent["id"], cm)
                                if not good or (now_sterile and (not was_sterile or len(cur_ms) > 1)):
                                    return False
                        return ok

                if _poll_pane_allowed():
                    try:
                        screen = subprocess.run(["tmux", "capture-pane", "-p", "-t", agent["pane"]],
                                                capture_output=True, text=True, timeout=5).stdout
                    except (subprocess.TimeoutExpired, OSError):
                        screen = ""
                    if p["line"][:40] in " ".join(screen.split()) and _poll_pane_allowed():
                        try:
                            subprocess.run(["tmux", "send-keys", "-t", agent["pane"], "Enter"], timeout=5)
                            self.s.event(agent["id"], "system", f"{turn}: text still in the composer, pressed Enter once",
                                         turn)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                p["enter_retry"] = True
            elif age > 90:
                self.s.x("UPDATE messages SET state='held', error=? WHERE turn_id=? AND state='delivering'",
                         ("not seen in the session transcript after 90 s; not re-typed (check the pane)", turn))
                self.s.event(agent["id"], "error", f"{turn} not confirmed; held, never re-typed", turn)
                pend.pop(turn)

    def _hold_queued(self, agent_id, why):
        self.s.x("UPDATE messages SET state='held', error=? WHERE to_agent=? AND state='queued'", (why, agent_id))

    def _transcript_for(self, agent):
        if not agent or not agent.get("session_id"):
            return None
        if agent["provider"] == "claude":
            return discovery.claude_transcript(agent["session_id"])
        return discovery.transcript_path(agent["provider"], agent["session_id"], agent.get("account"))

    def close_observed_turns(self, agent):
        """An observed agent went idle after a delivered pane message: record its reply."""
        rows = self.s.q("SELECT * FROM messages WHERE to_agent=? AND state='delivered'", (agent["id"],))
        if not rows:
            return
        path = self._transcript_for(agent)
        reply = discovery.last_assistant_text(path, agent["provider"]) if path else ""
        self.s.x("UPDATE messages SET state='done', finished_at=?, reply=COALESCE(reply, ?) WHERE to_agent=? "
                 "AND state='delivered'", (now(), reply[:20000], agent["id"]))
        by_turn = {}
        for r in rows:
            by_turn.setdefault(r["turn_id"], []).append(r)
        for msgs in by_turn.values():
            self.route_replies(agent, msgs, reply)
