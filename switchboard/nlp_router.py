"""Deterministic Pre-LLM NLP spawn classifier, Monkey-Bound triviality filter, and silo router (0 LLM, <2 ms).

Pure Python stdlib implementation of Switchboard's language-neutral Pre-LLM NLP orchestration guard:
- Exact multi-pattern lexical/path automata + BM25-weighted silo ownership scoring (`E1`/`E2` topology).
- ConText-style negation & modality scope filtering so negated defects (`0 CRIT`, `no leaks`, `zero defects`)
  are NEVER misclassified as affirmative critical failures.
- Monkey-Bound triviality / micro-edge audit-loop kill gate (`BLOCK_TRIVIAL_LOOP`): catches diminishing-returns
  cosmetic/XML-tag/0.001%-edge/R6+ re-audit churn with zero affirmative real failure and recommends
  `flag_and_move_on` instead of burning tokens on an LLM worker.
- Compute-vs-Agent separation (`ROUTE_TO_SB_RUN`): routes deterministic script/test/GPU/benchmark runs to
  `sb run` / `sb queue add` instead of spawning an LLM worker.
- Deterministic provider/collar/timeout governance for authorized Switchboard spawns (`ALLOW_SB_SPAWN`).
"""
import hashlib
import math
import re
import time

from . import provider_ban

SCHEMA_CLASSIFICATION = "sb_nlp_spawn_route_v1"

# Default declarative silo topology (empty in public builds; configure your own silos via hub setting `silo_topology`
# mapping project_id -> {"lead": "<agent>", "paths": (...), "keywords": (...)}).
DEFAULT_SILO_TOPOLOGY = {}

# Affirmative real defect triggers (ConText-checked against immediate negation window).
_REAL_DEFECT_RX = re.compile(
    r"\b(?:crit(?:ical)?(?:[-_ ]?\d+)?|blocker|segfault|crash(?:ed|es|ing)?|traceback|exception|"
    r"oom|out[- ]of[- ]memory|data[- ]loss|leak(?:ed|age|s)?|security[- ]defect|math[- ]defect|"
    r"wrong[- ]answer|regression|corrupt(?:ed|ion)?|broken|failed[- ]test|assertionerror|nan\b|inf\b)\b",
    re.I,
)
_NEGATION_PRE_RX = re.compile(
    r"(?:\b(?:0|zero|no|without|none|free\s+of|clean\s+of|not\s+a|non|false)\s*(?:[-:/]\s*)?)$",
    re.I,
)
_NEGATION_POST_RX = re.compile(
    r"^(?:\s*(?:=|:)\s*(?:0|false|none|null)\b|\s+is\s+(?:0|false|none)\b)",
    re.I,
)

# Monkey-Bound trivial / esoteric / diminishing-returns audit-churn patterns.
_HIGH_ROUND_AUDIT_RX = re.compile(
    r"\b(?:r(?:ound)?\s*[-]?\s*(?:[6-9]|[1-9]\d)\b|re-?audit\s*#?\s*(?:[4-9]|[1-9]\d)\b|"
    r"audit\s*#?\s*(?:[5-9]|[1-9]\d)\b|pass\s*#?\s*(?:[6-9]|[1-9]\d)\b|"
    r"consecutive\s+(?:0|zero)[- ]?crit)",
    re.I,
)
_TRIVIAL_EDGE_RX = re.compile(
    r"\b(?:0\.0+\d*\s*%|micro[- ]?edge|esoteric(?:\s+\w+){0,2}\s+edge|cosmetic(?:\s+\w+){0,2}|"
    r"random\s+xml\s+tag|xml\s+tag\s+edge|formatting\s+nit|style\s+nit|lint\s+nit|"
    r"docstring(?:\s+typo|\s+nit|\s+polish)?|whitespace(?:\s+only|\s+nit)?|chmod\s+0o?000|"
    r"trivial(?:ly)?\s+(?:ignored|edge|nit|cleanup|polish)|minor\s+polish\s+only|"
    r"precompromised\s+host\s+fs|fifo\s+edge)\b",
    re.I,
)
_AUDIT_ROLE_RX = re.compile(r"\b(?:audit(?:or)?|re-?audit|review(?:er)?|verify|lint|polish|check)\b", re.I)

# Deterministic compute / script execution patterns (belong on `sb run` / `sb queue`, not an LLM worker).
_COMPUTE_VERB_RX = re.compile(
    r"\b(?:run\s+(?:script|python3?|pytest|unittest|benchmark|sweep|extraction|training|eval)|"
    r"execute\s+(?:script|command|job|pipeline)|launch\s+(?:gpu|cpu|training|sweep|job)|"
    r"compute\s+sha256|sha256sum|pytest|unittest|torchrun|vllm|nvml)\b",
    re.I,
)
_AGENT_REASONING_RX = re.compile(
    r"\b(?:design|architect|implement|build|write\s+(?:code|script|patch|report|tests|module)|"
    r"debug|investigate|diagnose|audit|review|synthesi[sz]e|remediate|fix\s+(?:bug|crit|defect)|"
    r"research|compare|draft|plan|refactor|explain|summarize)\b",
    re.I,
)
_ORCHESTRATION_VERB_RX = re.compile(
    r"\b(?:orchestrat|cross[- ]?silo|cross[- ]?project|handoff|coordinate|relay|ping\s+lead|airlock)\b",
    re.I,
)
_BLIND_SIGNAL_RX = re.compile(
    r"\b(?:blind|0[- ]?bit|zero[- ]?bit|sealed\s+vault|hostile\s+audit|fold3|blind_eval)\b",
    re.I,
)
_WORD_RX = re.compile(r"[a-z0-9_./#-]+")


