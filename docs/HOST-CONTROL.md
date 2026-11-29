# Host Control Plane

Switchboard enforces five model-agnostic host-control primitives across every managed provider (Claude, Codex, Gemini/Antigravity, OpenAI-compatible APIs, and local `atlas-ingine` sessions) using only the Python standard library.

## Scope Split: Switchboard vs `atlas-ingine`

| Capability | Enforced in Switchboard (all API + local models) | Requires `atlas-ingine` (local GPU runtime) |
|---|---|---|
| SHA-256 hash-chained typed Verified Ledger | Yes (`switchboard/ledger.py`, `omni.py`, `memory.py`) | Optional local engine integration |
| Deterministic token-budgeted state rendering | Yes (`render_verified_state(scope, max_tokens, query)`) | — |
| Zero-Trust Subagent Commit Gate (`vl-*` / `rej-*`) | Yes (`claims.verify_proposal`, `helpers.py`, `barrier.py`) | — |
| Ledger-backed compaction / rollover rehydration | Yes (`autoclear.py`, `handoff.py`, `rewind.py`) | — |
| Counterfactual fractal `5->3->2->1` branch search | Yes (`branches.py`, `chains.py`, frozen prefix for prompt-cache hits) | Copy-on-Write KV-cache branching in VRAM |
| Cross-task continual learning retrieval (no weight edits) | Yes (`retrieve_verified_lessons`, `memory.py`) | — |
| Local GPU CoW KV, Thermal KV, custom quantization | No | Yes (`atlas-ingine`) |

## 1. Host-Owned Typed Verified Ledger (`switchboard/ledger.py`)

Each scope stores an append-only JSONL file (`$SB_STATE/ingine/ledger_<scope>.jsonl`, mode `0600`). Every entry carries:

- Monotonic `sequence` (`1, 2, ...`) and per-`(entry_type, key)` `version`.
- `prev_hash` (`0` * 64 at genesis) and `entry_hash` (SHA-256 over canonical JSON).
- Typed bank: `fact`, `constraint`, `artifact` (SHA-256 pinned), `verdict` (host-checked test/job outcome), `blocker`, `winner`, `repair` (verifier-confirmed failure -> fix rule), `checkpoint`, `supersede`, `revoke`, or `observation`.
- Monotonic updates: `supersede_entry` and `revoke_entry` append new records instead of deleting history. `verify_chain(scope)` recomputes every digest and catches edited, reordered, or mid-file-removed lines (it does not prevent truncation of the newest entries or a full rewrite with recomputed hashes by a process that has write access to `$SB_STATE`).
- `render_verified_state(scope, max_tokens=1000, query="")` formats active verified constraints, facts, pinned artifacts (`path @sha256[:12]`), verdicts, blockers, and top-K relevant verified lessons inside a hard character budget with line-atomic truncation. Unverified `observation` entries never enter rendered state.

## 2. Zero-Trust Subagent Commit Gate (`switchboard/claims.py`, `helpers.py`, `barrier.py`, `rewind.py`)

Helper and subagent outputs are untrusted proposals until the host checks them:

