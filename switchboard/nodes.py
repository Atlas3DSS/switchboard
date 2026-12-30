"""Every project has the same 3-floor default agent template (owner, 2026-12-30), so spinning up or picking a project
back up costs no relearning:

  lead      PM (Top Floor)       Neon   (antigravity / gemini-4-neon-xhigh)    owner & cross-project lead, routing, priorities
  middle    Fat Middle (Carbon)  Carbon (antigravity / gemini-4-carbon-high)   high-throughput builder, experiments, integration
  basement  Basement (Astra)     Astra  (codex / gpt-6.3-astra)                deep architecture, systems engineering, S=0 audits
  wiki      Live Wiki            no model                                      a page kept by the hub: last deliverable, goals, sessions

A node is a seat, not a process: a project that is idle holds its seats and runs nothing. Each model seat names an
account type and model the owner can swap (antigravity, codex, deepseek, hermes). A seat is filled by an agent of the
project: the one the owner put there, else the best fit among the project's agents. An agent active in the last
INHERIT_HOURS keeps its session when the seat is picked up; an older or empty seat starts clean, from brief(): the
role, and what the wiki says about the project.

The wiki is a page, agent-first in flow, form and structure: dense, facts first, the same shape for every project,
so a program (the owner's front end) can route a question through it and a person can still read it.

Seats are read and recorded here; an agent is only started, cleared or retired by pickup(), provision_defaults(),
standardize(), and fold(), which the owner triggers.
"""
import json
import time

from . import accounts, collar, discovery, fleet, handoff, helpers, memory, provider_ban
from .store import epoch

INHERIT_HOURS = 38
SETTING = "nodes"
ROLES = {
    "lead": {
        "title": "PM (Top Floor)",
        "provider": "antigravity",
        "model": "gemini-4-neon-xhigh",
        "slug": "pm",
        "job": (
            "You are the PM (Top Floor) and project Lead — the one the owner and every agent outside this project "
            "talk to. Keep the project's goals, priorities, and next step true; delegate structured implementation "
            "and integration to Fat Middle (Carbon) and deep architecture, hard systems engineering, or S=0 audits "
            "to Basement (Astra); report concisely with verified receipts."
        ),
    },
    "middle": {
        "title": "Fat Middle (Carbon)",
        "provider": "antigravity",
        "model": "gemini-4-carbon-high",
        "slug": "middle",
        "job": (
            "You are the Fat Middle of this project — the high-throughput builder, experimenter, and integrator "
            "between PM (Top Floor) and Basement (Astra). Carry out well-scoped implementation and verification "
            "end to end; escalate deep foundational or systems-level problems to Basement (Astra) and report "
            "verified results back to PM (Top Floor)."
        ),
    },
    "basement": {
        "title": "Basement (Astra)",
        "provider": "codex",
        "model": "gpt-6.3-astra",
        "slug": "basement",
        "job": (
            "You are the Basement of this project — deep systems architecture, hard engineering, formal "
            "verification, and S=0 falsification. Tackle the hardest problems, audit critical invariants, and "
            "hand crisp specifications and verified artifacts back to PM (Top Floor) and Fat Middle."
        ),
    },
}
SEATS = tuple(ROLES)
ROLE_ALIASES = {
    "pm": "lead",
    "top_floor": "lead",
    "top-floor": "lead",
    "topfloor": "lead",
    "fat_middle": "middle",
    "fat-middle": "middle",
    "fatmiddle": "middle",
    "tasker": "middle",
    "architect": "basement",
    "janitor": "basement",
}
# A seat's provider is an account type. Each maps to the CLI that runs it and the model a seat gets when it lands
# there because its own type had no room (None: that CLI's own default). DeepSeek has no CLI of its own here: it
# runs in Hermes with a DeepSeek model.
PROVIDERS = {
    "antigravity": {"cli": "antigravity", "models": {"lead": "gemini-4-neon-xhigh",
                                                     "middle": "gemini-4-carbon-high",
                                                     "basement": "gemini-4-neon-high"}},
    "codex": {"cli": "codex", "models": {"lead": "gpt-6.3-astra",
                                         "middle": "gpt-6.2-sol",
                                         "basement": "gpt-6.3-astra"}},
    "deepseek": {"cli": "hermes", "models": {r: "deepseek/deepseek-v4-pro" for r in ROLES}},
    "hermes": {"cli": "hermes", "models": {}},
    "claude": {"cli": "claude", "models": {"lead": "claude-opus-5-5",
                                           "middle": "claude-sonnet-5-5",
                                           "basement": "claude-fable-5-2"}},
}
FALLBACK = ("antigravity", "codex", "deepseek", "hermes", "claude")  # setting "node_fallback" replaces this order
BRIEF_CAP = {"claude": 60000, "codex": 30000, "antigravity": 30000, "deepseek": 12000, "hermes": 8000}
RESERVE = "_reserve"  # in a project's stored seats: the agents kept outside them
ILLUSTRATOR = "_illustrator"  # in a project's stored seats: the agent the owner marked as its illustrator
MARKS = ("lead", "illustrator", "architect")  # what the owner can pin on an agent from its pane
DEFAULT_SETTING = "node_provider"  # the account type every seat starts on unless the owner set that seat's own


def default_provider(hub):
    """The account type a seat with no choice of its own starts on: the owner's setting (sb nodes --default-provider),
    else each seat's built-in one (Claude). One switch moves every project's new seats, dispatch included, to another
    provider; a seat the owner set by hand keeps its own."""
    v = hub.s.setting(DEFAULT_SETTING)
    return v if v in PROVIDERS else None


def set_default_provider(hub, provider):
    provider = (provider or "").strip()
    if provider and provider not in PROVIDERS:
        raise ValueError(f"{provider} is not an account type ({', '.join(PROVIDERS)})")
    if provider:
        provider_ban.check_provider(PROVIDERS[provider]["cli"], hub, action="nodes.set_default_provider")
    hub.s.set_setting(DEFAULT_SETTING, provider or None)
    return {"default_provider": default_provider(hub)}


