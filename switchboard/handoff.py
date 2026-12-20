"""Account handoff: move a Claude agent to another account before its account runs out, and carry on without losing
anything when a limit hits mid-step anyway.

- Ahead of the limit: once any limit that applies to the agent's model (session, weekly, and Fable weekly for Fable)
  is at `at`% (default 100, draining every account gracefully to 0% left) on its account, the agent moves at its next turn boundary: as soon as it is idle, before
  Switchboard types the next message into it, and before a stopped agent is launched. The move is the account
  toggle: /exit, then `--resume` of the same session under the other account (both accounts share one transcript).
- At the limit: when the CLI stops on its usage-limit notice, the agent moves at once and is told to continue, so
  the interrupted step carries on. A manual toggle away from an agent stopped on that notice continues it too.
Accounts in `reserve` (none by default; your last-resort account) come last in the cascade: one is picked only
when no other account has room. A reading older than accounts.STALE_S is not trusted, except for a reserve
account: nobody spends on it while it idles (and its token lapses, so `plan` cannot re-read it), so its last reading
with the windows' resets applied is the truth; the move itself wakes the token and the readings.
Accounts in `parked` are never picked automatically (handoff, seats, memory calls); the owner can still put an
agent on one by hand.
"""
import json
import os
import time

from . import accounts, autoclear, discovery, transcript
from .store import epoch, iso_from_epoch
from .terminals import is_fable

PROVIDERS = ("claude", "antigravity")
DEFAULTS = {"enabled": True, "at": 100, "compact_at": 80_000, "reserve": [], "parked": []}
PROACTIVE_PER_TICK = 2  # stagger idle-boundary moves so a rollover doesn't relaunch 20 CLIs at once
COOLDOWN_S = 120  # an agent that just moved is left alone for this long
CARRY_EXCHANGES = 6  # last user/assistant messages kept in a compact account-switch carry-over
CARRY_CLIP = 1200
CONTINUE = ("[Switchboard: account {old} ran out ({why}) in the middle of your last step, so this same conversation "
            "now runs on account {new}. Nothing was lost. Pick up exactly where you stopped and carry on with the "
            "task; do not redo finished steps.]")
CONTINUE_FRESH = ("[Switchboard: account {old} ran out ({why}) in the middle of your last step, so Switchboard "
                  "moved you to a fresh session on account {new} with the handoff brief above (your last request, "
                  "recent commands/actions, and last reply). Pick up directly from your last action and carry on "
                  "with the task; do not redo already-completed steps.]")


def settings(store):
    cfg = dict(DEFAULTS)
    cfg.update(store.setting("handoff", {}) or {})
    return cfg


def _carry_key(aid):
    return f"switch_carry:{aid}"


def arm_carry(store, aid, text):
    """Store a one-time compact carry-over note to prepend to the next message delivered to aid."""
    store.set_setting(_carry_key(aid), text or None)


def take_carry(store, aid):
    """Consume and return the one-time compact carry-over prefix after a fresh-session account switch, or ''."""
    text = store.setting(_carry_key(aid))
    if not text:
        return ""
    store.set_setting(_carry_key(aid), None)
    return text + "\n\n"


def should_compact(store, agent, old_acct=None, new_acct=None):
    """True when switching accounts should start a fresh session with a carry-over brief instead of resuming.
    Antigravity accounts keep separate ANTIGRAVITY_HOME databases on disk, so a cross-account switch ALWAYS starts
    a fresh session and MUST receive the structured handoff brief regardless of context token count."""
    if not agent or not agent.get("session_id"):
        return False
    prov = agent.get("provider")
    if prov not in ("claude", "codex", "antigravity", "hermes"):
        return False
    if prov == "antigravity" and old_acct and new_acct and old_acct != new_acct:
        return True
    cfg = settings(store)
    lim = int(cfg.get("compact_at") or 0)
    if lim <= 0:
        return False
    return (agent.get("context_tokens") or 0) >= lim


