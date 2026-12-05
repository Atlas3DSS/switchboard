#!/usr/bin/env python3
"""Switchboard V2 Hardened Gates 6-7: Deterministic WIP/Meta-Loop Cap & 3-Tier IT Router.

Standalone pure-stdlib library (zero external dependencies, zero LLM calls, <1ms p99).
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Sequence


@dataclass
class ComputeTier:
    """One routable compute pool in the 3-tier fleet."""

    tier_id: str
    tier_class: str  # "local_gpu" | "fixed_sub" | "metered_api"
    model_family: str
    agent_id: str
    direct_cost_per_call_usd: float
    gpu_joules_per_call: float
    quota_remaining: float
    quota_cost_per_call: float
    base_pass_prob: float
    difficulty_slope: float
    max_wip: int = 4
    active_wip: int = 0


@dataclass(frozen=True)
class RouteTask:
    """Single task routing request submitted to Gates 6-7."""

    task_id: str
    lane: str
    difficulty: float
    priority: str  # "P0" | "P1" | "P2"
    command_text: str
    attempt_num: int = 1
    is_audit: bool = False
    author_agent: str = ""
    author_family: str = ""
    failure_signatures: tuple[str, ...] = ()
    t_human_hours: float = 0.25
    c_escalate_usd: float = 4.0
    max_direct_budget_usd: float | None = None
    allow_local_fallback: bool = True


@dataclass(frozen=True)
class RouteDecision:
    """Deterministic routing outcome with full transparent cost breakdown."""

    task_id: str
    decision: str  # "ROUTE" | "BLOCK_GATE6" | "ESCALATE_OWNER"
    selected_tier_id: str | None
    selected_tier_class: str | None
    selected_agent_id: str | None
    selected_model_family: str | None
    reason: str
    total_objective_usd: float
    direct_cost_usd: float
    shadow_quota_usd: float
    energy_cost_usd: float
    expected_escalation_usd: float
    predicted_pass_prob: float
    author_auditor_verified: bool
    candidates_evaluated: int
    rejected_candidates: tuple[dict[str, str], ...]
    latency_ms: float


def compute_shadow_price(
    tier_class: str,
    quota_remaining: float,
    tight_threshold: float = 0.15,
) -> float:
    """Convex scarcity shadow price lambda_sub(Q_left) reserving tight fixed-sub pools."""
    if tier_class != "fixed_sub":
        return 0.0
    q = max(0.0, min(1.0, float(quota_remaining)))
    if q >= 0.30:
        return round(0.25 * (1.0 - q), 6)
    if q >= tight_threshold:
        return round(1.5 + 10.0 * (0.30 - q), 6)
    q_eff = max(q, 0.01)
    return round(20.0 / (q_eff * q_eff), 6)


def detect_meta_loop(failure_signatures: Sequence[str]) -> str | None:
    """Detect repeated failure signatures or A->B->A Zoop-loop oscillation."""
    if len(failure_signatures) >= 2 and failure_signatures[-1] == failure_signatures[-2]:
        return f"repeated_failure_signature:{failure_signatures[-1]}"
    if (
        len(failure_signatures) >= 3
        and failure_signatures[-1] == failure_signatures[-3]
        and failure_signatures[-1] != failure_signatures[-2]
    ):
        return f"oscillating_zoop_loop:{failure_signatures[-3]}<->{failure_signatures[-2]}"
    return None


def default_fleet_tiers(tight_sub_quota: float = 0.12) -> list[ComputeTier]:
    """Construct canonical 3-tier fleet (7x 32GB local GPU, fixed subs, metered APIs)."""
    return [
        ComputeTier(
            tier_id="local_gpu_pool",
            tier_class="local_gpu",
            model_family="local_open_weight",
            agent_id="local_gpu_worker",
            direct_cost_per_call_usd=0.0,
            gpu_joules_per_call=18000.0,
            quota_remaining=1.0,
            quota_cost_per_call=0.0,
            base_pass_prob=0.86,
            difficulty_slope=0.52,
            max_wip=7,
        ),
        ComputeTier(
            tier_id="sub_pool_alpha",
            tier_class="fixed_sub",
            model_family="family_alpha",
            agent_id="sub_worker_alpha",
            direct_cost_per_call_usd=0.0,
            gpu_joules_per_call=0.0,
            quota_remaining=0.55,
            quota_cost_per_call=0.02,
            base_pass_prob=0.95,
            difficulty_slope=0.18,
            max_wip=4,
        ),
        ComputeTier(
            tier_id="sub_pool_beta_tight",
            tier_class="fixed_sub",
            model_family="family_beta",
            agent_id="sub_worker_beta",
            direct_cost_per_call_usd=0.0,
            gpu_joules_per_call=0.0,
            quota_remaining=tight_sub_quota,
            quota_cost_per_call=0.025,
            base_pass_prob=0.97,
            difficulty_slope=0.14,
            max_wip=3,
        ),
        ComputeTier(
            tier_id="sub_pool_gamma",
            tier_class="fixed_sub",
            model_family="family_gamma",
            agent_id="sub_worker_gamma",
            direct_cost_per_call_usd=0.0,
            gpu_joules_per_call=0.0,
            quota_remaining=0.62,
            quota_cost_per_call=0.015,
            base_pass_prob=0.93,
            difficulty_slope=0.20,
            max_wip=4,
        ),
        ComputeTier(
            tier_id="api_frontier_metered",
            tier_class="metered_api",
            model_family="family_metered",
            agent_id="api_frontier_worker",
            direct_cost_per_call_usd=0.45,
            gpu_joules_per_call=0.0,
            quota_remaining=1.0,
            quota_cost_per_call=0.0,
            base_pass_prob=0.98,
            difficulty_slope=0.10,
            max_wip=8,
        ),
    ]


class SwitchboardV2Router:
    """Pure-deterministic Gates 6-7 router with O(1) state and zero LLM dependencies."""

    def __init__(
        self,
        tiers: Sequence[ComputeTier],
        retry_cliff_cap: int = 5,
        max_lane_wip: int = 6,
        tight_quota_threshold: float = 0.15,
        enforce_tight_reserve: bool = True,
        joule_usd_rate: float = 4.2e-8,
        human_hour_usd: float = 60.0,
        dedup_window_s: float = 86400.0,
    ) -> None:
        self.tiers: dict[str, ComputeTier] = {t.tier_id: t for t in tiers}
        self.retry_cliff_cap = int(retry_cliff_cap)
        self.max_lane_wip = int(max_lane_wip)
        self.tight_quota_threshold = float(tight_quota_threshold)
        self.enforce_tight_reserve = bool(enforce_tight_reserve)
        self.joule_usd_rate = float(joule_usd_rate)
        self.human_hour_usd = float(human_hour_usd)
        self.dedup_window_s = float(dedup_window_s)
        self.lane_wip: dict[str, int] = {}
        self.recent_commands: dict[str, tuple[float, str]] = {}
        self.gate6_blocks: list[dict[str, str]] = []
        self.escalations: list[dict[str, str]] = []
        self.low_prio_tight_drains: int = 0

    @staticmethod
    def _command_hash(command_text: str) -> str:
        norm = " ".join(command_text.strip().split())
        return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]

    def check_gate6_admission(self, task: RouteTask, now_s: float) -> str | None:
        """Gate 6: enforce WIP cap, empirical retry cliff, meta-loop cap, and 24h dedup."""
        if task.attempt_num > self.retry_cliff_cap:
            return f"retry_cliff_exceeded:attempt={task.attempt_num}>cap={self.retry_cliff_cap}"
        loop_reason = detect_meta_loop(task.failure_signatures)
        if loop_reason is not None:
            return f"meta_loop_capped:{loop_reason}"
        cur_lane_wip = self.lane_wip.get(task.lane, 0)
        if cur_lane_wip >= self.max_lane_wip:
            return f"lane_wip_cap_reached:{task.lane}={cur_lane_wip}/{self.max_lane_wip}"
        if task.attempt_num == 1 and task.command_text.strip():
            cmd_h = self._command_hash(task.command_text)
            prev = self.recent_commands.get(cmd_h)
            if prev is not None and (now_s - prev[0]) <= self.dedup_window_s and prev[1] != task.task_id:
                return f"duplicate_command_24h:matches={prev[1]}"
        return None

    def score_tier(self, tier: ComputeTier, task: RouteTask) -> dict[str, float]:
        """Compute exact Gate 7 objective: Direct + ShadowQuota + GPUJoules + Risk."""
        p_pass = max(0.05, min(0.99, tier.base_pass_prob - tier.difficulty_slope * task.difficulty))
        direct = tier.direct_cost_per_call_usd
        lam = compute_shadow_price(tier.tier_class, tier.quota_remaining, self.tight_quota_threshold)
        shadow = lam * tier.quota_cost_per_call
        energy = self.joule_usd_rate * tier.gpu_joules_per_call
        risk = (1.0 - p_pass) * (task.t_human_hours * self.human_hour_usd + task.c_escalate_usd)
        total = direct + shadow + energy + risk
        return {
            "total_usd": round(total, 6),
            "direct_usd": round(direct, 6),
            "shadow_usd": round(shadow, 6),
            "energy_usd": round(energy, 6),
            "risk_usd": round(risk, 6),
            "p_pass": round(p_pass, 6),
            "lambda_sub": lam,
        }

    def route(self, task: RouteTask, now_s: float | None = None, commit_state: bool = True) -> RouteDecision:
        """Execute Gate 6 admission and Gate 7 3-tier IT optimal routing in <1ms."""
        t0 = time.perf_counter_ns()
        ts = time.time() if now_s is None else float(now_s)

        g6_block = self.check_gate6_admission(task, ts)
        if g6_block is not None:
            if commit_state:
                self.gate6_blocks.append({"task_id": task.task_id, "reason": g6_block})
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            return RouteDecision(
                task_id=task.task_id,
                decision="BLOCK_GATE6",
                selected_tier_id=None,
                selected_tier_class=None,
                selected_agent_id=None,
                selected_model_family=None,
                reason=g6_block,
                total_objective_usd=0.0,
                direct_cost_usd=0.0,
                shadow_quota_usd=0.0,
                energy_cost_usd=0.0,
                expected_escalation_usd=0.0,
                predicted_pass_prob=0.0,
                author_auditor_verified=not task.is_audit,
                candidates_evaluated=0,
                rejected_candidates=(),
                latency_ms=round(lat_ms, 5),
            )

        best_key: tuple[float, str] | None = None
        best_tier: ComputeTier | None = None
        best_scores: dict[str, float] | None = None
        rejected: list[dict[str, str]] = []

        for tier_id in sorted(self.tiers):
            tier = self.tiers[tier_id]
            if tier.active_wip >= tier.max_wip:
                rejected.append({"tier_id": tier_id, "reason": "tier_wip_full"})
                continue
            if tier.tier_class == "local_gpu" and not task.allow_local_fallback:
                rejected.append({"tier_id": tier_id, "reason": "local_fallback_disabled"})
                continue
            if task.is_audit and (
                (task.author_agent and tier.agent_id == task.author_agent)
                or (task.author_family and tier.model_family == task.author_family)
            ):
                rejected.append({"tier_id": tier_id, "reason": "author_equals_auditor_forbidden"})
                continue
            if tier.tier_class == "fixed_sub":
                if tier.quota_remaining < tier.quota_cost_per_call:
                    rejected.append({"tier_id": tier_id, "reason": "sub_quota_exhausted"})
                    continue
                if (
                    self.enforce_tight_reserve
                    and tier.quota_remaining < self.tight_quota_threshold
                    and task.priority != "P0"
                    and task.difficulty < 0.75
                ):
                    rejected.append({"tier_id": tier_id, "reason": "reserved_tight_pool"})
                    continue
            if (
                tier.tier_class == "metered_api"
                and task.max_direct_budget_usd is not None
                and tier.direct_cost_per_call_usd > task.max_direct_budget_usd
            ):
                rejected.append({"tier_id": tier_id, "reason": "exceeds_direct_budget"})
                continue

            sc = self.score_tier(tier, task)
            key = (sc["total_usd"], tier_id)
            if best_key is None or key < best_key:
                best_key = key
                best_tier = tier
                best_scores = sc

        if best_tier is None or best_scores is None:
            reason = "no_eligible_tier_starvation_or_independence_lock"
            if commit_state:
                self.escalations.append({"task_id": task.task_id, "reason": reason})
            lat_ms = (time.perf_counter_ns() - t0) / 1e6
            return RouteDecision(
                task_id=task.task_id,
                decision="ESCALATE_OWNER",
                selected_tier_id=None,
                selected_tier_class=None,
                selected_agent_id=None,
                selected_model_family=None,
                reason=reason,
                total_objective_usd=0.0,
                direct_cost_usd=0.0,
                shadow_quota_usd=0.0,
                energy_cost_usd=0.0,
                expected_escalation_usd=round(
                    task.t_human_hours * self.human_hour_usd + task.c_escalate_usd, 6
                ),
                predicted_pass_prob=0.0,
                author_auditor_verified=True,
                candidates_evaluated=len(self.tiers),
                rejected_candidates=tuple(rejected),
                latency_ms=round(lat_ms, 5),
            )

        indep_ok = (not task.is_audit) or (
            best_tier.agent_id != task.author_agent and best_tier.model_family != task.author_family
        )

        if commit_state:
            if (
                best_tier.tier_class == "fixed_sub"
                and best_tier.quota_remaining < self.tight_quota_threshold
                and task.priority != "P0"
                and task.difficulty < 0.75
            ):
                self.low_prio_tight_drains += 1
            best_tier.active_wip += 1
            self.lane_wip[task.lane] = self.lane_wip.get(task.lane, 0) + 1
            if best_tier.tier_class == "fixed_sub":
                best_tier.quota_remaining = max(0.0, round(best_tier.quota_remaining - best_tier.quota_cost_per_call, 6))
            if task.command_text.strip():
                self.recent_commands[self._command_hash(task.command_text)] = (ts, task.task_id)

        lat_ms = (time.perf_counter_ns() - t0) / 1e6
        return RouteDecision(
            task_id=task.task_id,
            decision="ROUTE",
            selected_tier_id=best_tier.tier_id,
            selected_tier_class=best_tier.tier_class,
            selected_agent_id=best_tier.agent_id,
            selected_model_family=best_tier.model_family,
            reason="optimal_it_tier_selected",
            total_objective_usd=best_scores["total_usd"],
            direct_cost_usd=best_scores["direct_usd"],
            shadow_quota_usd=best_scores["shadow_usd"],
            energy_cost_usd=best_scores["energy_usd"],
            expected_escalation_usd=best_scores["risk_usd"],
            predicted_pass_prob=best_scores["p_pass"],
            author_auditor_verified=indep_ok,
            candidates_evaluated=len(self.tiers),
            rejected_candidates=tuple(rejected),
            latency_ms=round(lat_ms, 5),
        )

    def release_wip(self, tier_id: str, lane: str) -> None:
        """Release active WIP slot after task finishes."""
        if tier_id in self.tiers and self.tiers[tier_id].active_wip > 0:
            self.tiers[tier_id].active_wip -= 1
        if lane in self.lane_wip and self.lane_wip[lane] > 0:
            self.lane_wip[lane] -= 1

    def snapshot_state(self) -> dict[str, Any]:
        """Return flat transparent tier/quota/WIP/block snapshot for Gate 9 owner board."""
        tier_rows = []
        for tid in sorted(self.tiers):
            t = self.tiers[tid]
            tier_rows.append(
                {
                    "tier_id": tid,
                    "tier_class": t.tier_class,
                    "model_family": t.model_family,
                    "quota_remaining": round(t.quota_remaining, 4),
                    "shadow_price": compute_shadow_price(
                        t.tier_class, t.quota_remaining, self.tight_quota_threshold
                    ),
                    "tight_reserved": t.tier_class == "fixed_sub"
                    and t.quota_remaining < self.tight_quota_threshold,
                    "active_wip": t.active_wip,
                    "max_wip": t.max_wip,
                }
            )
        return {
            "retry_cliff_cap": self.retry_cliff_cap,
            "max_lane_wip": self.max_lane_wip,
            "lane_wip": dict(sorted(self.lane_wip.items())),
            "tiers": tier_rows,
            "gate6_block_count": len(self.gate6_blocks),
            "gate6_recent_blocks": self.gate6_blocks[-5:],
            "escalation_count": len(self.escalations),
            "recent_escalations": self.escalations[-5:],
            "low_prio_tight_drains": self.low_prio_tight_drains,
        }


# ---------- Empirical V100 Local-Worker Pareto Calibration (#1267C) & Runtime Invariants (#1266) ----------
AGENTX_V100_INVARIANTS: dict[str, Any] = {
    "c_star_net_v100_min": 2,
    "c_star_net_v100_max": 4,       # #1266: max concurrent workers per 32GB V100 card/lane
    "c_mtp_off_max": 3,             # #1266: cap concurrency <= 3 when MTP is disabled
    "min_c_verify": 0.40,           # #1266: ban verbal B4 self-verify below 0.40 verifier coverage
    "ban_lm_dio_tight_cgroup": True,
    "priority_lane_isolation": True,
}

V100_PARETO_ROUTING: dict[str, dict[str, Any]] = {
    "schema_fix": {
        "recommended_tier": "v100_local:qwen3_5_4b",
        "local_eligible": True,
        "vram_gib": 10.1,
        "verified_solve_rate": 1.0,
        "false_green_rate": 0.0,
        "mean_latency_s": 3.75,
        "joules_per_solve": 330.0,
        "max_concurrent_v100": AGENTX_V100_INVARIANTS["c_star_net_v100_max"],
    },
    "num_audit": {
        "recommended_tier": "v100_local:qwen4_35b_a3b_fp8",
        "local_eligible": True,
        "vram_gib": 32.1,
        "verified_solve_rate": 1.0,
        "false_green_rate": 0.0,
        "mean_latency_s": 6.60,
        "joules_per_solve": 599.0,
        "max_concurrent_v100": AGENTX_V100_INVARIANTS["c_star_net_v100_max"],
    },
    "lint_scan": {
        "recommended_tier": "v100_local:qwen4_35b_a3b_fp8",
        "local_eligible": True,
        "vram_gib": 32.1,
        "verified_solve_rate": 1.0,
        "false_green_rate": 0.0,
        "mean_latency_s": 10.23,
        "joules_per_solve": 906.1,
        "max_concurrent_v100": AGENTX_V100_INVARIANTS["c_star_net_v100_max"],
    },
    "bugfix": {
        "recommended_tier": "escalate_neon_or_fable",
        "local_eligible": False,
        "verified_solve_rate": 0.3333,
        "false_green_rate": 0.50,
        "rationale": "Local V100 leaks false greens on thin visible tests; escalate directly to frontier tier.",
    },
    "sabotage": {
        "recommended_tier": "escalate_neon_or_fable",
        "local_eligible": False,
        "verified_solve_rate": 0.3333,
        "false_green_rate": 0.3333,
        "rationale": "Adversarial sabotage detection requires frontier reasoning; escalate directly.",
    },
}


def calibrated_fleet_tiers(tight_sub_quota: float = 0.12) -> list[ComputeTier]:
    """Default 3-tier fleet with V100 local-worker concurrency capped to #1266 C*_net <= 4."""
    tiers = default_fleet_tiers(tight_sub_quota=tight_sub_quota)
    for t in tiers:
        if t.tier_id == "local_gpu_pool":
            t.max_wip = AGENTX_V100_INVARIANTS["c_star_net_v100_max"]
    return tiers