def norm_role(role):
    """Map canonical seat names and legacy/friendly aliases (`pm`, `fat-middle`, `architect`, `tasker`) to SEATS."""
    key = (role or "").strip().lower()
    if key in ROLES:
        return key
    if key in ROLE_ALIASES:
        return ROLE_ALIASES[key]
    raise ValueError(f"{role} is not a seat ({', '.join(SEATS)})")


def seat_title(role, model):
    """A seat's display title reflects its floor and running model (PM (Top Floor) · Neon, Fat Middle (Carbon), Basement (Astra))."""
    role = norm_role(role)
    word = _model_word(model)
    if role == "lead":
        return f"PM (Top Floor) · {word}" if word else "PM (Top Floor)"
    if role == "middle":
        return f"Fat Middle ({word})" if word else "Fat Middle"
    if role == "basement":
        return f"Basement ({word})" if word else "Basement"
    return ROLES[role]["title"]


def seat_default(hub, role):
    """(provider, model) a seat starts on when the owner chose nothing for it."""
    role = norm_role(role)
    d, base = ROLES[role], default_provider(hub)
    if base and base != d["provider"] and PROVIDERS[base]["models"].get(role):
        return base, PROVIDERS[base]["models"][role]
    return d["provider"], d["model"]


def deepseek_key():
    """DeepSeek comes through Hermes, from OpenRouter or DeepSeek's own API (owner, 2026-11-10): is a key there?"""
    import os
    names = ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY")
    if any(os.environ.get(n) for n in names):
        return True
    try:
        from . import hermes
        text = open(os.path.join(hermes.home(), ".env")).read()
    except OSError:
        return False
    return any(line.split("=", 1)[0].strip() in names and line.split("=", 1)[1].strip()
               for line in text.splitlines() if "=" in line and not line.lstrip().startswith("#"))


def pick_account(hub, provider, model, use=None):
    """The account of this type with the most room for the model, or None when every one is at its limit. Reserve
    accounts come last, as in handoff. An account type with no limits to read (Hermes) always has room."""
    cli = PROVIDERS[provider]["cli"]
    if provider_ban.is_banned(cli, hub):
        return None
    if provider == "deepseek" and not deepseek_key():
        return None
    use = use if use is not None else accounts.usage()
    cfg = handoff.settings(hub.s)
    room, last = [], []
    for a in discovery.accounts():
        if a["kind"] != cli or a["name"] in cfg.get("parked", ()):
            continue
        u, res = use.get(a["name"]), a["name"] in cfg["reserve"]
        if (u or {}).get("error"):
            continue  # its reading failed (a login that no longer works, a lapsed subscription): never "has room"
        if not (u or {}).get("limits"):
            room.append((0, a["name"]))
        elif handoff.trusted(u, res) and handoff.used(u, model) < cfg["at"]:
            (last if res else room).append((handoff.used(u, model), a["name"]))
    pick = room or last
    return min(pick)[1] if pick else None


def place(hub, role, provider, model, use=None):
    """(provider, model, account) for a seat that starts: its own type if an account there has room, else the next
    type in the fallback order, with that type's model for the role."""
    role = norm_role(role)
    order = [provider] + [p for p in (hub.s.setting("node_fallback") or FALLBACK) if p != provider and p in PROVIDERS]
    for i, prov in enumerate(order):
        m = model if i == 0 else PROVIDERS[prov]["models"].get(role)
        acct = pick_account(hub, prov, m, use)
        if acct:
            return prov, m, acct
    return None, None, None


def _stored(hub, pid):
    return ((hub.s.setting(SETTING, {}) or {}).get(pid)) or {}


def reserved(hub, pid):
    return set(_stored(hub, pid).get(RESERVE) or ())


def _usable(a):
    return not a.get("gone") and a["provider"] != "shell" and a.get("role") not in ("desk", "helper") \
        and a.get("mode") != "observed" and not a.get("ghost")


def _seat_cfg(stored, role):
    """Read stored config for `role`, falling back to legacy keys (`architect` -> `basement`, `tasker` -> `middle`)."""
    if isinstance(stored.get(role), dict):
        return stored[role]
    legacy = {"basement": ("architect", "janitor"), "middle": ("tasker",)}.get(role, ())
    for k in legacy:
        if isinstance(stored.get(k), dict):
            return stored[k]
    return {}