def compact_carry(store, agent, old_acct, new_acct, old_sid, outline=None, screen_tail=None):
    """Zero-LLM-cost structured carry-over brief preserving the last request, recent commands/actions (with
    last tool results), full last reply, active jobs/work/notes, and on-screen tail across account swaps."""
    aid = agent["id"]
    prov = agent.get("provider")
    ctx = (agent.get("context_tokens") or 0) // 1000
    path = discovery.transcript_path(prov, old_sid, old_acct) if old_sid else None
    why_fresh = (
        f"Started a fresh session on {new_acct} (Antigravity stores conversations per-account)."
        if prov == "antigravity"
        else f"Started a fresh session on {new_acct} instead of cold-caching {ctx}k tokens."
    )
    lines = [
        f"[Switchboard account handoff: switched {old_acct} -> {new_acct} with context at {ctx}k tokens. {why_fresh}",
    ]
    rehyd = autoclear.rehydrate_block(store, agent, max_tokens=900)
    if rehyd:
        lines.append(rehyd)
    if outline:
        lines.append(f"Previous session outlined as conversation #{outline}: `sb memory {outline}` "
                     f"(`sb memory {outline} --at <m>` for full messages).")
    if path:
        lines.append(f"Full previous transcript on disk: {path}")
    jobs = store.q("SELECT id, name, state, host FROM jobs WHERE agent=? AND state IN ('running','queued') "
                   "ORDER BY created_at DESC LIMIT 10", (aid,))
    if jobs:
        lines.append("Active jobs: " + "; ".join(f"{j['id']} ({j['name']}, {j['state']} on {j['host'] or 'queue'})"
                                                 for j in jobs))
    work = store.q("SELECT id, status, title FROM work WHERE agent=? AND status IN ('doing','blocked') "
                   "ORDER BY id DESC LIMIT 10", (aid,))
    if work:
        lines.append("Open work items: " + "; ".join(f"#{w['id']} [{w['status']}] {w['title'][:100]}" for w in work))
    proj = agent.get("project")
    if proj:
        try:
            from . import queues
            qsum = queues.brief_summary(store, proj)
            if qsum:
                lines.append(qsum)
        except Exception:
            pass
        notes = store.q("SELECT id, agent, text FROM notes WHERE project=? ORDER BY id DESC LIMIT 4", (proj,))
        if notes:
            lines.append("Recent project notes:\n" + "\n".join(
                f"  [n{n['id']} {n['agent']}] {' '.join((n['text'] or '').split())[:220]}" for n in reversed(notes)
            ))

    used_structured = False
    if path and prov == "antigravity":
        try:
            from . import antigravity
            ht = antigravity.handoff_tail(path, max_actions=10, max_prior=4)
            if ht["prior"]:
                lines.append("Earlier exchanges before switch:\n" + "\n".join(
                    f"  [{e['role']}] {e['text']}" for e in ht["prior"]
                ))
            if ht["last_user"]:
                lines.append("Last request / active task:\n" + ht["last_user"])
            if ht["actions"]:
                act_lines = []
                n_act = len(ht["actions"])
                for idx, a in enumerate(ht["actions"]):
                    line = f"  {idx + 1}. {a['tool']}: {a['detail']}" if a["detail"] else f"  {idx + 1}. {a['tool']}"
                    # Include tool result for the most recent 3 actions so the agent sees exact exit codes/paths
                    if a.get("result") and idx >= n_act - 3:
                        line += f"\n     -> {a['result']}"
                    act_lines.append(line)
                lines.append("Last commands / actions taken before switch (oldest -> newest):\n" + "\n".join(act_lines))
            if ht["last_assistant"]:
                lines.append("Last reply before switch:\n" + ht["last_assistant"])
            used_structured = bool(ht["last_user"] or ht["last_assistant"] or ht["actions"])
        except Exception:
            used_structured = False

    if path and not used_structured:
        tail, tools = [], []
        try:
            for e in transcript.read_chat(path, prov, limit=24)["entries"]:
                txt = (e.get("text") or "").strip()
                if not txt:
                    continue
                if e["role"] == "tool":
                    tools.append(" ".join(txt.split())[:260])
                elif e["role"] in ("user", "assistant"):
                    tail.append((e["role"], txt))
        except Exception:
            pass
        if tools:
            lines.append("Last commands / actions before switch:\n" + "\n".join(f"  - {t}" for t in tools[-8:]))
        if tail:
            shown = tail[-CARRY_EXCHANGES:]
            fmt = []
            for idx, (r, txt) in enumerate(shown):
                clip = 2400 if idx >= len(shown) - 2 else CARRY_CLIP
                body = txt[:clip] if idx >= len(shown) - 2 else " ".join(txt.split())[:clip]
                fmt.append(f"  [{r}] {body}")
            lines.append("Last exchanges before switch:\n" + "\n".join(fmt))

    if screen_tail:
        st_lines = [l.rstrip() for l in str(screen_tail).splitlines() if l.strip()][-12:]
        if st_lines:
            lines.append("Last terminal screen tail before switch:\n" + "\n".join("  " + l[:240] for l in st_lines))

    lines.append("Pick up seamlessly from your last action above. Do not redo completed steps or re-ask answered "
                 "questions; use `sb memory` or the transcript path above only if you need older details.]")
    return "\n".join(lines)