- `claims.verify_proposal(hub, scope, proposal, actor)` independently verifies the checks declared by the proposal (or attached by the parent as `verify_spec` on a helper):
  - `files`: disk existence, non-zero byte count, and exact SHA-256 digest (pinning the real SHA-256 as a verified `artifact`).
  - `commands`: bounded subprocess execution (`timeout <= 60s`, running unsandboxed as the owner's Unix user), exit code, and optional required output substring.
  - `jobs`: real row in `hub.db`, valid state/exit code, and non-stub script check.
  - `git`: optional `HEAD` commit prefix and clean working-tree check.
  - `mutations`: subagents cannot self-certify facts, constraints, winners, or repairs without at least one passing host-verified proof.
- On pass: the host appends a compact rollup receipt (`vl-<8hex>`) and each verified entry one at a time, each under a lock on the scope, into the parent scope ledger.
- On fail: the host writes zero verified entries to the parent ledger, isolates the full failed proposal under `proposals_<scope>.jsonl` with a `rej-<8hex>` receipt, and reports the exact failed checks.
- `helpers.publish()` injects the parent's compact rendered Verified Ledger prefix into the helper task brief. `helpers.finish()` runs the commit gate automatically when `verify_spec` is attached, or tags unverified replies explicitly as `[UNVERIFIED HELPER PROPOSAL]`.
- `barrier.py` exposes read/render/verify/lessons/propose and branch endpoints to project-scoped agents (restricted to their own project) while keeping `/api/ledger/<scope>/revoke` owner-only.
- `rewind.revoke_ledger_entries()` revokes entries monotonically on owner rewind without breaking the hash chain.

## 3. Ledger-Backed Host Compaction (`switchboard/autoclear.py`, `handoff.py`)

When an agent clears context (`autoclear.reminder`) or moves to a fresh session across accounts (`handoff.compact_carry`), `autoclear.rehydrate_block(store, agent)` injects the compact hash-chained Verified Ledger state plus recent passing `att-*` / `vl-*` receipts. Fresh sessions across Claude, Codex, and Antigravity/Gemini resume from host-verified state rather than narrative prose summaries alone.

## 4. Counterfactual Fractal `5->3->2->1` Branch Search (`switchboard/branches.py`, `chains.py`)

`branches.run_branch_search(hub, scope, task, stages=(5, 3, 2, 1), ...)` orchestrates parallel counterfactual search from the host by executing the caller-supplied `branch_cmd`/`runner` and external `verify_cmd`/`verifier` (it does not call a model API directly):

1. Renders the Verified Ledger once before stage 0 and computes one byte-identical `frozen_prefix` + `prefix_sha256` shared across every branch in every stage (maximizing provider prompt-cache hits when the branch runner calls an LLM).
2. Runs each stage's `k` branches concurrently in isolated temporary workdirs and grades every candidate with the external verifier (`ok`, `score`, `error_signature`, `error_detail`), streaming stage progress onto Prompt Mode via SSE.
3. Prunes survivors stage-by-stage (`5 -> 3 -> 2 -> 1`), passing verified error feedback forward.
4. Enforces monotonic commit-or-keep: a lower-scoring or failing later stage never replaces a higher-scoring passing winner.
5. Commits only the verified winning artifact + extracted failure->fix repair rules through `claims.verify_proposal` (`vl-*`). All branch traces stay isolated in `$SB_STATE/ingine/branches/<id>.json`.

## 5. Cross-Task Continual Learning Retrieval (`switchboard/ledger.py`, `memory.py`)

- Verified `winner` patterns and verifier-confirmed `repair` entries (`error_signature -> fix_rule -> passing verdict_id`) live in the project ledger.
- `ledger.retrieve_verified_lessons(scope, query, top_k=5)` ranks confirmed entries by token overlap, score, and recency, strictly excluding unverified `observation` records.
- Verified state (including top-K `retrieve_verified_lessons` output) is injected at six boundaries without modifying model weights: task dispatch (`hub.dispatch` via `memory.verified_state`, 700 tokens), helper launch (`helpers.publish` via `ledger.render_verified_state`, 600 tokens), Omni turns (`omni._build_messages` via `ledger.render_verified_state`, 800 tokens), post-clear rehydration (`autoclear.rehydrate_block`, 900 tokens), fresh-session account handoff (`handoff.compact_carry`, 900 tokens), and fractal branch search (`branches.run_branch_search`, 800 tokens). Plain `sb send` messages carry no automatic ledger injection.

## CLI and HTTP Reference

```bash
sb ledger show [SCOPE] [--json]
sb ledger verify [SCOPE]
sb ledger render [SCOPE] [--max-tokens 1000] [--query "..."]
sb ledger lessons [SCOPE] [--query "..."] [--top-k 5]
sb ledger proposals [SCOPE]
sb ledger propose [SCOPE] --claim "..." --file PATH[:SHA256] --cmd "pytest -q" --fact k=v --repair "sig=fix"
sb ledger revoke SCOPE ENTRY_ID --reason "..."          # owner-only (scope is positional first)

sb branch list [--scope SCOPE]
sb branch show <search-id>
sb branch run --scope SCOPE --task "..." --stages 5,3,2,1 --branch-cmd "..." --verify-cmd "..."
```

HTTP endpoints:

- `GET  /api/ledger/<scope>` — entries, chain integrity report, materialized state
- `GET  /api/ledger/<scope>/render?max_tokens=1000&query=...`
- `GET  /api/ledger/<scope>/verify`
- `GET  /api/ledger/<scope>/lessons?query=...&top_k=5`
- `GET  /api/ledger/<scope>/proposals`
- `POST /api/ledger/<scope>/propose` — Zero-Trust Commit Gate (`vl-*` or `rej-*`)
- `POST /api/ledger/<scope>/revoke` — owner-only monotonic revoke
- `GET  /api/branches` · `GET /api/branches/<id>` · `POST /api/branches`