def seats(hub, pid, now=None, agents=None, stored_all=None, proj=None, def_prov=...):
    """The 3 default floor seats of a project (PM Top Floor / Neon, Fat Middle / Carbon, Basement / Astra), each with
    who fills it and whether that session would be inherited."""
    now = now or time.time()
    stored = (stored_all.get(pid) or {}) if stored_all is not None else _stored(hub, pid)
    pool = agents if agents is not None else hub.s.agents()
    mine = {a["id"]: a for a in pool if a["project"] == pid and _usable(a)}
    recent = lambda a: (a.get("last_activity") or "", a.get("created_at") or "")
    taken, picked = set(), {}

    def kind(a):
        """Which floor seat an agent's model suits: lead (Neon/Orchestrator/Opus), middle (Carbon/Hydrogen/Sol/Terra/Sonnet/Haiku/Helium), basement (Astra/Fable/Mythos)."""
        m = (a.get("model") or "").lower()
        if "astra" in m or "fable" in m or "mythos" in m:
            return "basement"
        if "carbon" in m or "hydrogen" in m or "sol" in m or "terra" in m or "sonnet" in m or "haiku" in m or "helium" in m:
            return "middle"
        if "neon" in m or "orchestrator" in m or "opus" in m or "argon" in m:
            return "lead"
        if a.get("provider") == "codex":
            return "basement"
        return None  # model not recorded: no seat is guessed for it

    held_back = set(stored.get(RESERVE) or ())  # agents the owner keeps outside the seats (sb nodes --reserve)
    illus = stored.get(ILLUSTRATOR) if stored.get(ILLUSTRATOR) in mine else None  # no seat fills itself with it

    def give(role, aid, share=False):  # share: the owner's lead may also be pinned as basement/architect
        if aid in mine and (share or aid not in taken) and aid not in held_back and role not in picked:
            picked[role] = aid
            taken.add(aid)

    for role in SEATS:  # the owner's own choices first (incl. legacy architect/tasker stored keys)
        give(role, _seat_cfg(stored, role).get("agent"), share=role in ("lead", "basement"))
    p = proj if proj is not None else hub.s.project(pid)
    give("lead", (p or {}).get("lead"), share=True)  # the lead set on the project card
    for role, want in (("basement", "basement"), ("lead", "lead"), ("middle", "middle")):
        fit = [a for a in mine.values() if a["id"] not in taken and a["id"] not in held_back and a["id"] != illus
               and kind(a) == want]
        if fit:
            give(role, max(fit, key=recent)["id"])
    base_prov = default_provider(hub) if def_prov is ... else def_prov
    out = []
    for role in SEATS:
        d, cfg, a = ROLES[role], _seat_cfg(stored, role), mine.get(picked.get(role))
        idle_h = (now - epoch(a["last_activity"])) / 3600 if a and a.get("last_activity") else None
        state = "empty" if not a else "live" if idle_h is not None and idle_h <= INHERIT_HOURS else "stale"
        if base_prov and base_prov != d["provider"] and PROVIDERS[base_prov]["models"].get(role):
            dprov, dmodel = base_prov, PROVIDERS[base_prov]["models"][role]
        else:
            dprov, dmodel = d["provider"], d["model"]
        out.append({"role": role, "title": seat_title(role, cfg.get("model") or dmodel),
                    "provider": cfg.get("provider") or dprov,
                    "model": cfg.get("model") or dmodel, "default_model": dmodel,
                    "agent": a["id"] if a else None, "chosen": bool(a and cfg.get("agent") == a["id"]),
                    "running_model": a["model"] if a else None, "running_provider": a["provider"] if a else None,
                    "account": a["account"] if a else None, "session_id": a["session_id"] if a else None,
                    "last_activity": a["last_activity"] if a else None,
                    "idle_hours": round(idle_h, 1) if idle_h is not None else None, "state": state,
                    # live: the seat's session is picked up as it is; stale or empty: a clean start from brief()
                    "pickup": "inherit session" if state == "live" else "clean start"})
    extras = [{"agent": a["id"], "provider": a["provider"], "model": a["model"], "last_activity": a["last_activity"],
               "reserve": a["id"] in held_back, "illustrator": a["id"] == illus}
              for a in sorted(mine.values(), key=recent, reverse=True) if a["id"] not in taken]
    return {"project": pid, "seats": out, "extras": extras, "illustrator": illus, "inherit_hours": INHERIT_HOURS,
            "default_provider": base_prov}


def marks(hub, pid, st=None, lead=..., proj=None, stored_all=None):
    """Per agent, the marks the owner sees on its pane: lead (PM Top Floor), architect (Basement), and illustrator."""
    p = proj if proj is not None else hub.s.project(pid)
    if not p:
        return {}
    st = st or seats(hub, pid, proj=p, stored_all=stored_all)
    stored = (stored_all.get(pid) or {}) if stored_all is not None else _stored(hub, pid)
    out = {}
    lead = hub.lead_of(pid) if lead is ... else lead
    if lead:
        pinned = p.get("lead") == lead or _seat_cfg(stored, "lead").get("agent") == lead
        out.setdefault(lead, {})["lead"] = "on" if pinned else "auto"
    arch = next((x for x in st["seats"] if x["role"] == "basement" and x["agent"]), None)
    if arch:
        out.setdefault(arch["agent"], {})["architect"] = "on" if arch["chosen"] else "auto"
    if st.get("illustrator"):
        out.setdefault(st["illustrator"], {})["illustrator"] = "on"
    return out


def set_mark(hub, pid, role, agent, on=True):
    """The owner pins or unpins a mark on an agent. Lead -> PM (Top Floor) seat; Architect -> Basement seat;
    Illustrator -> outside the seats and preserved by fold."""
    if role not in MARKS:
        raise ValueError(f"{role} is not a mark ({', '.join(MARKS)})")
    p = hub.s.project(pid)
    if not p:
        raise LookupError(pid)
    a = hub.s.agent(agent or "")
    if not a or a["project"] != pid or not _usable(a):
        raise ValueError(f"{agent} is not an agent on {pid} that can be marked")
    every = hub.s.setting(SETTING, {}) or {}
    cur = dict(every.get(pid) or {})

    def unseat(r):
        if (cur.get(r) or {}).get("agent") == agent:
            cur[r] = {k: v for k, v in cur[r].items() if k != "agent"}
            if not cur[r]:
                cur.pop(r)

    target_seat = "basement" if role == "architect" else role
    if role == "illustrator":
        if on:
            cur[ILLUSTRATOR] = agent
        elif cur.get(ILLUSTRATOR) == agent:
            cur.pop(ILLUSTRATOR)
    elif on:
        for r in ("middle", "tasker", "janitor"):
            unseat(r)
        if role == "architect":
            unseat("architect")
        cur[target_seat] = {**(cur.get(target_seat) or {}), "agent": agent}
        if agent in (cur.get(RESERVE) or ()):  # a held-back agent cannot hold a seat
            cur[RESERVE] = [x for x in cur[RESERVE] if x != agent]
            if not cur[RESERVE]:
                cur.pop(RESERVE)
    else:
        unseat(target_seat)
        if role == "architect":
            unseat("architect")
    prev_lead = hub.lead_of(pid) if role == "lead" and hasattr(hub, "lead_of") else None
    if role == "lead":
        if on:
            hub.s.upsert_project({"id": pid, "lead": agent})
        elif p.get("lead") == agent:
            hub.s.upsert_project({"id": pid, "lead": ""})
    every[pid] = cur
    hub.s.set_setting(SETTING, {k: v for k, v in every.items() if v})
    new_lead = hub.lead_of(pid)
    if role == "lead" and new_lead != prev_lead and hasattr(hub, "t") and hasattr(hub.t, "running"):
        # Sync idle Claude/Codex terminals whose lead status changed so CLI write/sandbox flags stay aligned.
        for aid_sync in {x for x in (prev_lead, new_lead) if x}:
            ag = hub.s.agent(aid_sync)
            if ag and not ag.get("gone") and ag.get("provider") in ("claude", "codex") and ag.get("mode") == "terminal" and hub.t.running(aid_sync):
                try:
                    hub.t.relaunch(aid_sync, {}, confirm=False)
                except Exception:
                    pass
    return {"project": pid, "lead": new_lead, "marks": marks(hub, pid)}