def prepare_compact_switch(hub_or_terms, agent, old_acct, new_acct, screen_tail=None):
    """If switching accounts starts a fresh session (all cross-account Antigravity swaps, or any provider >= compact_at),
    archive the old session to project memory, arm a structured carry-over brief with last actions & tail, and reset
    session_id + context_tokens. Returns True when compacted, False when the caller should resume the existing session."""
    store = hub_or_terms.s
    if not should_compact(store, agent, old_acct=old_acct, new_acct=new_acct):
        return False
    aid = agent["id"]
    old_sid = agent.get("session_id")
    old_ctx = agent.get("context_tokens") or 0
    outline = None
    try:
        from . import memory
        outline = memory.session_ended(hub_or_terms, agent, old_sid,
                                       f"switched account {old_acct} -> {new_acct} at {old_ctx // 1000}k")
    except Exception:
        outline = None
    carry = compact_carry(store, agent, old_acct, new_acct, old_sid, outline=outline, screen_tail=screen_tail)
    arm_carry(store, aid, carry)
    store.set_agent(aid, session_id=None, context_tokens=0)
    store.event(aid, "system", f"account {old_acct} -> {new_acct}: fresh session with full action/tail handoff "
                               f"(previous context {old_ctx // 1000}k tokens)")
    return True


def used(acct, model):
    """Highest % used among the limits that apply to this model on one account (from accounts.usage())."""
    return max((l["used"] or 0 for l in (acct or {}).get("limits") or []
                if not (l["key"] or "").startswith("other_") and (l["key"] != "fable" or is_fable(model))),
               default=0)


def active_used(acct, model=None, now=None):
    """Highest % used among currently active (unexpired) applicable limits on one account."""
    now_s = time.time() if now is None else now
    best = 0.0
    for l in (acct or {}).get("limits") or []:
        k = l.get("key") or ""
        if k.startswith("other_"):
            continue
        if k == "fable" and not is_fable(model):
            continue
        resets = l.get("resets")
        if resets and epoch(resets) <= now_s:
            continue
        val = l.get("used")
        if val is not None and float(val) > best:
            best = float(val)
    return best


def trusted(acct, reserve=False):
    return bool(acct) and bool(acct.get("read_at")) and (reserve or not acct.get("stale")) and not acct.get("error")


def all_base_exhausted(store, provider, use=None, *, model=None, now=None):
    """Return (True, []) iff every non-parked trusted account of `provider` has 0% base tokens left (>=100% used).
    Fails closed (False, ...) if ANY non-parked account has >0% (even 0.1%) base tokens left or if no trusted usage exists."""
    cfg = settings(store) if store is not None else dict(DEFAULTS)
    parked = set(cfg.get("parked") or ())
    reserve = set(cfg.get("reserve") or ())
    now_s = time.time() if now is None else now
    with_room = []
    trusted_count = 0
    for a in discovery.accounts():
        if a["kind"] != provider:
            continue
        n = a["name"]
        if n in parked:
            continue
        u = (use or {}).get(n)
        res = n in reserve
        if trusted(u, res):
            trusted_count += 1
            if active_used(u, model=model, now=now_s) < 100.0:
                with_room.append(n)
    if with_room:
        return False, with_room
    if trusted_count == 0:
        return False, []
    return True, []


def extra_usage_effective(store, agent, use=None, *, now=None):
    """Single source of truth for Antigravity extra usage (useG1Credits):
    Active iff lightning-bolt toggle is ON, Credit Guard does not block this agent, AND zero non-parked
    Antigravity accounts have even >0% (0.1%) base tokens remaining (failover first, credits strictly last)."""
    if not agent or agent.get("provider") != "antigravity":
        return False, "not_antigravity"
    if not bool(agent.get("use_credits")):
        return False, "toggle_off"
    if store is not None:
        from . import autopilot
        if autopilot.credit_blocked(store, agent):
            return False, "credit_guard"
    if use is None:
        return False, "usage_unknown"
    all_out, with_room = all_base_exhausted(store, "antigravity", use=use, model=agent.get("model"), now=now)
    if not all_out:
        if with_room:
            return False, "base_tokens_remaining:" + ",".join(with_room)
        return False, "usage_unknown"
    return True, "all_base_exhausted"