def _extract_defect_polarity(text):
    """ConText-style negation scope over real defect keywords: returns `(affirmative_hits, negated_hits)`."""
    aff, neg = [], []
    s = text or ""
    for m in _REAL_DEFECT_RX.finditer(s):
        start, end = m.span()
        pre = s[max(0, start - 28):start]
        post = s[end:min(len(s), end + 20)]
        span = m.group(0)
        if _NEGATION_PRE_RX.search(pre) or _NEGATION_POST_RX.search(post):
            neg.append(span)
        else:
            aff.append(span)
    return aff, neg


def _silo_scores(text, topology=None):
    """Deterministic multi-pattern + specificity-weighted silo ownership scorer (0 LLM)."""
    topo = topology or DEFAULT_SILO_TOPOLOGY
    low = (text or "").lower()
    scores = {}
    hits_by_silo = {}
    for proj, spec in topo.items():
        score = 0.0
        matched = []
        for p in spec.get("paths") or ():
            pl = str(p).lower()
            if pl and pl in low:
                score += 4.0 + min(2.0, len(pl) / 20.0)
                matched.append(f"path:{p}")
        for kw in spec.get("keywords") or ():
            kl = str(kw).lower()
            if not kl:
                continue
            if " " in kl or "." in kl or "#" in kl or "-" in kl:
                found = kl in low
            else:
                found = bool(re.search(rf"(?<![a-z0-9_]){re.escape(kl)}(?![a-z0-9_])", low))
            if found:
                # Longer / rarer technical tokens score higher (BM25-like IDF proxy)
                idf = 1.0 + math.log1p(len(kl) / 4.0)
                score += idf
                matched.append(f"kw:{kw}")
        if score > 0:
            scores[proj] = round(score, 3)
            hits_by_silo[proj] = matched
    return scores, hits_by_silo