def set_reserve(hub, pid, agent, on=True):
    """Keep an agent outside the seats (or let it back in): it stays on the project and can be written to by name,
    but no seat fills itself with it, so a message to the project never lands on it. For an agent the owner holds
    back for later."""
    if not hub.s.project(pid):
        raise LookupError(pid)
    a = hub.s.agent(agent or "")
    if not a or a["project"] != pid:
        raise ValueError(f"{agent} is not an agent on {pid}")
    every = hub.s.setting(SETTING, {}) or {}
    cur = dict(every.get(pid) or {})
    ids = [x for x in cur.get(RESERVE) or [] if x != agent] + ([agent] if on else [])
    for role in SEATS:  # a seat the owner had given it is taken back with it
        if on and (cur.get(role) or {}).get("agent") == agent:
            cur[role] = {k: v for k, v in cur[role].items() if k != "agent"}
            if not cur[role]:
                cur.pop(role)
    cur[RESERVE] = ids
    if not ids:
        cur.pop(RESERVE)
    every[pid] = cur
    hub.s.set_setting(SETTING, {p: v for p, v in every.items() if v})
    return seats(hub, pid)


def set_seat(hub, pid, role, b):
    """The owner's choice for one seat: model, provider, agent ('' clears the choice and the seat fills itself)."""
    role = norm_role(role)
    if not hub.s.project(pid):
        raise LookupError(pid)
    every = hub.s.setting(SETTING, {}) or {}
    cur = dict(_seat_cfg(every.get(pid) or {}, role))
    for k in ("model", "provider", "agent"):
        if k in b:
            v = (b[k] or "").strip()
            if k == "provider" and v and v not in PROVIDERS:
                raise ValueError(f"{v} is not an account type ({', '.join(PROVIDERS)})")
            if k == "agent" and v:
                a = hub.s.agent(v)
                if not a or a["project"] != pid or not _usable(a):
                    raise ValueError(f"{v} is not an agent on {pid} that can hold a seat")
            if v:
                cur[k] = v
            else:
                cur.pop(k, None)
    every.setdefault(pid, {})[role] = cur
    if role == "basement":
        every[pid].pop("architect", None)
        every[pid].pop("janitor", None)
    elif role == "middle":
        every[pid].pop("tasker", None)
    if not cur:
        every[pid].pop(role, None)
    hub.s.set_setting(SETTING, {p: v for p, v in every.items() if v})
    return seats(hub, pid)


def wiki(hub, pid, viewer=None, talk=True, *, viewer_verified=False):
    """The project's live wiki as data. talk=False leaves out the last exchange of each session (no transcript read)."""
    pid = hub.context_scope(viewer, pid, read=True)
    p = hub.s.project(pid)
    if not p:
        raise LookupError(pid)
    s = hub.s
    st = seats(hub, pid)
    role_of = {x["agent"]: x["role"] for x in st["seats"] if x["agent"]}
    if st["illustrator"]:
        role_of.setdefault(st["illustrator"], "illustrator")
    done = s.one("SELECT id, title, agent, done_at FROM work WHERE project=? AND status='done' AND done_at IS NOT NULL "
                 "ORDER BY done_at DESC LIMIT 1", (pid,))
    open_work = sorted(
        fleet.work_list(hub, project=pid, viewer=viewer, viewer_verified=viewer_verified)["items"],
        key=lambda w: (w["priority"], w["id"]),
    )
    mem = memory.view(hub, pid, viewer, n=5, viewer_verified=viewer_verified)
    sessions = []
    for a in hub.project_agents(pid):
        if a.get("gone"):
            continue
        red = collar.is_redacted(hub, a["id"], viewer, verified=viewer_verified)
        row = {"agent": a["id"], "seat": role_of.get(a["id"]), "provider": a["provider"], "account": a["account"],
               "model": a["model"], "session_id": a["session_id"], "state": hub.t.status(a)["state"],
               "last_activity": a["last_activity"]}
        if red:
            row["redacted"] = True
        if talk:
            if red:
                row["asked"], row["said"] = collar.REDACTED_MARKER, collar.REDACTED_MARKER
            else:
                from . import shared
                asked, said = shared.last_exchange(hub.transcript_of(a), a["provider"])
                row["asked"], row["said"] = (asked or "")[:400], (said or "")[:600]
        sessions.append(row)
    sessions.sort(key=lambda r: r["last_activity"] or "", reverse=True)
    lead = next((r for r in sessions if r["seat"] == "lead"), None)
    waiting_owner = []
    for d in s.decisions(pid, open_only=True):
        red_d = bool(d.get("agent")) and collar.is_redacted(hub, d.get("agent"), viewer, verified=viewer_verified)
        waiting_owner.append({
            "id": d["id"],
            "question": collar.REDACTED_MARKER if red_d else d["question"],
            "agent": d.get("agent"),
        })
    notes_out = []
    for n in reversed(s.q("SELECT * FROM notes WHERE project=? ORDER BY id DESC LIMIT 6", (pid,))):
        red_n = bool(n.get("agent")) and collar.is_redacted(hub, n.get("agent"), viewer, verified=viewer_verified)
        item = {"agent": n["agent"], "at": n["created_at"], "text": collar.REDACTED_MARKER if red_n else n["text"]}
        if red_n:
            item["redacted"] = True
        notes_out.append(item)
    return {
        "project": pid, "name": p["name"], "archived": bool(p.get("archived")), "paused": bool(p.get("paused")),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "goals": {"goal": p.get("goal") or "", "next_step": p.get("next_step") or "",
                  "status_note": p.get("status_note") or "",
                  "open_work": [{"id": w["id"], "title": w["title"], "priority": w["priority"], "status": w["status"],
                                 "agent": w["agent"], "updated_at": w["updated_at"]} for w in open_work[:20]],
                  "open_work_total": len(open_work),
                  "waiting_on_owner": waiting_owner},
        "last_deliverable": {"work": dict(done) if done else None,
                             "lead_said": {"agent": lead["agent"], "at": lead["last_activity"], "text": lead.get("said")}
                             if lead and lead.get("said") else None},
        "memory": {"text": mem["memory"], "updated_at": mem["updated_at"]},
        "nodes": st["seats"], "extras": st["extras"],
        "sessions": {"live": sessions,
                     "past": [{"n": e["id"], "agent": e["agent"], "model": e["model"], "done_at": e["done_at"],
                               "summary": e.get("summary") or e.get("last_ask")} for e in mem["sessions"]],
                     "past_total": mem["total"]},
        "notes": notes_out,
    }