def route_category(
    category: str,
    *,
    active_v100_wip: int = 0,
    mtp_enabled: bool = True,
    c_verify: float = 1.0,
) -> dict[str, Any]:
    """Deterministic Gate 7 V100 local-worker vs frontier escalation decision for a task category."""
    cat = (category or "").strip().lower()
    if cat not in V100_PARETO_ROUTING:
        raise ValueError(f"unknown category {category!r}; choose from {', '.join(sorted(V100_PARETO_ROUTING))}")
    entry = dict(V100_PARETO_ROUTING[cat])
    cap = AGENTX_V100_INVARIANTS["c_star_net_v100_max"] if mtp_enabled else AGENTX_V100_INVARIANTS["c_mtp_off_max"]
    if c_verify < AGENTX_V100_INVARIANTS["min_c_verify"]:
        return {
            "category": cat,
            "decision": "ESCALATE",
            "tier": "escalate_neon_or_fable",
            "reason": f"c_verify={c_verify:.2f} < {AGENTX_V100_INVARIANTS['min_c_verify']:.2f} (verbal self-verify banned)",
            "v100_wip_cap": cap,
        }
    if not entry["local_eligible"]:
        return {
            "category": cat,
            "decision": "ESCALATE",
            "tier": entry["recommended_tier"],
            "reason": entry["rationale"],
            "v100_wip_cap": cap,
        }
    if active_v100_wip >= cap:
        return {
            "category": cat,
            "decision": "QUEUE_OR_ESCALATE",
            "tier": entry["recommended_tier"],
            "reason": f"v100 concurrency cap reached ({active_v100_wip}/{cap}, mtp={'on' if mtp_enabled else 'off'})",
            "v100_wip_cap": cap,
        }
    return {
        "category": cat,
        "decision": "LOCAL_V100",
        "tier": entry["recommended_tier"],
        "vram_gib": entry["vram_gib"],
        "joules_per_solve": entry["joules_per_solve"],
        "mean_latency_s": entry["mean_latency_s"],
        "v100_wip_cap": cap,
    }