def classify_spawn(
    prompt,
    *,
    role="",
    project="",
    provider=None,
    blind=None,
    timeout_s=None,
    active_workers=0,
    max_active_workers=4,
    max_timeout_s=1800,
    topology=None,
    hub=None,
):
    """Deterministically classify and route a proposed agent spawn in <2 ms with 0 LLM calls.

    Returns dict with:
      - `decision`: one of `BLOCK_TRIVIAL_LOOP`, `BLOCK_CONCURRENCY_CAP`, `ROUTE_TO_SB_RUN`,
                    `ROUTE_TO_SILO`, `ALLOW_SB_SPAWN`
      - `allow`: bool (True iff Switchboard should proceed with spawning a bounded worker)
      - `recommended_action`: concise deterministic routing directive
      - `matched_rules`, `matched_spans`, `affirmative_defects`, `negated_defects`
      - `capped_timeout_s`, `recommended_blind`, `recommended_provider`
      - `receipt_id` (`nlp-<8hex>`), `latency_ms`
    """
    t0 = time.perf_counter()
    combined = f"{role or ''}\n{prompt or ''}".strip()
    aff_defects, neg_defects = _extract_defect_polarity(combined)
    matched_rules = []
    matched_spans = []

    high_rounds = [m.group(0) for m in _HIGH_ROUND_AUDIT_RX.finditer(combined)]
    trivial_edges = [m.group(0) for m in _TRIVIAL_EDGE_RX.finditer(combined)]
    is_audit_like = bool(_AUDIT_ROLE_RX.search(combined))

    decision = "ALLOW_SB_SPAWN"
    allow = True
    recommended_action = "spawn via Switchboard (`sb spawn` / `sb sweep`)"
    target_project = project or None
    target_lead = None

    # 0. Categorical Network-Wide Provider Hard-Block
    if provider and provider_ban.is_banned(provider, hub):
        decision = "BLOCK_BANNED_PROVIDER"
        allow = False
        matched_rules.append("PROVIDER_CATEGORICAL_BAN")
        matched_spans.append(str(provider))
        recommended_action = provider_ban.ban_message(provider, action="sb spawn")

    # 1. Monkey-Bound Pre-LLM Triviality / Micro-Edge Audit-Churn Gate
    if allow and high_rounds and not aff_defects:
        decision = "BLOCK_TRIVIAL_LOOP"
        allow = False
        matched_rules.append("MONKEY_BOUND_HIGH_ROUND_NO_CRIT")
        matched_spans.extend(high_rounds[:4])
        recommended_action = (
            "flag_and_move_on: high-round re-audit with zero affirmative CRIT/security/math defect; "
            "emit residual surface flag and advance main work instead of spawning another worker"
        )
    elif allow and trivial_edges and not aff_defects and (is_audit_like or len(trivial_edges) >= 1):
        decision = "BLOCK_TRIVIAL_LOOP"
        allow = False
        matched_rules.append("MONKEY_BOUND_TRIVIAL_EDGE_FILTER")
        matched_spans.extend(trivial_edges[:4])
        recommended_action = (
            "flag_and_move_on: trivial/micro-edge issue with zero affirmative CRIT/defect; "
            "log flag and move on instead of burning tokens on a subagent"
        )

    # 2. Deterministic Compute-vs-Agent Separation (`sb run` / `sb queue` vs LLM worker)
    compute_hits = [m.group(0) for m in _COMPUTE_VERB_RX.finditer(combined)]
    reasoning_hits = [m.group(0) for m in _AGENT_REASONING_RX.finditer(combined)]
    if allow and compute_hits and not reasoning_hits:
        decision = "ROUTE_TO_SB_RUN"
        allow = False
        matched_rules.append("COMPUTE_NOT_LLM_WORKER")
        matched_spans.extend(compute_hits[:4])
        recommended_action = (
            "use deterministic compute queue (`sb run` or `sb queue add`) instead of spawning an LLM agent"
        )

    # 3. Declarative Silo Ownership / Wrong-Project Router
    if topology is not None:
        topo = topology
    else:
        store = hub.s if (hub is not None and hasattr(hub, "s")) else hub
        saved_topo = store.setting("silo_topology", None) if (store is not None and hasattr(store, "setting")) else None
        topo = saved_topo if isinstance(saved_topo, dict) else DEFAULT_SILO_TOPOLOGY
    scores, hits_by_silo = _silo_scores(combined, topology=topo)
    if allow and project and project in topo and not _ORCHESTRATION_VERB_RX.search(combined):
        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
        if ranked:
            top_proj, top_score = ranked[0]
            own_score = scores.get(project, 0.0)
            top_hits = hits_by_silo.get(top_proj) or []
            if (top_proj != project and len(top_hits) >= 2 and top_score >= 4.0
                    and top_score >= max(2.0 * own_score, own_score + 3.0)):
                decision = "ROUTE_TO_SILO"
                allow = False
                target_project = top_proj
                target_lead = (topo.get(top_proj) or {}).get("lead")
                matched_rules.append("SILO_OWNERSHIP_REDIRECT")
                matched_spans.extend(top_hits[:4])
                recommended_action = (
                    f"route to owning silo `{top_proj}` (lead `{target_lead or top_proj}`) via "
                    f"`sb send {top_proj} '...'` instead of spawning an out-of-silo worker"
                )

    # 4. Per-project concurrent worker cap
    max_w = max(1, int(max_active_workers or 4))
    if allow and int(active_workers or 0) >= max_w:
        decision = "BLOCK_CONCURRENCY_CAP"
        allow = False
        matched_rules.append("PROJECT_WORKER_CONCURRENCY_CAP")
        recommended_action = (
            f"project `{project or '?'}` already has {active_workers}/{max_w} active Switchboard workers; "
            "wait for an active worker to finish or cancel an idle/stale one before spawning another"
        )

    # 5. Deterministic timeout ceiling & blind-collar recommendation
    hard_cap_s = max(60, min(int(max_timeout_s or 1800), 3600))
    req_t = int(timeout_s) if timeout_s is not None else hard_cap_s
    capped_timeout_s = max(60, min(req_t, hard_cap_s))
    rec_blind = bool(blind) if blind is not None else bool(_BLIND_SIGNAL_RX.search(combined))
    rec_provider = (
        "antigravity"
        if (not provider or provider_ban.is_banned(provider, hub))
        else provider
    )

    if allow:
        matched_rules.append("NLP_SPAWN_ADMITTED")

    digest = hashlib.sha256(
        f"{decision}|{project}|{role}|{combined[:500]}|{capped_timeout_s}".encode("utf-8")
    ).hexdigest()[:8]
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "schema": SCHEMA_CLASSIFICATION,
        "receipt_id": f"nlp-{digest}",
        "decision": decision,
        "allow": allow,
        "project": project or None,
        "target_project": target_project,
        "target_lead": target_lead,
        "recommended_action": recommended_action,
        "recommended_provider": rec_provider,
        "recommended_blind": rec_blind,
        "capped_timeout_s": capped_timeout_s,
        "matched_rules": matched_rules,
        "matched_spans": matched_spans,
        "affirmative_defects": aff_defects[:6],
        "negated_defects": neg_defects[:6],
        "silo_scores": scores,
        "active_workers": int(active_workers or 0),
        "max_active_workers": max_w,
        "latency_ms": elapsed_ms,
    }