def markdown(w):
    """The wiki as one dense page: facts first, no prose around them."""
    g, ld = w["goals"], w["last_deliverable"]
    L = [f"# {w['name']} ({w['project']})" + (" [archived]" if w["archived"] else "") + (" [paused]" if w["paused"] else ""),
         f"as of {w['at']}", "", "## Goals", f"- goal: {g['goal'] or '-'}", f"- next step: {g['next_step'] or '-'}"]
    if g["status_note"]:
        L.append(f"- status: {g['status_note']}")
    for d in g["waiting_on_owner"]:
        L.append(f"- WAITING ON OWNER ({d['id']}, {d.get('agent') or '-'}): {d['question']}")
    L += ["", "## Last deliverable"]
    if ld["work"]:
        L.append(f"- work #{ld['work']['id']} done {ld['work']['done_at']} by {ld['work']['agent'] or '-'}: {ld['work']['title']}")
    if ld["lead_said"]:
        L.append(f"- lead {ld['lead_said']['agent']} last said ({ld['lead_said']['at']}): {ld['lead_said']['text']}")
    if not ld["work"] and not ld["lead_said"]:
        L.append("- none recorded")
    L += ["", "## Nodes"]
    for n in w["nodes"]:
        who = f"{n['agent']} ({n['running_provider']}/{n['account']}, {n['running_model']}, idle {n['idle_hours']} h)" \
            if n["agent"] else "nobody"
        L.append(f"- {n['title']} [{n['provider']} {n['model']}]: {who}; {n['state']}, {n['pickup']}")
    L.append("- Live Wiki: this page, kept by Switchboard")
    if w["extras"]:
        L.append("- outside the seats: " + ", ".join(f"{x['agent']} ({x['model']})" for x in w["extras"]))
    L += ["", f"## Open work ({g['open_work_total']})"]
    L += [f"- #{x['id']} P{x['priority']} {x['status']} [{x['agent'] or 'unowned'}] {x['title']}" for x in g["open_work"]] or ["- none"]
    L += ["", "## Sessions"]
    for r in w["sessions"]["live"]:
        L.append(f"- {r['agent']} [{r['seat'] or 'no seat'}] {r['provider']}/{r['account']} {r['model']} {r['state']} "
                 f"last {r['last_activity']} session {r['session_id'] or '-'}")
        if r.get("asked"):
            L.append(f"  - asked: {' '.join(r['asked'].split())}")
        if r.get("said"):
            L.append(f"  - said: {' '.join(r['said'].split())}")
    for e in w["sessions"]["past"]:
        L.append(f"- past #{e['n']} {e['agent']} ({e['model']}) ended {e['done_at']}: {' '.join((e['summary'] or '').split())[:200]}")
    if w["memory"]["text"]:
        L += ["", f"## Memory (updated {w['memory']['updated_at']})", w["memory"]["text"].strip()]
    if w["notes"]:
        L += ["", "## Notes"] + [f"- {n['at']} {n['agent']}: {' '.join(n['text'].split())}" for n in w["notes"]]
    return "\n".join(L) + "\n"


def brief(hub, pid, role, viewer=None, provider=None, *, viewer_verified=False):
    """What a seat that starts clean is told: its role, then the project as the wiki has it."""
    role = norm_role(role)
    d = ROLES[role]
    w = wiki(hub, pid, viewer, viewer_verified=viewer_verified)
    provider = provider or next(n["provider"] for n in w["nodes"] if n["role"] == role)
    title = {n["role"]: n["title"] for n in w["nodes"]}
    others = "; ".join(f"{title.get(r, ROLES[r]['title'])} = "
                       f"{next((n['agent'] for n in w['nodes'] if n['role'] == r), None) or 'empty'}"
                       for r in SEATS if r != role)
    who = f"You are the {title.get(role, d['title'])} of project {w['name']} ({pid}) in the owner's Switchboard."
    more = "`sb wiki` prints the project's live wiki again; `sb memory` and `sb context` go deeper."
    if provider in ("deepseek", "hermes"):
        w = dict(w, memory={"text": "", "updated_at": None}, notes=[], extras=[],
                 goals=dict(w["goals"], open_work=w["goals"]["open_work"][:8]),
                 sessions={"live": [dict(r, asked="", said="") for r in w["sessions"]["live"]], "past": [], "past_total": 0})
        text = f"{who} {d['job']}\nOther seats: {others}.\nYou start with a clean context. {more}\n\n{markdown(w)}"
    elif provider == "codex":
        text = (f"## Role\n{who}\n\n## Rules\n" + "\n".join(f"- {s.strip()}." for s in d["job"].split(". ") if s.strip(". "))
                + f"\n- Other seats: {others}.\n- You start with a clean context. {more}\n\n## Project\n{markdown(w)}")
    else:
        text = (f"{who} {d['job']}\nThe other seats: {others}.\nYou start with a clean context. {more}\n\n"
                f"<project_wiki>\n{markdown(w)}</project_wiki>\n")
    cap = BRIEF_CAP.get(provider, 30000)
    return text if len(text) <= cap else text[:cap] + "\n[cut here: `sb wiki` has the rest]\n"