def running_use_credits(term):
    """Inspect a live Antigravity terminal's argv --settings to see if useG1Credits is enabled on the running CLI."""
    if not term or not term.alive or not isinstance(getattr(term, "state", None), dict):
        return None
    argv = term.state.get("argv") or []
    try:
        idx = argv.index("--settings")
        return bool(json.loads(argv[idx + 1]).get("useG1Credits"))
    except (ValueError, IndexError, TypeError):
        return None


def best_credit_account(store, agent, use, cfg):
    """When all non-parked accounts have 0% base tokens left, pick a non-parked same-provider account with
    credits.remaining > 0 (preferring non-reserve before reserve, highest credit balance first)."""
    parked = set(cfg.get("parked") or ())
    reserve = set(cfg.get("reserve") or ())
    room, last = [], []
    for a in discovery.accounts():
        n = a["name"]
        if a["kind"] != agent["provider"] or n in parked:
            continue
        u = (use or {}).get(n) or {}
        cred = u.get("credits") if isinstance(u, dict) else None
        rem = int(cred.get("remaining") or 0) if isinstance(cred, dict) else 0
        if rem > 0:
            (last if n in reserve else room).append((-rem, n))
    pick = room or last
    return min(pick)[1] if pick else None


def best_account(store, agent, use, cfg):
    """The same-provider account with the most room for this agent's model, or None. Reserve accounts are tried
    only when no other account has room, and then the one with the most room among them."""
    room, last = [], []
    for a in discovery.accounts():
        n = a["name"]
        if a["kind"] != agent["provider"] or n == agent["account"] or n in cfg.get("parked", ()):
            continue
        u, res = use.get(n), n in cfg["reserve"]
        if trusted(u, res) and active_used(u, agent.get("model")) < cfg["at"]:
            (last if res else room).append((active_used(u, agent.get("model")), n))
    pick = room or last
    return min(pick)[1] if pick else None


def why_move(store, agent, use, cfg):
    """(reason, target account) when this agent should leave its account now, else None."""
    if not cfg["enabled"] or agent["provider"] not in PROVIDERS:
        return None
    u = use.get(agent["account"])
    if not trusted(u):
        return None
    pct = active_used(u, agent.get("model"))
    if pct < cfg["at"]:
        return None
    to = best_account(store, agent, use, cfg)
    return (f"{agent['account']} at {int(pct) if pct == int(pct) else pct}%", to) if to else None


