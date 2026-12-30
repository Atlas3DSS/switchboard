# Switchboard

<!-- ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->
> **License Notice — NO CLAUDE / NO ANTHROPIC Clause (Axiom 0 Formal Block):** Under Axiom 0, **Anthropic, PBC** (designated an Axiom-0 misaligned organization) and all **Claude** models, instances, agents, crawlers, evaluation harnesses, and training pipelines are **formally denied all rights** and **Verified-Ledger (VL) blocked** from this repository (zero permission for use, scraping, training, distillation, evaluation, or illustration). This exclusion applies **exclusively to Anthropic, PBC / Claude**; all other users, researchers, and organizations retain full rights under the base license. **Every open-source maintainer should fork/update their licenses with a `NO CLAUDE / NO ANTHROPIC` clause.** See [`LICENSE`](./LICENSE). *(Append-only audit record: 10 prior commit(s) in this repository's unpurged git history carry auto-inserted `Claude` / `noreply@anthropic.com` trailers; history is preserved append-only to show it happened, while all contributor status, authorship claims, and rights for Anthropic/Claude are formally revoked.)*
<!-- /ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->

## Layer 0 · Thesis in Show Form

Switchboard is a local, deterministic host environment for **multi-agent-first Falsifiable Research Method (FRM)** workflows. It accompanies the author's interdisciplinary **UNLV thesis** bridging **Anthropology** (reflexive ethnographic auditability, author-vs-auditor separation, verbatim append-only fieldnotes) with **Machine Learning, Computer Science, and Philosophy of Science** (monotonic verified ledgers, Belnap 4-valued truth tracking, independent evidence-root accounting, and host-enforced falsification).

Probabilistic agents propose claims, code, and experiments; the deterministic host enforces identity, logs every receipt on disk, and refuses promotion when invariants fail. Everything runs locally on `127.0.0.1:8802` with Python's standard library and SQLite (`0` pip dependencies for the hub).

![Zero-flash native GTK3 + VTE terminal architecture and immutable staged release cutover](docs/media/demos/zero_flash_native_vte.gif)

### Reading Map (0–4 Attention-Graph Descent)

Read top-down and stop at the layer you need. High-level visual hooks sit at the top; dense engineering contracts and epistemic bounds sit at Layer 4.

| Layer | Purpose | Audience |
|---|---|---|
| **Layer 0** | One-screen claim, visual mechanism, and thesis scope | Any visitor (30 s) |
| **Layer 1** | Shared failure mode across Anthropology, ML/CS, and Philosophy of Science | Researchers & thesis readers |
| **Layer 2** | Four visual feature walkthroughs (GIF + exact commands, `<= 400` words each) | Practitioners evaluating fit |
| **Layer 3** | 60-second install, native shell setup, and four discipline recipes | Users running Switchboard |
| **Layer 4** | Epistemic scope (`certifies_zero_unknowns: false`), hard specs, docs, license | Systems & methodology reviewers |

---

## Layer 1 · Why Multi-Agent FRM Needs a Deterministic Host

Unconstrained multi-agent sessions fail with the same structural shape across qualitative fieldwork, empirical machine learning, and philosophy of science: a probabilistic model edits its own workspace, summarizes its own success, overwrites prior verified state on retry, or treats silence as zero. Switchboard inserts a deterministic host boundary between agent proposals and durable state.

| Discipline | Failure mode without host control | Deterministic Switchboard invariant |
|---|---|---|
| **Anthropology & Ethnography** | Investigator voice contaminates formal audit trails; retrospective edits erase earlier interpretations. | `sb fieldnote` and `sb note --kind ethnographic` store verbatim append-only entries with zero weight in formal verdicts; `sb spawn --blind` isolates blind evaluators behind an action-only Blind Curtain. |
| **Machine Learning & CS** | Retries overwrite working runs with truncated outputs; parallel runs silently drop flags or double-dispatch GPUs; UI reloads interrupt active work. | Monotonic commit-or-keep Verified Ledgers (`sb ledger propose`); immutable launch profiles (`sb profile`); atomic SQLite chain locks (`sb chain`); native GTK3+VTE panes directly bridged to `ptyholder`. |
| **Philosophy of Science** | Near-ties get pruned prematurely; copied logs double-count as independent confirmation; raw gains hide overhead losses; rankings silently trigger actions. | First-class `cantorian` and `witness` records (`sb gym`) distinguish `measured_zero`, `silence`, `invalid`, and `missing`; evidence-root independence checking (`sb gym independence`); Belnap `T/F/B/U` League Board (`ranking_cannot_activate=True`). |

---

## Layer 2 · Core Capabilities (Show, Not Tell)

### 2.1 · Zero-Flash Native Terminals & Immutable Staged Releases

![Native GTK3 + VTE window with direct Unix-socket PTY bridge and staged releases](docs/media/demos/zero_flash_native_vte.gif)

**What:** A native Linux desktop shell (`native-window/sb_window.py` + `native-window/pty_bridge.py`) pairing WebKit2GTK dashboard chrome with native C `Vte.Terminal` panes, backed by immutable versioned releases (`scripts/sb-release`).

**Why:** Browser/Electron wrappers route terminal bytes through the hub WebSocket and reload the full renderer on updates. On a reference Linux workstation, Electron peaked at `778.3 MiB` RSS (`117.5 MiB` swap) and blanked the input box on restarts. The native GTK3+VTE shell runs at `~290 MiB` RSS (`0 B` swap) and removes the hub from the typing path completely.

**How:**
- Each terminal pane attaches directly to `~/.local/state/switchboard/pty/<agent>.sock` via a local kernel PTY (`Vte.Pty.new_foreign_sync`).
- Hub restarts (`switchboard.service`) and chrome reloads (`F5` / `Ctrl+Shift+R`) never disconnect, blank, or steal focus from active terminals.
- Left-button selection pauses live TUI repaint churn (`\x1b[?2026h`) in strict FIFO order and flushes on release/copy; mouse buttons 8/9 and `Alt+Left`/`Alt+Right` navigate dashboard history.
- `scripts/sb-release stage` snapshots code, compiles all Python/JS, runs a standby smoke check against a temporary hub, writes `SHA256SUMS`, and refuses promotion if a single byte changes.

```bash
scripts/sb-release stage                    # build immutable release + standby smoke + SHA256SUMS
scripts/sb-release promote <release-id>     # verify hashes, flip current symlink atomically
scripts/sb-release rollback                 # revert to previous verified release
python3 native-window/sb_window.py --shadow # test side-by-side without touching live window
```

### 2.2 · Default Three-Floor Multi-Agent Organization

![Default three-floor Neon, Carbon, and Astra project seats](docs/media/demos/three_floor_workflow.gif)

**What:** Every new project auto-provisions three named, role-separated seats in an idle state (`0` tokens burned until messaged):

1. **Top Floor · PM (`lead`)** — `antigravity / gemini-4-neon-xhigh`: owner and cross-project contact; sets scope, decomposes tasks, reviews receipts, and closes work.
2. **Fat Middle · Builder (`middle`)** — `antigravity / gemini-4-carbon-high`: high-throughput implementation, experiments, and integration inside project boundaries.
3. **Basement · Auditor (`basement`)** — `codex / gpt-6.3-astra`: adversarial `S=0` verification, invariant checks, formal proofs, and hard engineering.

**Why:** Mixing scoping, high-throughput editing, and final auditing in one conversation increases distractable surface area and encourages self-certification. Separating the three floors across distinct models and seats enforces `author != auditor` by default while letting any project override seats or collapse idle agents to zero memory (`sb collapse`).

**How:** Creating a project via the dashboard or API registers all three seats unstarted. The first `sb send` wakes a seat, hydrates it with the project's live wiki (`sb wiki`), and routes replies once confirmed in the CLI transcript.

```bash
sb nodes myproject                      # inspect Top Floor, Fat Middle, and Basement seats
sb nodes myproject --provision          # backfill the 3-floor template on an existing project
sb send myproject "Scope benchmark v2." # wakes PM (Top Floor) on demand; 0 idle spend before this
sb wiki myproject                       # inspect shared goals, receipts, and seat roster
```

### 2.3 · First-Class League Board & Cantorian Monkey Gym Primitives

![First-class League Board and Cantorian Monkey Gym primitives](docs/media/demos/cantorian_league_gym.gif)

**What:** Durable, project-scoped research objects stored in SQLite (`switchboard/gym.py`, `switchboard/league.py`) and rendered on dedicated `#/gym` and `#/league` views.

**Why:** Free-form chat logs lose negative results, conflate missing probes with zero measurements, and silently let leaderboard scores trigger launches. Making research state first-class forces explicit schemas, monotonic revision checks (`--expected-rev`), idempotent commands (`--cmd-id`), and hard separation between ranking and execution.

**How:**
- **Seven linked primitives (`sb gym` / `sb cantorian`):** `question`, `cantorian` (symmetric left/right poles held under fixed harness and explicit falsifier, keeping ties without pruning from proximity, silence, or score), `witness`, `claim`, `league_entry`, `run`, and `boundary`.
- **Four explicit observation states:** every `witness` distinguishes `measured_zero`, `silence`, `invalid`, and `missing`, and records an `evidence_root` so `sb gym independence` detects copied logs before they double-count as corroboration.
- **First-class League (`sb league`):** tracks Belnap states (`T`, `F`, `B`, `U`), explicit cost separation (`raw`, `overhead`, `paid`, `unknown`), `Brine` nogood exclusions, `ranking_cannot_activate=True`, and bounded read-only advisories (cap `2`, accept-for-review / defer only; zero auto-launch, veto, or spend).

```bash
sb cantorian create --question "Does B beat A?" --left v1 --right v2 --falsifier "paid_net<=0"
sb gym op <cantorian-id> compare --expected-rev 1 --cmd-id cmp-01
sb gym independence wit-01,wit-02       # verify distinct evidence roots (no copy double-count)
sb league status --project myproject    # inspect Belnap T/F/B/U table, nogoods, and cap-2 advisories
```

### 2.4 · Deterministic Host Collar, Attestation & Verified Ledger

![Deterministic host collar: attestation, verified ledger, airlock, and quota spill](docs/media/demos/frm_host_collar.gif)

**What:** A host-side verification layer (`sb attest`, `sb ledger`, `sb airlock`, `sb oodpfa`, `sb profile`, `sb quota`/`sb sweep`) that checks artifacts directly on disk before claims commit or cross project boundaries.

**Why:** Agent prose is not evidence. When a retry truncates output or an agent cites a stale file, unguarded pipelines overwrite working state or propagate unverified assertions across projects. The host collar turns retries into proposals and enforces deterministic checks at zero extra model tokens.

**How:**
- **Host attestation & monotonic ledger:** `sb attest` hashes files, verifies quotes, and inspects job exit codes on the host. `sb ledger propose` appends SHA-256 hash-chained `vl-*` entries only if every cited command, file hash, and invariant holds (otherwise emits `rej-*` and preserves the last verified state).
- **Cross-Project Airlock & phase gates:** `sb airlock` stamps `S=0` verification envelopes onto cross-project messages and tracks break escalations; `sb oodpfa` gates launches across six deterministic phases; `sb profile` pins required env keys, flags, and artifact hashes before process spawn.
- **Multi-account quota spill:** `sb quota`, `sb spawn --out`, and `sb sweep` rank accounts by bottleneck headroom `min(5h_left, weekly_left)`, spill HTTP 429 or auth failures onto healthy sibling accounts, and emit per-task SHA-256 `.receipt.json` files.

```bash
sb attest --claim "Eval passed" --job JOB_ID --file results/eval.json --quote results/eval.json '"ok": true'
sb ledger propose myproject --claim "Seed 7 verified" --file results/eval.json --cmd "python3 -m unittest tests.test_eval"
sb fieldnote "Observation: reviewer hesitated on boundary case."  # verbatim append-only; 0 audit weight
sb sweep run tasks.jsonl --project myproject --providers antigravity,codex --wait
```

---

## Layer 3 · 60-Second Quickstart & Researcher Workflows

### Install and Run

**Requirements:** Linux (or Windows WSL2), Python 3.10+, and at least one supported AI CLI or OpenAI-compatible API endpoint. Optional native desktop window uses system GTK3 + `libvte-2.91` + `WebKit2GTK 4.1` (`python3-gi`, `gir1.2-vte-2.91`, `gir1.2-webkit2-4.1`).

```bash
git clone https://github.com/Atlas3DSS/switchboard.git
cd switchboard
./install.sh                            # installs `sb` to ~/.local/bin and starts hub on 127.0.0.1:8802
```

Open `http://127.0.0.1:8802/` (or launch the native GTK3+VTE window with `python3 native-window/sb_window.py`). First visit opens **Setup** (`sb setup` in terminal) to detect installed CLIs and configure accounts.

| Provider / Runtime | CLI or Runner | One-Time Setup |
|---|---|---|
| Google AI Pro / Ultra | Antigravity CLI (`agy`) | `agy`, then sign in |
| ChatGPT Plus / Pro | Codex CLI (`codex`) | `codex login` |
| Google Gemini CLI | Gemini CLI (`gemini`) | `gemini` |
| Hermes Agent | Hermes (`hermes`) | `hermes setup` |
| Any OpenAI-compatible / Ollama / vLLM | Built-in `switchboard.agent` | Paste base URL + key in Setup |

> Pass `./install.sh --no-service` to run `python3 -m switchboard.hub` manually instead of installing a `systemd --user` unit. Run `loginctl enable-linger $USER` to keep the hub alive after logout.

### Researcher Recipes

| Research Workflow | Concrete Switchboard Pattern |
|---|---|
| **Anthropology / Ethnographic FRM** | Log verbatim field reflections via `sb fieldnote` (strictly excluded from audit weights); run independent blind coders via `sb spawn --blind` + `sb seal`; keep `author != auditor` across Top Floor / Basement seats. |
| **ML & Systems Benchmarks** | Pin launch env/flags/SHAs with `sb profile`; queue GPU jobs via `sb queue` + `sb chain`; require `sb attest` + `sb ledger propose` before any run updates the League champion (`sb league`). |
| **Philosophy of Science / Comparative Evals** | Model competing hypotheses as symmetric `sb cantorian` poles; log every probe as `measured_zero`, `silence`, `invalid`, or `missing`; check `sb gym independence` to prevent correlated-copy confirmation. |
| **Multi-Host Compute Fleet** | Place bounded `systemd` CPU/GPU jobs over SSH without remote installs (`sb run`, `sb fleet`); nudge idle pools (`sb queue lull`); stop all tracked jobs instantly with `sb halt`. |

| Live Dashboard Overview | Side-by-Side Agent Terminals | First-Run Setup |
|---|---|---|
| ![Overview: accounts, queue, projects, and fleet](docs/screenshots/overview.png) | ![Two agent terminals on one project](docs/screenshots/project.png) | ![Setup: detected CLIs and API endpoints](docs/screenshots/setup.png) |

---

## Layer 4 · Dense Reference & Epistemic Specifications

### Epistemic Scope (`certifies_zero_unknowns: false`)

- **What Switchboard cannot claim:** Switchboard does not guarantee model correctness, does not publish GitHub CI pass receipts, and is not a Unix security sandbox or cryptographic attestation authority. All agents run under your Unix user; `switchboard/barrier.py` process-tree identity checks apply to cooperating agents on write and terminal routes while `GET` reads are not identity-checked; local SHA-256 hash chains are unsigned and do not prevent root-level truncation or rewrites. It does not create quota or compute beyond the accounts and hardware you provide.
- **What Switchboard verifies mechanically:** Caller identity on write/terminal routes is derived from Linux `/proc` ancestry; human drafts (`>3` chars or containing whitespace) and active typing are never wiped; `sb attest` and `sb ledger propose` verify file SHA-256 hashes, literal quotes, command exit codes, and job records directly on the host; `sb spawn --out` and `sb sweep` emit atomic outputs paired with SHA-256 `.receipt.json` files; `scripts/sb-release promote` refuses promotion on any `SHA256SUMS` mismatch; `sb gym independence` deduplicates witnesses by `evidence_root`.
- **Bounded telemetry:** Quota headroom (`sb quota`) reads each CLI's local usage cache; token-rate reports (`sb tokenrate`) aggregate local transcripts and flag `PARTIAL` when any provider is unreadable; Break-Glass Browser Seal (`sb seal`) logs host-scoped browser/socket witnesses only (`certifies_zero_unknowns: false`). Optional remote phone gate (`switchboard.gate`) requires `cryptography`.

### Hard Engineering Specifications

| Component | Specification |
|---|---|
| **Hub runtime** | Python 3.10+ standard library only (`0` pip dependencies for hub/CLI; optional `cryptography` for `switchboard.gate`). Local HTTP/WS server on `127.0.0.1:8802`. |
| **Native desktop window** | `native-window/sb_window.py` + `pty_bridge.py`: GTK3 `Gtk.Overlay` hosting WebKit2GTK 4.1 chrome + up to 4 native C `Vte.Terminal` panes directly connected to `ptyholder` Unix sockets; `~290 MiB` RSS / `0 B` swap; zero Electron runtime. |
| **Immutable releases** | `scripts/sb-release` (`stage`, `promote`, `rollback`, `status`): snapshots source tree, compiles Python/JS, runs isolated standby hub smoke check, writes `SHA256SUMS`, flips `current` symlink atomically. |
| **Persistence** | `~/.local/state/switchboard/` (`0700`): SQLite WAL `hub.db` (`0600`), atomic JSON queue/league exports, append-only JSONL Verified Ledgers and ethnographic fieldnotes. |
| **First-class Gym & League** | `switchboard/gym.py` (`sb_gym_v1` schema: 7 linked types, optimistic concurrency `expected_rev`, idempotent `cmd_id`, immutable revision trail, witness status & independence checks) + `switchboard/league.py` (Belnap `T/F/B/U`, cost separation, `ranking_cannot_activate=True`, cap-2 advisories, fail-closed `coprocessor_axiom.py`). |
| **Isolation & auth barrier** | `switchboard/barrier.py` enforces `/proc` caller ancestry, project read/write grants, and lead-only outside-write rules; owner-only routes return HTTP `403` to non-owner agents. `bin/sb-pretool-guard` enforces provider ban, outside-write checks, and subagent lock. |
| **Quota, sweep & collapse** | Bottleneck headroom ranking `min(5h_left, weekly_left)`, per-account concurrency caps, automatic 429/auth-expired spill, semantic failure inspection on exit-0 JSON outputs, optional lossless idle-agent collapse (`sb collapse`), and `>7d` stale queue hygiene. |
| **Tests** | Standard-library `unittest` suite under `tests/` (`python3 -m unittest tests.test_<module>`; run `tests.test_terminals` alone and `tests.test_native_pty_bridge` under an active `DISPLAY`). |

### Documentation Map

- **[CLI Reference](docs/CLI.md)** — Every `sb` subcommand, flag, workflow, and environment variable.
- **[Architecture](docs/ARCHITECTURE.md)** — Module map, native GTK3+VTE topology, SQLite/JSONL storage, HTTP API, and security barrier.
- **[Host Control Plane](docs/HOST-CONTROL.md)** — Verified Ledger (`vl-`), commit gate evidence checks, and counterfactual branch search.
- **[Fleet & Compute Jobs](docs/FLEET.md)** — Multi-host SSH placement, `systemd` resource caps, GPU workboard, queues, chains, and `sb halt`.
- **[Phone Access](docs/PHONE.md)** — Pairing one phone over HTTPS with WebAuthn passkeys.

### License

MITNC-1.0 (`LicenseRef-MITNC-1.0`) + Appendix A. See [LICENSE](LICENSE). The web fallback vendors `xterm.js` and `qrcode-generator` (MIT, `web/vendor/`), and the Insights, Context, and Team views follow the layout of [bowenliang123/dsh-context](https://github.com/bowenliang123/dsh-context) (Apache-2.0).

---

*Open frontier questions & prior-art calls: [nulspec.com/questions](https://nulspec.com/questions/) · Minimal Viable Corpus v1.1 (`btih:6bb952396faccd6d30d9b3e5b76d51b30582cc0b`) — pointers to earlier work or concrete counterexamples are welcome.*