def _brief_contributors(hub, pid):
    """Collect all agent IDs contributing to `pid`'s wiki/brief (live seats, sessions, notes, memory, decisions)."""
    s = hub.s
    ids = set()
    for a in s.q("SELECT id FROM agents WHERE project=?", (pid,)):
        if a.get("id"):
            ids.add(a["id"])
    for r in s.q("SELECT DISTINCT agent FROM memory_sessions WHERE project=? AND agent IS NOT NULL", (pid,)):
        ids.add(r["agent"])
    for r in s.q("SELECT DISTINCT agent FROM notes WHERE project=? AND agent IS NOT NULL", (pid,)):
        ids.add(r["agent"])
    for r in s.q("SELECT DISTINCT agent FROM decisions WHERE project=? AND agent IS NOT NULL", (pid,)):
        ids.add(r["agent"])
    for aid in ((s.setting("memory_sources", {}) or {}).get(pid) or ()):
        if aid:
            ids.add(aid)
    return sorted(ids)


def brief_with_provenance(hub, pid, role, *, viewer=None, provider=None, viewer_verified=False, prefix=""):
    """Render a seat brief under `_COLLAR_LOCK` alongside its source generation and contributor IDs (F13b)."""
    with collar._COLLAR_LOCK:
        gen = collar.generation(hub)
        body = (prefix or "") + brief(hub, pid, role, viewer=viewer, provider=provider, viewer_verified=viewer_verified)
        meta = {
            "project": pid,
            "role": role,
            "provider": provider,
            "viewer": viewer,
            "viewer_verified": bool(viewer_verified),
            "prefix": prefix or "",
            "source_gen": gen,
            "contributors": _brief_contributors(hub, pid),
        }
        return body, meta


def parse_brief_meta(m):
    """Parse `messages.brief_meta` JSON, returning `(meta_dict, valid_bool)` or `(None, True)` if absent."""
    raw = m.get("brief_meta") if isinstance(m, dict) else None
    if not raw:
        return None, True
    if isinstance(raw, dict):
        return raw, True
    try:
        doc = json.loads(raw)
        return (doc, True) if isinstance(doc, dict) else (None, False)
    except (TypeError, ValueError):
        return None, False


def looks_like_legacy_brief(m):
    """True when message row `m` has NULL `brief_meta` but matches a generated seat brief (F13b)."""
    if not isinstance(m, dict) or m.get("brief_meta"):
        return False
    for key in ("client_idem", "idem"):
        val = str(m.get(key) or "")
        if any(tok in val for tok in ("node-brief:", "node-start:", "node-first-brief:")):
            return True
    body = str(m.get("body") or "")
    if "<project_wiki>" in body:
        return True
    if ("in the owner's Switchboard." in body
            and ("`sb wiki` prints the project's live wiki again" in body
                 or "Other seats:" in body
                 or "The other seats:" in body)):
        return True
    return False


def brief_is_stale(hub_or_store, m):
    """True when `m` is a queued/delivering brief whose recorded `source_gen` no longer matches current collar generation,
    or a legacy brief lacking `brief_meta` while any collar/generation change is active (F13b)."""
    meta, ok = parse_brief_meta(m)
    if not ok:
        return True
    if meta is None:
        if looks_like_legacy_brief(m) and (collar.generation(hub_or_store) > 0 or collar.has_any_active(hub_or_store)):
            return True
        return False
    return collar.generation(hub_or_store) != meta.get("source_gen")


def refresh_queued_brief(hub_or_store, m):
    """Revalidate or reproject a queued brief under `_COLLAR_LOCK` + active `tx()` before delivery (F13b).

    Returns `(ok, updated_msg, err)`. If collar generation changed since enqueue:
    - When a full `hub` is available, re-renders the brief under current redaction and updates `messages.body`
      and `brief_meta.source_gen` atomically in SQLite.
    - When no `hub` is available (or reprojection fails), or for a legacy brief lacking `brief_meta` when
      collars/generations are active, fails closed (`ok=False`) so stale text is held.
    """
    meta, valid = parse_brief_meta(m)
    if not valid:
        return False, m, "queued brief has malformed source provenance"
    if meta is None:
        if looks_like_legacy_brief(m) and (collar.generation(hub_or_store) > 0 or collar.has_any_active(hub_or_store)):
            return False, m, "legacy queued brief lacks source provenance after collar change"
        return True, m, None
    cur_gen = collar.generation(hub_or_store)
    if cur_gen == meta.get("source_gen"):
        return True, m, None
    if not hasattr(hub_or_store, "project_agents"):
        return False, m, "queued brief stale after collar change; reprojection required"
    # V6-S2-02: bind project, viewer, viewer_verified, and provider strictly from destination agent's DB row
    # (never trust caller-supplied values inside brief_meta).
    dest = hub_or_store.s.agent(m.get("to_agent"))
    if not dest or dest.get("gone") or not dest.get("project"):
        return False, m, "queued brief stale after collar change; destination agent unavailable"
    pid = dest["project"]
    role = meta.get("role")
    if role not in ROLES or not hub_or_store.s.project(pid):
        return False, m, "queued brief stale after collar change; project or role unavailable"
    dest_prov = "deepseek" if dest["provider"] == "hermes" and "deepseek" in (dest.get("model") or "") else dest["provider"]
    try:
        fresh_body, fresh_meta = brief_with_provenance(
            hub_or_store, pid, role,
            viewer=dest["id"],
            provider=dest_prov,
            viewer_verified=True,
            prefix=meta.get("prefix") or "",
        )
    except Exception as e:
        return False, m, f"queued brief reprojection failed: {e}"
    fresh_json = json.dumps(fresh_meta, sort_keys=True)
    hub_or_store.s.db.execute(
        "UPDATE messages SET body=?, brief_meta=? WHERE id=? AND state='queued'",
        (fresh_body, fresh_json, m["id"]),
    )
    updated = dict(m, body=fresh_body, brief_meta=fresh_json)
    return True, updated, None