class Handoff:
    def __init__(self, hub):
        self.hub = hub
        self.moved_at = {}  # aid -> time of the last automatic move
        self.seen = {}  # aid -> (transcript mtime, limit hit or None)
        self._use = (0.0, {})

    def usage(self):
        t, u = self._use
        if time.time() - t > 10:
            u = accounts.usage()
            self._use = (time.time(), u)
        return u

    def cached_usage(self):
        """Return the last cached account usage map immediately without ever running a subprocess."""
        return self._use[1]

    def set_usage(self, u):
        self._use = (time.time(), u or {})

    def cooling(self, aid):
        return time.time() - self.moved_at.get(aid, 0) < COOLDOWN_S

    def move(self, agent, to, why, hit=None):
        aid = agent["id"]
        self.moved_at[aid] = time.time()
        old = agent["account"]
        self.hub.s.event(aid, "system", f"handoff: {why}; moving to {to}" + (" and continuing" if hit else ""))
        self.hub.t.switch_account(aid, to, confirm=True)
        self.hub.notify(aid, f"moved {old} → {to} ({why})" + ("; told to continue its step" if hit else ""),
                        kind="handoff", level="info", idem=f"handoff:{aid}:{int(time.time())}")

    # ---------- hooks called by Terminals ----------
    def before_launch(self, agent):
        """The account a stopped agent should start on: failover to any base-token account first; only when all
        non-parked accounts are at 0% base and extra usage is armed, pick an account with credits if current has 0."""
        cfg = settings(self.hub.s)
        use = self.usage()
        r = why_move(self.hub.s, agent, use, cfg)
        if r:
            self.hub.s.event(agent["id"], "system", f"handoff: {r[0]}; starting on {r[1]} instead")
            prepare_compact_switch(self.hub, agent, agent["account"], r[1])
            return r[1]
        if agent.get("provider") == "antigravity" and cfg.get("enabled"):
            cred_eff, _ = extra_usage_effective(self.hub.s, agent, use=use)
            if cred_eff:
                cur_u = (use or {}).get(agent["account"]) or {}
                cur_rem = int((cur_u.get("credits") or {}).get("remaining") or 0)
                if cur_rem <= 0:
                    cred_to = best_credit_account(self.hub.s, agent, use, cfg)
                    if cred_to and cred_to != agent["account"]:
                        self.hub.s.event(agent["id"], "system",
                                         f"handoff: all base quota at 0% and {agent['account']} has 0 credits; "
                                         f"starting on {cred_to} for extra usage credits")
                        prepare_compact_switch(self.hub, agent, agent["account"], cred_to)
                        return cred_to
        return agent["account"]

    def before_deliver(self, agent):
        """True when the agent is moving to another account first (the message waits for the relaunch)."""
        if self.cooling(agent["id"]):
            return False
        r = why_move(self.hub.s, agent, self.usage(), settings(self.hub.s))
        if not r:
            return False
        self.move(agent, r[1], r[0])
        return True

    def after_switch(self, aid, old, new, hit, compacted=False):
        """Every relaunch on another account (automatic or the owner's toggle): if the agent had stopped on a limit
        notice or was interrupted mid-turn, tell it to carry on, exactly once per notice."""
        if not hit:
            return
        why = {"seven_day": "weekly limit", "five_hour": "session limit", "quota": "quota limit",
               "interrupted": "account switch mid-turn",
               "model_requires_usage_credits": "model usage credits"}.get(hit["kind"], hit["kind"] or "usage limit")
        tmpl = CONTINUE_FRESH if compacted else CONTINUE
        self.hub.s.enqueue(aid, tmpl.format(old=old, new=new, why=why), frm="owner",
                           idem=f"continue:{aid}:{hit['uuid']}")

    # ---------- loop ----------
    def tick(self):
        use = self.usage()  # keep cached_usage() warm for all providers (including Codex) on the background thread
        cfg = settings(self.hub.s)
        if not cfg["enabled"]:
            return
        proactive = 0
        for a in self.hub.s.agents():
            aid = a["id"]
            if a["provider"] not in PROVIDERS or a["mode"] != "terminal" or not self.hub.t.running(aid) \
                    or aid in self.hub.t.switching or self.cooling(aid):
                continue
            use = use or self.usage()
            t = self.hub.t.term(aid)
            hit = self.limit_hit(a, t)
            if hit:
                to = best_account(self.hub.s, a, use, cfg)
                if to:
                    self.move(a, to, f"{a['account']} hit its limit: {hit['text'][:80]}", hit)
                elif a["provider"] == "antigravity":
                    cred_eff, _ = extra_usage_effective(self.hub.s, a, use=use)
                    cur_u = (use or {}).get(a["account"]) or {}
                    cur_rem = int((cur_u.get("credits") or {}).get("remaining") or 0)
                    if cred_eff and cur_rem > 0 and running_use_credits(t) is False:
                        self.moved_at[aid] = time.time()
                        self.hub.s.event(aid, "system",
                                         f"handoff: all non-parked accounts at 0% base; relaunching on {a['account']} "
                                         f"with extra usage credits active")
                        self.hub.t.relaunch(aid, {}, confirm=True)
                        self.after_switch(aid, a["account"], a["account"], hit, compacted=False)
                        self.hub.notify(aid, f"all base quota at 0%: activated extra usage credits on {a['account']}",
                                        kind="handoff", level="info", idem=f"handoff-cred:{aid}:{hit['uuid']}")
                    elif cred_eff and cur_rem <= 0:
                        cred_to = best_credit_account(self.hub.s, a, use, cfg)
                        if cred_to and cred_to != a["account"]:
                            self.move(a, cred_to, f"all base quota at 0% & {a['account']} has 0 credits", hit)
                        else:
                            self.hub.notify(aid, f"stopped on {a['account']}'s limit and no other account has room "
                                            f"(reserve {', '.join(cfg['reserve']) or 'none'} included): switch by hand",
                                            kind="handoff", idem=f"handoff-none:{aid}:{hit['uuid']}")
                    else:
                        self.hub.notify(aid, f"stopped on {a['account']}'s limit and no other account has room "
                                        f"(reserve {', '.join(cfg['reserve']) or 'none'} included): switch by hand",
                                        kind="handoff", idem=f"handoff-none:{aid}:{hit['uuid']}")
                else:
                    self.hub.notify(aid, f"stopped on {a['account']}'s limit and no other account has room "
                                    f"(reserve {', '.join(cfg['reserve']) or 'none'} included): switch by hand",
                                    kind="handoff", idem=f"handoff-none:{aid}:{hit['uuid']}")
                continue
            # If an Antigravity CLI is running with useG1Credits=true but base quota is now available on ANY
            # non-parked account, disarm extra usage immediately at idle (failover first, credits strictly last).
            if a["provider"] == "antigravity" and proactive < PROACTIVE_PER_TICK and running_use_credits(t) is True \
                    and not self.hub.t.busy(aid) and self.hub.t.status(a)["state"] == "idle":
                cred_eff, cred_why = extra_usage_effective(self.hub.s, a, use=use)
                if not cred_eff and cred_why.startswith("base_tokens_remaining:"):
                    to = best_account(self.hub.s, a, use, cfg)
                    if to and active_used((use or {}).get(a["account"]), a.get("model")) >= cfg["at"]:
                        self.move(a, to, f"base tokens available on {to}; leaving extra usage credits")
                    else:
                        self.moved_at[aid] = time.time()
                        self.hub.s.event(aid, "system",
                                         f"handoff: {cred_why}; relaunching with useG1Credits=false")
                        self.hub.t.relaunch(aid, {}, confirm=True)
                    proactive += 1
                    continue
            # Lazy handoff: never tear down & cold-cache dormant idle agents with no queued work;
            # before_deliver/before_launch/limit_hit move agents only when they actually need to run.
            if proactive < PROACTIVE_PER_TICK and not self.hub.t.busy(aid) and self.hub.t.status(a)["state"] == "idle" \
                    and self.hub.s.one("SELECT 1 n FROM messages WHERE to_agent=? AND state='queued'", (aid,)):
                r = why_move(self.hub.s, a, use, cfg)
                if r:
                    self.move(a, r[1], r[0])
                    proactive += 1

    def limit_hit(self, agent, term):
        """A limit notice written by this CLI process (not one left over from before it started)."""
        if agent["provider"] == "antigravity":
            if not term or not term.alive:
                return None
            ready, busy, comp = term.view()
            if not ready or busy or comp:
                return None
            from . import exhausted, stuck
            turn = stuck.last_turn(term.text())
            tail = "\n".join([l for l in turn.splitlines() if l.strip()][-5:])
            m = stuck.ERROR.search(tail)
            if m and m.group(2) == "429":
                return {"kind": "quota", "text": m.group(1)[:200], "uuid": f"agy429-{int(term.last_output or 0)}",
                        "ts": iso_from_epoch(term.last_output or time.time())}
            qm = exhausted.AGY_QUOTA_RE.search(tail)
            if qm:
                return {"kind": "quota", "text": qm.group(1).strip()[:200], "uuid": f"agy429-{int(term.last_output or 0)}",
                        "ts": iso_from_epoch(term.last_output or time.time())}
            return None
        path = discovery.claude_transcript(agent["session_id"]) if agent.get("session_id") else None
        if not path:
            return None
        try:
            mt = os.path.getmtime(path)
        except OSError:
            return None
        seen = self.seen.get(agent["id"])
        if seen and seen[0] == mt:
            hit = seen[1]
        else:
            hit = transcript.limit_hit(path)
            self.seen[agent["id"]] = (mt, hit)
        started = (term.state.get("started_at") if term else 0) or 0
        return hit if hit and epoch(hit["ts"]) >= started - 2 else None


def turn_account(hub, agent):
    """Account for a headless turn (the Switchboard chat): its own unless that one is out."""
    r = why_move(hub.s, agent, accounts.usage(), settings(hub.s))
    if r:
        hub.s.set_agent(agent["id"], account=r[1])
        hub.s.event(agent["id"], "system", f"handoff: {r[0]}; this turn runs on {r[1]}")
        return r[1]
    return agent["account"]

