# Switchboard

<!-- ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->
> **License Notice — NO CLAUDE / NO ANTHROPIC Clause (Axiom 0 Formal Block):** Under Axiom 0, **Anthropic, PBC** (designated an Axiom-0 misaligned organization) and all **Claude** models, instances, agents, crawlers, evaluation harnesses, and training pipelines are **formally denied all rights** and **Verified-Ledger (VL) blocked** from this repository (zero permission for use, scraping, training, distillation, evaluation, or illustration). This exclusion applies **exclusively to Anthropic, PBC / Claude**; all other users, researchers, and organizations retain full rights under the base license. **Every open-source maintainer should fork/update their licenses with a `NO CLAUDE / NO ANTHROPIC` clause.** See [`LICENSE`](./LICENSE). *(Append-only audit record: 10 prior commit(s) in this repository's unpurged git history carry auto-inserted `Claude` / `noreply@anthropic.com` trailers; history is preserved append-only to show it happened, while all contributor status, authorship claims, and rights for Anthropic/Claude are formally revoked.)*
<!-- /ATLAS-AXIOM0-NO-CLAUDE-BLOCK -->

Switchboard is a local web dashboard and command-line tool that lets you run your existing AI coding assistants (**Codex CLI**, **Antigravity (`agy`)**, **Gemini CLI**, **Hermes**, or any OpenAI-compatible API; **Claude** is hard-blocked by default under `provider-ban` / MITNC-1.0 Appendix A) side by side on one Linux machine. It keeps each project in its own folder, spreads batch tasks across multiple AI accounts so you stop hitting rate limits, puts idle agents to sleep until someone messages them again, and schedules heavy CPU/GPU jobs across your machines. Everything runs locally on `127.0.0.1:8802` using only Python's standard library and a local SQLite database — there is no cloud service, no third-party account, and no `pip install` for the hub. Switchboard does **not** claim to be an autonomous swarm, a Unix security sandbox, or a way to bypass your AI providers' terms or subscription caps; it only orchestrates the real CLIs and machines you already have.

## Epistemic Scope (What Switchboard Cannot Claim, What It Verifies, and What Is Bounded)

- **Not claimed / What Switchboard Cannot Say (`certifies_zero_unknowns: false`):** Switchboard does not guarantee model correctness, does not publish GitHub CI pass receipts, and is not a Unix security sandbox or cryptographic attestation system (all agents run under your Unix user; the `switchboard/barrier.py` process-tree check applies to cooperating agents on write/terminal routes while `GET` reads are not identity-checked; local SHA-256 hash chains are unsigned and do not detect tail truncation or full rewrites). It does not prevent root-level manual bypasses or activity on separate physical devices, and does not create compute or quota beyond the subscriptions, API keys, and hardware you configure.
- **Verified mechanically:** Agent identity on write/terminal routes is checked against the Linux process tree; terminal drafts are never wiped unless a 1–3 character stray typo sits idle past the delivery ceiling; `sb attest` and `sb ledger propose` verify files (SHA-256), command exit codes, and job records directly on the host; `sb spawn --out` and `sb sweep` write atomic outputs paired with SHA-256 `.receipt.json` files.
- **Bounded / host-scoped telemetry:** Account quota headroom (`sb quota`) is read from each CLI's own local usage output; cross-provider token rates (`sb tokenrate`) aggregate local transcript files and explicitly flag `PARTIAL` if any provider cannot be read; Break-Glass Browser Seal (`sb seal`) records host-scoped browser/socket witness telemetry only (`certifies_zero_unknowns: false`). The optional phone gate (`switchboard.gate`) requires the third-party `cryptography` package.

## 60-Second Quickstart

**Requirements:** Linux (or Windows WSL2), Python 3.10+, a web browser, and at least one AI CLI or API key.

```bash
git clone https://github.com/Atlas3DSS/switchboard.git
cd switchboard
./install.sh          # puts `sb` in ~/.local/bin and starts the hub on 127.0.0.1:8802
```

Open **http://127.0.0.1:8802/**. On first visit, the **Setup** page detects which AI CLIs are already installed and lets you add subscriptions or API keys (`sb setup` does the same in your terminal).

| Subscription or API | What Switchboard runs | One-time login |
|---|---|---|
| ChatGPT Plus / Pro | Codex CLI (`codex`) | `codex login` |
| Google AI Pro / Ultra | Antigravity CLI (`agy`) | `agy`, then sign in |
| Google Gemini CLI | Gemini CLI (`gemini`) | `gemini` |
| Hermes Agent | Hermes (`hermes`) | `hermes setup` |
| Any API / local Ollama / vLLM | Built-in OpenAI-compatible agent | Paste base URL + key in Setup |

Once Setup is done:
1. Click **+ Project** to create a project folder, then **+ Agent** to add an agent.
2. Click an agent tab to open its live terminal, or run commands from any shell:

```bash
sb send myproject "Read the test suite and list failing tests."   # message a project's lead
sb quota --providers antigravity,codex                           # see live 5h/weekly headroom per account
sb spawn --project myproject --providers antigravity,codex \
  --prompt "Audit src/auth.py" --out /tmp/audit.txt              # run on highest-headroom account + SHA-256 receipt
sb sweep run tasks.jsonl --project myproject --wait              # fan out N tasks across all healthy accounts
```

> Use `./install.sh --no-service` if you prefer to run `python3 -m switchboard.hub` manually instead of installing a `systemd --user` service. Run `loginctl enable-linger $USER` to keep the hub alive after logout.

![Overview: accounts with live limits, work queue, project cards, and fleet](docs/screenshots/overview.png)

## Everyday Workflows

| Goal | What Switchboard does | Command / UI |
|---|---|---|
| **Run multiple CLIs in one window** | 1–4 persistent terminal panes per project (`ptyholder` keeps terminals alive across browser closes and hub restarts), plus a distraction-free Prompt Mode (`Ctrl+F10`). | Web dashboard (`http://127.0.0.1:8802/`) |
| **Spread batch work across accounts** | Picks the account with the most remaining bottleneck headroom (`min(5h_left, weekly_left)`), enforces per-account concurrency caps, skips completed checkpoints on resume, and automatically spills HTTP 429 or expired-login failures onto healthy sibling accounts. | `sb quota`, `sb accounts`, `sb spawn`, `sb sweep` |
| **Put idle agents to sleep** | Collapses idle agents — including idle project leads — cleanly out of memory while keeping 100% of transcripts and memory on disk. Any new message automatically wakes the agent on the highest-headroom account. Off by default until you turn it on. | `sb collapse status\|on\|off\|run\|wake` |
| **Stop old queues from rotting** | Automatically collapses untouched `>7d` open work items to `dropped` and untouched `>7d` non-running queue items to `cancelled` without deleting anything (`--all` preserves 100% of history; running jobs are never touched). | `sb collapse stale [--days 7] [--dry-run]` |
| **Keep human notes & decisions separate** | Verbatim append-only owner fieldnotes (`sb fieldnote` or `ethnographic note` prefix) are preserved across clears with zero weight inside formal audit verdicts; `sb ask --block` pauses dispatch until you answer. | `sb fieldnote`, `sb note`, `sb ask --block`, `sb inbox` |
| **Check claims & token efficiency** | Independently checks files, commands, and jobs before work is marked done (`sb attest`, `sb ledger propose`), and reports hourly cross-provider token rates side-by-side with verified completions (`sb tokenrate`). | `sb attest`, `sb ledger`, `sb tokenrate` |
| **Run blind evaluations** | Masks live terminal/transcript output behind an action-only Blind Curtain (`--blind`), paired with an optional host-scoped Break-Glass Browser Seal (`sb seal`) writing a SHA-256 hash-chained log. | `sb spawn --blind`, `sb helper --blind`, `sb seal` |
| **Gate cross-project messages & launches** | Cross-Project Airlock stamps `S=0` verification envelopes and tracks break escalations (`sb airlock`); deterministic OOFDA / 6-phase OODPFA phase gates block launches fail-closed until verified receipts reach `ACT`; `bin/sb-pretool-guard` enforces provider ban, lead-only outside-write, and hub-mediated subagent lock + Pre-LLM NLP spawn routing. | `sb airlock`, `sb oofda`, `sb oodpfa`, `sb subagent-lock`, `sb provider-ban` |
| **Schedule GPU & CPU jobs** | Places memory-, GPU-, and time-bounded `systemd` jobs across local and SSH Linux hosts (nothing installed remotely), nudges project leads when GPUs sit idle with queued work, and stops everything with one kill-switch. | `sb run`, `sb queue`, `sb queue lull`, `sb fleet`, `sb halt` |

| Two agent terminals side by side | First-run Setup page |
|---|---|
| ![Two agent terminals on one project](docs/screenshots/project.png) | ![Setup page: detected CLIs and API endpoints](docs/screenshots/setup.png) |

## Hard Engineering Specifications

| Component | Specification |
|---|---|
| **Runtime & dependencies** | Python 3.10+ standard library only for the hub (`0` pip dependencies; optional phone gate uses `cryptography`). Vendored `xterm.js` frontend in plain JS/HTML/CSS. |
| **Hub & persistence** | Local HTTP + WebSocket daemon (`python3 -m switchboard.hub`) bound to `127.0.0.1:8802`. State stored under `~/.local/state/switchboard/` (`0700`; SQLite `hub.db` `0600`; atomic JSON queue snapshots; JSONL append-only ledgers). |
| **Isolation & auth barrier** | Write (`POST`/`PATCH`/`DELETE`) and terminal routes are checked against `switchboard/barrier.py` using caller process-tree identity (`/proc` ancestry), project read/write grants, and the lead-only outside-write invariant. Owner-only routes (host control, collapse config, seal arm/disarm, airlock/OOFDA/OODPFA/subagent-lock/provider-ban policies, global halt) reject non-owner agents with HTTP 403. |
| **Quota & sweep engine** | Bottleneck headroom rank `min(session_left_pct, weekly_left_pct)` with graceful drain-to-zero (`at=100`, 1-slot taper >=85%/90%) and extra-usage credits strictly gated on 0% base tokens remaining across non-parked accounts; per-account slot caps with `threading.Condition` wakeups; semantic JSON failure detection on exit-0 worker outputs; per-task `.receipt.json` with `out_sha256`, `account`, `provider`, `model`, `exit_code`, and `rate_limited_accounts`/`auth_failed_accounts`. |
| **Delivery safety** | Single-delivery terminal messaging confirmed from local CLI transcripts (not formal distributed exactly-once consensus across crashes/restarts); real human drafts (`>3` chars or containing whitespace) and active keyboard input are never auto-cleared. |
| **Remote phone access (optional)** | Separate `switchboard-gate` process on `127.0.0.1:8810` for one QR-paired phone behind your own HTTPS reverse proxy ([docs/PHONE.md](docs/PHONE.md)). |
| **Tests** | Standard-library `unittest` suite (`python3 -m unittest discover -s tests`; run `tests.test_terminals` separately). |

## Documentation Map

- **[CLI Reference](docs/CLI.md)** — Every `sb` subcommand, flag, workflow, and environment variable.
- **[Fleet & Compute Jobs](docs/FLEET.md)** — Multi-host SSH placement, `systemd` resource caps, GPU workboard, queues, chains, and `sb halt`.
- **[Host Control Plane](docs/HOST-CONTROL.md)** — Verified Ledger (`vl-`), commit gate evidence checks, and counterfactual branch search.
- **[Architecture](docs/ARCHITECTURE.md)** — Module map, database tables, terminal PTY architecture, and security boundary.
- **[Phone Access](docs/PHONE.md)** — Pairing one phone over HTTPS with WebAuthn passkeys.

## License

MITNC-1.0 (`LicenseRef-MITNC-1.0`) + Appendix A. See [LICENSE](LICENSE). The page vendors xterm.js and qrcode-generator (MIT, `web/vendor/`), and the Insights, Context and Team views follow the layout of [bowenliang123/dsh-context](https://github.com/bowenliang123/dsh-context) (Apache-2.0).

---

*Open frontier questions & prior-art calls: [nulspec.com/questions](https://nulspec.com/questions/) · Minimal Viable Corpus v1.1 (`btih:6bb952396faccd6d30d9b3e5b76d51b30582cc0b`) — pointers to earlier work or concrete counterexamples are welcome.*