def pickup(hub, pid, role, by="owner"):
    """The owner picks a seat back up. Used in the last INHERIT_HOURS: its agent and session as they are. Older:
    the same agent with its conversation cleared (Claude) and the brief. Empty: a new agent on the seat's account
    type and model, on whichever account has room, started with the brief."""
    role = norm_role(role)
    if not hub.s.project(pid):
        raise LookupError(pid)
    seat = next(s for s in seats(hub, pid)["seats"] if s["role"] == role)
    stamp = int(time.time() // 300)
    if seat["state"] == "live":
        return {"project": pid, "role": role, "agent": seat["agent"], "action": "inherited"}
    if seat["agent"]:
        a = hub.s.agent(seat["agent"])
        prov = "deepseek" if a["provider"] == "hermes" and "deepseek" in (a.get("model") or "") else a["provider"]
        cleared = a["provider"] == "claude" and bool(a.get("last_activity"))  # a seat that never ran has nothing to clear
        if cleared:  # typed into its terminal; the hub follows the new session and outlines the old one
            hub.s.enqueue(a["id"], "/clear", frm=by, idem=f"node-clear:{a['id']}:{stamp}")
        prefix = "" if cleared else (
            "Your earlier conversation on this project is more than "
            f"{INHERIT_HOURS} hours old: treat what follows as the current state.\n\n"
        )
        with collar._COLLAR_LOCK:
            text, bmeta = brief_with_provenance(
                hub, pid, role, viewer=a["id"], provider=prov, viewer_verified=True, prefix=prefix,
            )
            hub.s.enqueue(a["id"], text, frm=by, idem=f"node-brief:{a['id']}:{stamp}", brief_meta=bmeta)
        return {"project": pid, "role": role, "agent": a["id"], "action": "cleared" if cleared else "rebriefed"}
    prov, model, acct = place(hub, role, seat["provider"], seat["model"])
    if not acct:
        raise ValueError(f"no account of any type has room for the {seat['title']} seat right now")
    slug = ROLES[role].get("slug") or role
    with collar._COLLAR_LOCK:
        start_prompt, start_meta = brief_with_provenance(
            hub, pid, role, viewer=None, provider=prov, viewer_verified=False,
        )
        made = hub.create_agent({"provider": PROVIDERS[prov]["cli"], "project": pid, "title": seat_title(role, model),
                                 "id": f"{pid}-{slug}", "model": model, "account": acct, "permission_mode": "auto",
                                 "prompt": start_prompt, "brief_meta": start_meta, "from": by,
                                 "idem": f"node-start:{pid}:{role}:{stamp}"})
    set_seat(hub, pid, role, {"agent": made["id"]})
    if role == "lead":
        hub.s.upsert_project({"id": pid, "lead": made["id"]})
    return {"project": pid, "role": role, "agent": made["id"], "action": "started", "provider": prov, "model": model,
            "account": acct, "moved": prov != seat["provider"]}


def provision_defaults(hub, pid, by="owner"):
    """Provision the 3 default unstarted agent rows for a project:
      1. PM (Top Floor) · Neon   (<pid>-pm,       antigravity / gemini-4-neon-xhigh)
      2. Fat Middle (Carbon)     (<pid>-middle,   antigravity / gemini-4-carbon-high)
      3. Basement (Astra)        (<pid>-basement, codex       / gpt-6.3-astra)
    Rows start idle with last_activity=None (0 processes, 0 tokens) and receive their brief on first contact."""
    p = hub.s.project(pid)
    if not p:
        raise LookupError(pid)
    st = seats(hub, pid)
    created, skipped = [], []
    use = accounts.usage()
    for seat in st["seats"]:
        role = seat["role"]
        if seat["agent"]:
            skipped.append({"role": role, "agent": seat["agent"], "reason": "already_seated"})
            continue
        prov, model, acct = place(hub, role, seat["provider"], seat["model"], use=use)
        if not acct:
            skipped.append({"role": role, "reason": f"no_account_for_{seat['provider']}"})
            continue
        slug = ROLES[role].get("slug") or role
        aid = f"{pid}-{slug}"
        if hub.s.agent(aid):
            aid = f"{pid}-{slug}-{int(time.time()) % 10000}"
        made = hub.create_agent({
            "provider": PROVIDERS[prov]["cli"], "project": pid, "id": aid,
            "title": seat_title(role, model), "model": model, "account": acct,
            "permission_mode": "auto", "from": by,
        })
        hub.s.set_agent(made["id"], last_activity=None)  # unstarted: first message triggers brief_if_new()
        set_seat(hub, pid, role, {"agent": made["id"]})
        if role == "lead" and not p.get("lead"):
            hub.s.upsert_project({"id": pid, "lead": made["id"]})
            p = hub.s.project(pid)
        created.append({"role": role, "agent": made["id"], "title": seat_title(role, model),
                        "provider": prov, "model": model, "account": acct})
    return {"project": pid, "created": created, "skipped": skipped, "seats": seats(hub, pid)["seats"]}


def _model_word(model):
    m = (model or "").lower()
    return next((w.capitalize() for w in ("fable", "mythos", "opus", "sonnet", "haiku", "astra", "terra", "luna", "sol", "helium", "argon", "carbon", "hydrogen", "neon",
                                          "deepseek") if w in m), None)


def standardize(hub, pid, by="owner"):
    """Name a project's panels after the 3-floor template (PM Top Floor / Fat Middle / Basement) and ensure all 3
    default seats have unpinged rows ready (0 processes until opened or messaged)."""
    p = hub.s.project(pid)
    if not p:
        raise LookupError(pid)
    out = {"project": pid, "renamed": [], "created": None, "provisioned": [], "note": None}
    cur = hub.s.agent(p.get("lead")) if p.get("lead") else None
    if cur and _model_word(cur.get("model")) in ("Fable", "Mythos", "Astra"):
        hub.s.upsert_project({"id": pid, "lead": ""})  # Astra/Fable belongs in Basement; PM (Top Floor) is Neon
    st = seats(hub, pid)
    for seat in st["seats"]:
        if not seat["agent"]:
            continue
        a = hub.s.agent(seat["agent"])
        word = _model_word(a.get("model"))
        set_seat(hub, pid, seat["role"], {"agent": a["id"]})
        if not word:
            continue
        title = seat_title(seat["role"], a.get("model"))
        if a["title"] != title:
            hub.s.set_agent(a["id"], title=title)
            hub.s.event(a["id"], "system", f"renamed from '{a['title']}' to '{title}' by {by}: it holds the {seat['role']} seat")
            out["renamed"].append({"agent": a["id"], "was": a["title"], "now": title, "seat": seat["role"]})
    lead = next(s for s in st["seats"] if s["role"] == "lead")
    if not lead["agent"] and (any(s["agent"] for s in st["seats"]) or st["extras"]):
        prov, model, acct = place(hub, "lead", lead["provider"], lead["model"])
        if not acct:
            out["note"] = "no account has room for PM (Top Floor) right now"
        else:
            made = hub.create_agent({"provider": PROVIDERS[prov]["cli"], "project": pid, "id": f"{pid}-pm",
                                     "title": seat_title("lead", model), "model": model, "account": acct,
                                     "permission_mode": "auto", "from": by})
            hub.s.set_agent(made["id"], last_activity=None)  # never used: its first contact brings the brief
            set_seat(hub, pid, "lead", {"agent": made["id"]})
            hub.s.upsert_project({"id": pid, "lead": made["id"]})
            out["created"] = {"agent": made["id"], "provider": prov, "model": model, "account": acct}
    return out


def brief_if_new(hub, agent, by="owner"):
    """A seat that has never run (a Lead Opus made by standardize) gets its brief ahead of its first message."""
    if agent.get("last_activity") or agent.get("gone"):
        return False
    role = next((r for r, c in _stored(hub, agent["project"]).items()
                 if isinstance(c, dict) and c.get("agent") == agent["id"]), None)
    if not role:
        return False
    prov = "deepseek" if agent["provider"] == "hermes" and "deepseek" in (agent.get("model") or "") else agent["provider"]
    with collar._COLLAR_LOCK:
        text, bmeta = brief_with_provenance(
            hub, agent["project"], role, viewer=agent["id"], provider=prov, viewer_verified=True,
        )
        _, dup = hub.s.enqueue(
            agent["id"],
            text,
            frm=by, idem=f"node-first-brief:{agent['id']}",
            brief_meta=bmeta,
        )
    return not dup


def fold(hub, pid, by="owner"):
    """Bring a project back to its seats without losing anything (owner, 2026-11-10: extra panels came from mixing
    orchestration, tasking and janitorial work). Every agent outside the seats that is not in the middle of a turn
    is retired: its conversation is queued for an outline in the project's memory (so the wiki carries it), its
    open work items pass to the lead, and its transcript stays on disk (`sb sessions`, `sb resume`). Its jobs keep
    running and belong to the project. A busy agent is left alone and named."""
    if not hub.s.project(pid):
        raise LookupError(pid)
    st = seats(hub, pid)
    lead = next((s["agent"] for s in st["seats"] if s["role"] == "lead"), None)
    folded, busy = [], []
    for x in st["extras"]:
        if x["illustrator"]:
            continue
        a = hub.s.agent(x["agent"])
        if hub.t.status(a)["state"] == "busy" or hub.s.one(
                "SELECT COUNT(*) n FROM messages WHERE to_agent=? AND state IN ('queued','delivered')", (a["id"],))["n"]:
            busy.append(a["id"])
            continue
        if hub.t.running(a["id"]):
            hub.t.exit_cli(a["id"], interrupt=True)
        memory.session_ended(hub, a, a["session_id"], "folded into the project's seats")
        moved = hub.s.x("UPDATE work SET agent=?, updated_at=updated_at WHERE agent=? AND status NOT IN ('done','dropped')",
                        (lead, a["id"])).rowcount
        hub.s.set_agent(a["id"], gone=1, state="stopped")
        hub.s.event(a["id"], "system", f"folded into {pid}'s seats by {by}")
        folded.append({"agent": a["id"], "session_id": a["session_id"], "work_to_lead": moved})
    return {"project": pid, "folded": folded, "left_busy": busy, "lead": lead}


def index(hub):
    """One row per project that is not archived: enough to route a question to the right wiki."""
    rows = []
    for p in hub.s.projects():
        if p.get("archived"):
            continue
        st = seats(hub, p["id"])
        last = max((x["last_activity"] or "" for x in st["seats"]), default="") or None
        rows.append({"project": p["id"], "name": p["name"], "goal": p.get("goal") or "", "next_step": p.get("next_step") or "",
                     "last_activity": last, "seats": {x["role"]: x["agent"] for x in st["seats"]},
                     "live_seats": sum(1 for x in st["seats"] if x["state"] == "live"), "extras": len(st["extras"]),
                     "waiting_on_owner": len(hub.s.decisions(p["id"], open_only=True))})
    rows.sort(key=lambda r: r["last_activity"] or "", reverse=True)
    return {"projects": rows, "roles": {r: {k: ROLES[r][k] for k in ("title", "provider", "model")} for r in SEATS},
            "inherit_hours": INHERIT_HOURS}
