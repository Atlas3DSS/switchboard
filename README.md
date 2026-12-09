# Switchboard

## What We Cannot Say

- `certifies_zero_unknowns: false`.
- **No public CI verification at commit `08f36969`:** This repository has no `.github/workflows` CI configuration and publishes no automated test logs or pass receipts. The 47 `tests/test_*.py` modules, `tests/zero_chrome_test.py`, and 11 `tests/ui/ui_*.mjs` browser checks exist in the tree but have not been CI-verified on GitHub.
- **No empirical performance or reliability benchmarks:** As stated in [Limits](#limits), this repository publishes no delivery-success rates, latency figures, overnight soak mean-time-between-failures, branch-search win rates, or multi-host throughput measurements. All screenshots come from a synthetic demo instance, and guide diagrams predate the Host Control Plane.
- **Not a Unix security sandbox or cryptographic attestation system:** Every agent, commit-gate command, and branch/verify command runs unsandboxed as the owner's Unix user. The process-tree barrier (`switchboard/barrier.py`) checks write and terminal routes for cooperating agents only; HTTP `GET` reads are not identity-checked, and any same-UID local process can read `accounts.json` or modify state files. Verified Ledger (`switchboard/ledger.py`) hash chains are unsigned local JSONL files and do not detect tail truncation or full rewrites with recomputed hashes. Neither `sb attest` nor `verify_proposal` judges whether named evidence semantically establishes a claim.
- **Documentation drift against HEAD (`08f36969`):** `bin/sb` defines 51 subcommands and `switchboard/` contains 58 Python modules, including 4 subcommands (`sb checkpoint`, `sb orphans`, `sb route`, `sb stage`) and 6 modules (`switchboard/boardwatch.py`, `switchboard/colab.py`, `switchboard/orphans.py`, `switchboard/v2_checkpoint.py`, `switchboard/v2_router.py`, `switchboard/v2_stage.py`) plus recent `sb ask` / `--review-after` options that are not yet documented in this README.
- **Unpinned external dependencies and platform scope:** Vendor CLIs (`claude`, `codex`, `gemini`, `hermes`, `agy`), `vastai`, `colab`, and external `atlas-ingine` servers can change output formats, banners, transcript schemas, or API error behavior upstream without notice. Runtime support is Linux-only (`/proc`, Unix PTYs, `systemd --user` for `sb run`), the optional phone gate (`switchboard.gate` / `switchboard/phone.py`) requires the third-party `cryptography` package, `tests/test_placers.py` CPU pinning is sensitive to host load, and UI checks require headless Chromium.

## What We Can Falsify

| Claim (derived from repository files at `08f36969`) | Binary kill condition | Status |
|---|---|---|
| **Loopback-only default hub listener (`switchboard/hub.py`)**: `switchboard/hub.py` binds `ThreadingHTTPServer` to `("127.0.0.1", PORT)` with default `PORT = 8802` and restricts requests via `ALLOWED_HOSTS` and `Origin` checks. | Static inspection of `switchboard/hub.py` shows a non-loopback default bind address (e.g., `0.0.0.0`) or default port other than `8802`. | *not yet falsified* |
| **README relative links and anchors (`README.md`, `docs/CLI.md`)**: All 26 relative file/image links and 9 section anchors referenced in `README.md` resolve in commit `08f36969`. | Any relative path (`docs/*`, `examples/*`, `LICENSE`) or checked `#anchor` fails to exist in the commit tree or target Markdown headings. | *not yet falsified* |
| **README command and module coverage at `08f36969` (`bin/sb`, `switchboard/`)**: The README command table covers every `bin/sb` subcommand and `switchboard/` module shipped at commit `08f36969`. | `bin/sb` defines subcommands absent from the README table (`checkpoint`, `orphans`, `route`, `stage`) or `switchboard/` ships undocumented modules (`boardwatch.py`, `colab.py`, `orphans.py`, `v2_checkpoint.py`, `v2_router.py`, `v2_stage.py`). | *falsified* |
| **Core hub stdlib-only startup (`switchboard/hub.py`, `switchboard/phone.py`)**: Starting `python3 -m switchboard.hub` imports only Python 3.10+ standard-library modules, keeping third-party `cryptography` confined to optional phone-gate pairing/login paths in `switchboard/phone.py`. | Launching `python3 -m switchboard.hub` in a clean stdlib-only Python 3.10+ environment raises `ModuleNotFoundError` or `ImportError`. | *untested* |
| **Host Control Plane invariants (`tests/test_host_control.py`)**: All 12 tests covering SHA-256 hash-chain tamper detection for edited/reordered/mid-file-removed entries, `vl-`/`rej-` commit gating, unverified-observation exclusion, rewind revocation, rehydration, and `5→3→2→1` branch search pass. | `python3 -m unittest tests.test_host_control -v` fails any of its 12 tests or exits non-zero on Python 3.10+ Linux. | *untested* |
| **Process-tree write and terminal barrier (`tests/test_barrier.py`)**: All 19 tests covering `/proc` caller-ancestry enforcement on write and terminal routes (outside maintainer project `switchboard`) pass. | `python3 -m unittest tests.test_barrier -v` fails any of its 19 tests or permits an agent outside project `switchboard` to succeed on an owner-only route. | *untested* |
| **Full unit and headless UI suites (`tests/test_*.py`, `tests/zero_chrome_test.py`, `tests/ui/ui_*.mjs`)**: All 47 `tests/test_*.py` modules, `tests/zero_chrome_test.py`, and 11 `tests/ui/ui_*.mjs` browser checks pass on a Linux host with Python 3.10+, systemd user session, and headless Chromium. | Running the documented test loop in [Tests](#tests) or the headless UI suites exits non-zero on a supported Linux host. | *untested* |

## What We Cannot Falsify

The items below are chosen human design, scope, workflow, and licensing commitments. They carry zero weight inside formal or empirical verdicts.

- **Local-first, vendor-CLI-native architecture:** Running each vendor's real CLI inside persistent local `ptyholder` terminals on `127.0.0.1:8802` rather than building a hosted cloud service or replacing vendor CLIs with custom client wrappers.
- **Display modes and workspace layout:** Splitting the web interface into Power User Mode (default) and Zero-Chrome Prompt Mode (`Ctrl+F10`), organizing projects around four default seats (`lead`, `architect`, `tasker`, `janitor`), and adapting the Insights, Context, and Team view layout from `bowenliang123/dsh-context`.
- **Single-user trust model and operational defaults:** Treating the process-tree barrier as a boundary between cooperating agents under one Unix user rather than an OS container/VM sandbox, granting agents in project `switchboard` owner-equivalent scope, and choosing default operational thresholds (180 s delivery timeout, 120 s idle Esc wait, 95 % handoff mark, `5→3→2→1` branch stages, and default Vast.ai caps of 6 slots, $2.00/slot-hr, $10.00/hr total, $5.00 floor).
- **Licensing and asset vendoring:** Releasing Switchboard under the MIT License (`LICENSE`) and vendoring `@xterm/xterm` (6.0.0), `@xterm/addon-fit` (0.11.0), and `qrcode-generator` (1.4.4) locally under `web/vendor/` instead of loading from external CDNs.

## What Switchboard gives you

Switchboard is a local control plane and browser workspace for running multiple AI coding agents on one machine — and scheduling their compute jobs across your local and remote GPUs.

Each agent runs its vendor's real CLI (**Claude Code**, **Codex CLI**, **Antigravity CLI (`agy`)**, **Gemini CLI**, **Hermes Agent**, any OpenAI-compatible API / local Ollama/vLLM via the built-in agent, or a local **atlas-ingine** server) inside a persistent terminal managed by the hub. One plain-Python daemon on `127.0.0.1:8802` handles messaging, project isolation, verification, unattended recovery, and fleet scheduling with **zero `pip install` dependencies** for the hub (the optional phone gate requires `cryptography`) and no cloud service in the middle.

| Area | What it does |
|---|---|
| **Real CLIs, persistent browser terminals** | Run Claude Code, Codex, Antigravity (`agy`), Gemini CLI, Hermes, and API/local models side by side in 1–4 pane layouts. Detached `ptyholder` processes keep terminals alive across browser closes and hub restarts, with tear-free DEC 2026 rendering and a one-click `↻` Redraw control. |
| **Stdlib-only hub & local architecture** | Standard-library Python server (no `pip install` for the hub), plain JS + vendored xterm.js UI, single SQLite database. Runs on `127.0.0.1:8802` with optional encrypted remote access for one paired phone over HTTPS via a one-time QR code (the optional phone gate requires `cryptography`). |
| **Cooperative project isolation & team roles** | Projects get separate folders, a process-tree-verified access barrier on write and terminal routes for cooperating agents (not a Unix sandbox; `GET` reads are not identity-checked — see [Security](#security)), standard team seats (Lead, Architect, Tasker, Janitor), pinned marks, sealed ephemeral **Ghost** agents, **Summon/Fork**, and bounded **Helpers**. |
| **Single-delivery messaging & cited memory** | `sb send` types a message once into an idle terminal and confirms delivery from the session transcript (screen-confirmed on Gemini CLI; one retry only if a CLI drops a queued message — see [Messages](#messages)). Agents pull shared context on demand (`sb context`, `sb note`) and maintain a 3-layer cited project memory (`sb memory`) with pattern-based secret redaction and transcript rewind. |
| **Verified Ledger & Commit Gate** | Agents submit claims with evidence (`sb attest`, `sb ledger propose`); the hub independently checks files (SHA-256), commands (exit 0), and job records on the host, writes unsigned local SHA-256 hash-chained receipts (`vl-`; detects mid-file edits/reordering, not tail truncation or full rewrites — see [Security](#security)), carries verified state across clears/handoffs, and runs parallel `5→3→2→1` counterfactual branch search (`sb branch run`). |
| **Unattended recovery heuristics** | Detects token/quota and context exhaustion across Claude, Codex, and Antigravity so agents stop wasting pings on dead peers; auto-hands off between accounts; tracks Antigravity extra usage credits (`sb credits`) with a per-agent `⚡` opt-in toggle; auto-clears full contexts; auto-runs `/compact`; lowers unsupported XHigh settings; and auto-pokes agents stopped on transient `404`/`5xx` API errors. |
| **Multi-host GPU/CPU fleet & queues** | `sb run` places memory- and time-bounded `systemd` jobs across SSH hosts (nothing installed remotely). Includes per-project durable compute queues (`sb queue`), sequential/soak pools (`sb chain`), deterministic result ledger + runaway guards (`sb autopilot`), paired-GPU lease protection, optional budget-capped Vast.ai GPU rental (`sb vast`), and a one-command fleet kill-switch (`sb halt`). |
| **Power User Mode + Prompt Mode (`Ctrl+F10`)** | Full multi-pane dashboard (Overview, Team graph, Context trace, Insights token/cost ledger, Owner Inbox) plus a distraction-free **Zero-Chrome Prompt Mode** with live streaming, optional local voice input, and an `L`-key Verified Ledger strip. |

## How a request moves

```mermaid
flowchart TD
    owner["Owner: web page, shell, paired phone"]
    subgraph hub["Hub on 127.0.0.1:8802"]
        core["Messages, queues, inbox"]
        gate{"Commit gate"}
        ledger[("Verified Ledger")]
        rejected[("Rejected proposals")]
    end
    agents["Agents: vendor CLIs in terminals"]
    fleet["Fleet: this machine and ssh hosts"]

    owner -->|"1 request"| core
    core -->|"2 typed once when idle"| agents
    agents -->|"3 sb commands"| core
    core -->|"4 bounded job"| fleet
    fleet -->|"job result"| core
    agents -->|"5 proposal with evidence"| gate
    gate -->|"all checks pass"| ledger
    gate -->|"a check fails"| rejected
    ledger -->|"6 verified state for new work"| agents
    core -->|"7 replies and questions"| owner
```

1. The owner types a request on the web page or runs `sb send`. A paired phone uses the [phone gate](#phone).
2. The hub stores the message and types it once into the target agent's terminal when that terminal is idle.
3. The agent works in its project folder and calls `sb` to message other agents, read shared context, queue work,
   launch a job, or ask the owner a question.
4. `sb run` has the hub place a job on a fleet host as a systemd unit with memory and runtime limits.
5. An agent submits a proposal that names its evidence. The commit gate checks the evidence on the host. When every
   check passes, entries go into the Verified Ledger. When one fails, the proposal goes into a separate log.
6. A new task, a new helper, and a session that starts after a clear or an account move each begin with the ledger's
   current verified state, when there is any.
7. Replies, questions and notices reach the owner on the page and in the Owner Inbox.

![Why Switchboard: the vendors' own CLIs side by side, projects kept apart, compute scheduled and bounded, and unattended running](docs/media/why_switchboard.png)

![Overview: the work queue, accounts with their limits, and project cards with their agents](docs/screenshots/overview.png)

Every screenshot is a demo instance with made-up projects, hosts and conversations. The guide images were drawn
before the Host Control Plane existed; where an image and this text differ, the text is current.

## Install and first run

Requirements: Linux, or Windows with the Windows Subsystem for Linux (WSL2). Python 3.10 or newer. A browser. The hub
needs no Python packages. systemd user services run the hub and the jobs that `sb run` starts.

```bash
git clone https://github.com/Atlas3DSS/switchboard.git
cd switchboard
./install.sh            # links sb into ~/.local/bin and starts the hub as a systemd user service
```

Open **http://127.0.0.1:8802/**. The first visit opens **Setup**. `sb setup` asks the same questions in a terminal,
except for the Antigravity CLI, which is added on the Setup page.

1. **Subscriptions.** Tick the ones you have. Each runs through that vendor's CLI, which you install and log in to
   once. The page shows what is already installed and logged in.

   | You have | Switchboard runs | Install | Log in once |
   |---|---|---|---|
   | Claude Pro or Max | Claude Code | `curl -fsSL https://claude.ai/install.sh \| bash` | `claude`, then `/login` |
   | ChatGPT Plus, Pro or Business | Codex CLI | `npm install -g @openai/codex` | `codex login` |
   | Google account | Gemini CLI | `npm install -g @google/gemini-cli` | `gemini` |
   | Hermes Agent | Hermes Agent | see [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) | `hermes setup` |
   | Google AI Pro or Ultra | Antigravity CLI (`agy`) | see Google's Antigravity page | `agy`, then sign in |

2. **API keys.** An application programming interface (API) key runs on the built-in agent, which needs nothing else
   installed. Each key is tested when you add it. The presets are Anthropic (`https://api.anthropic.com/v1/`),
   OpenAI (`https://api.openai.com/v1`), Google Gemini (`https://generativelanguage.googleapis.com/v1beta/openai/`),
   OpenRouter (`https://openrouter.ai/api/v1`), and any OpenAI-compatible endpoint that serves `/chat/completions`,
   for example `http://localhost:11434/v1` (Ollama).

3. **Defaults.** Pick where new project folders go (default `~/switchboard-projects`).

Then make a project (**+ Project**), add an agent to it (**+ Agent**, choose an account), and click the agent to open
its terminal. It starts in the project's folder. Nothing launches until you open an agent or send to it.

`./install.sh --no-service` only links `sb`; start the hub yourself with `python3 -m switchboard.hub` from the
repository folder. `./install.sh --phone` also starts the phone gate. To keep the hub running after you log out, run
`loginctl enable-linger $USER`.

![Quick visual guide: install Switchboard, name your accounts, create a project, add agents, message them, watch the overview](docs/media/guide_setup_first_agents.png)

| A project: two agents side by side | First-run setup |
|---|---|
| ![Two agent terminals on one project; the tabs show which agent is lead, illustrator and architect](docs/screenshots/project.png) | ![Setup page: subscriptions detected on this machine and API endpoints](docs/screenshots/setup.png) |

## Daily use

### The page

The overview (`#/`) holds the work queue, your accounts, a card per project and the fleet. A project page holds that
project's agents as tabs and one to four terminal panes.

- **+ Project** makes a project with its own folder, four seats (lead, architect, tasker, janitor) and a wiki page
  the hub keeps current. A message sent to a project goes to its lead.
- **+ Agent** adds an agent: pick the account, model and folder, or give a session id to resume. Tick **Ghost** for
  an agent sealed to its own task: it reads no project context, memory or other agents, and its records are erased
  when you remove it.
- On a pane, three marks pin an agent as lead, illustrator or architect, a **`⚡` Extra Usage Credits** toggle
  (Antigravity agents, owner-only) controls whether that specific agent may spend paid account AI credits when free
  quota runs out, **attest** requires it to back any report of finished work with `sb attest`, **Context**, **Memory**
  and **Transcript** open its context trace, memory files and rewind tool, and **`↻`** forces a clean terminal redraw
  via `SIGWINCH` without sending keystrokes or interrupting a running turn.
- Along the top of a project: **Summon** (a side agent, optionally a fork of the focused agent's conversation),
  **+ Shell**, **Read out / Write out**, **Queue**, **Team**, **Insights**, **Memory**, **Shared**, **Sources** and
  **Kill project**, which removes the project's agents, conversations and hub records and leaves its files.

### Prompt Mode and Power User Mode

The page has two display modes because two kinds of work need different screens. In Prompt Mode the prompt is the
interface and the agents do the work. Power User Mode keeps every control on screen so a person can author, inspect
and override directly; it is the mode for direct human authorship, the default, and what the rest of this README
describes.

**Switching.** Ctrl+F10 toggles between the modes from anywhere on the page, including inside a terminal pane. The
handler matches Ctrl plus F10 with no other modifier, so F10 alone does nothing. The top bar button **just create**
enters Prompt Mode. In Prompt Mode, resting the pointer in the top-right corner for 300 ms shows an **all tools**
button that returns, and so does typing `all tools`, `power user`, `open switchboard` or `show all tools` as the
whole prompt. Returning puts the focus back where it was.

**Prompt Mode** hides everything else on the page: the top bar, the project pages, the terminal panes and pop-up
notices. Agents keep running; only their display is hidden. What remains is the conversation and one input bar.

- Type a request and press Enter (Shift+Enter adds a line). Paste or drop files to attach them as references.
- The microphone button records until it is clicked again. The hub sends the audio to the local atlas-ingine
  server for transcription and submits the text that comes back. Without that server nothing is sent.
- A prompt that starts with `@agent` or `project:` goes to that agent or to that project's lead. Any other prompt goes
  to a local [atlas-ingine](https://github.com/Atlas3DSS/atlas-ingine) server when one answers. When none answers, a
  request for generated media gets a one-line notice, and any other prompt goes to the lead of the project the page
  was on, or of the project named `switchboard`.
- The reply appears in the conversation as it is written: the local server streams it, and for a Switchboard agent
  the hub re-reads the agent's transcript about every 1.5 seconds. Escape, pressed in the input while a turn is
  running on the local server, cancels that turn.
- Each reply is recorded as a checkpoint in the `omni` ledger scope. A reply from a Switchboard agent is marked
  as citing a receipt (`cites <id>`) only when it cites a non-revoked verified `vl-` receipt in that agent's project
  ledger, or one of the agent's own passing `att-` receipts from the last 6 hours; the receipt id is shown beside the
  agent's name. The mark means the reply cites a receipt the hub issued, not that the hub checked the reply. A reply
  from the local server is recorded as unverified.
- A branch search run through the hub while Prompt Mode is open shows a card in the conversation: its stage, how
  many branches pass and the best score, then the winner and the receipt.
- The bar shows at most one waiting decision or blocked-agent notice, the oldest, with its answer buttons, and one
  line while a fleet halt is raised. A status pill appears only while a turn runs or the microphone records.
- The L key shows or hides the Verified Ledger strip along the bottom edge, when the focus is not in a text field
  and no Ctrl, Alt or Meta key is held. Escape hides it. Resting the pointer on the bottom edge, or typing
  `show ledger`, `show my history` or `verified ledger`, also shows it. The L key does nothing in Power User Mode.
  The Space key, outside a text field, puts the focus in the input.

The strip shows three things. A badge names the ledger scope, the result of the chain check (`SHA-256 OK` or
`TAMPERED`, checking both the project ledger and `omni` whenever both appear in the strip), the newest sequence
number and the first 8 digits of the newest hash. Up to four recent branch searches for the page's project follow.
Then come up to 24 recent ledger entries, each with a mark for verified, cites a receipt, unverified or failed, its
type and its receipt id. The entries are those of the project the page was on, when that project has a ledger,
together with the `omni` checkpoints; otherwise the `omni` checkpoints alone. The strip updates when
`sb ledger propose` commits, an entry is revoked or a branch search advances for that project.

Prompt Mode cannot open a terminal, change an agent's account or model, show a queue or the fleet, or list the whole
inbox.

**What is remembered.** The browser's local storage keeps the last mode (`sb.ui.mode`), so the page reopens in it;
with nothing stored the page opens in Power User Mode. `?mode=prompt` or `?mode=power_user` in the address chooses
the mode for one load without storing it. The toggle key is read from `sb.key.modeToggle` (default `Ctrl+F10`); no
control on the page changes it, and `AtlasOmni.setModeKey("Ctrl+F9")` in the browser console does. The hub stores
the Prompt Mode conversation and reloads it when the mode is entered.

The atlas-ingine applications use the same two-mode layout:
[ZERO_CHROME_AGENTIC_UX.md](https://github.com/Atlas3DSS/atlas-ingine/blob/main/docs/ZERO_CHROME_AGENTIC_UX.md).

### Messages

`sb send <agent> "text"` queues a message in the hub. The hub types it into the agent's terminal once, as a paste
followed by Enter, when the screen shows the agent idle with an empty input box. The message counts as delivered when
its text appears in the session transcript and as done when a reply follows.

- A message not seen in the transcript within 180 seconds is marked failed and is not typed again. The one exception
  is a message the CLI accepted into its own queue and then lost: that one is queued a second time, once.
- The same idempotency key, or the same sender and text within 10 minutes, returns the existing message. A message
  more than 6 agent hops from the owner is refused.
- Messages that arrive while an agent works go in together as one batch that names each sender.
- A waiting message says why: the agent is paused, is in a turn, has unsent text in its input box, or shows a choice
  only the owner can make. `sb status <message-id>` and the pane's pending-messages dialog show the reason.
- When a message has waited 120 seconds behind a working Claude Code, Codex or Antigravity agent, the hub sends one
  Esc so the batch lands at the next prompt. The hub never types over unsent text or an open dialog; after 120
  seconds it pages the owner once instead.
- Mid-turn push is optional and off by default. With the `delivery.push` setting on, the hub types a waiting message
  into a busy Claude Code or Antigravity terminal at once and the CLI reads it at its next step. An accepted message
  still unread after 15 minutes gets one Esc on Claude Code and pages the owner on Antigravity. The setting is
  changed over HTTP: see [Hub settings](docs/CLI.md#hub-settings).

### Shared context, memory and helpers

Nothing is pushed into an agent's context. Each agent is told at launch that `sb context` exists. It lists the
project's agents with what each was last asked and said, and the project's notes. `sb context <agent>` shows one
agent's recent conversation, `sb context --search "words"` searches every conversation on the project, and
`sb note "text"` leaves a short note for the others.

Project memory has three layers, each citing the one below: the project's memory (at most 5,000 characters, every
line ending in its source), an outline per conversation (points under ASKED, DONE, DECIDED, OPEN and DETAILS, each
quoting the messages it came from), and the transcript on disk. A small model with no tools writes the first two when
a conversation is cleared, sits idle for 2 hours with something new, or its agent is removed. The hub drops a point
whose quote is not in the transcript and a memory line that cites nothing. Text matching known credential patterns
is redacted before it is sent, and the last 10 versions are kept.

`sb summon <agent> "task"` starts a side agent beside another. `sb helper "task"` starts a temporary helper on a
smaller model of the caller's own CLI with a deadline of 1 to 60 minutes (default 10); its result returns as a
message. An agent may have two helpers at a time and helpers cannot start helpers.

![Quick visual guide: single delivery, delivery status, pulled context, cited project memory, attested claims, the project barrier](docs/media/guide_messaging_context_memory.png)

### Checked claims and questions

`sb attest --claim "..." --job ID --file PATH --quote PATH "text"` has the hub check evidence before an agent reports
work as done. A job must exist and be running or have exited 0, and its script must not be a stub (five lines or
fewer, or text such as "placeholder" or "mock"). A file must exist and not be empty. A quote must be in its file. The
hub returns a receipt id (`att-` and 8 hex digits) that backs reports for 6 hours, or "Are you sure?" with what did
not hold. The [commit gate](#host-control-plane) is the stronger form: it records what was checked in a ledger.

Messages from Antigravity agents that claim finished work and name a job or file are checked by default (setting
`claims.providers`). A failed check sends "Are you sure?" to the sender and a note to the recipient; the hub never
blocks or edits the message. An agent with the **attest** box ticked is also asked for a receipt when it reports
completion without one. The box is off until the owner ticks it. `sb trust` lists the claims checked per agent.

Agents file decisions with `sb ask "question" --options a,b` and needs with `sb notify "text"`. The Owner Inbox groups
them by project with answer buttons, and the asking agent receives the answer as a message. A terminal waiting on a
permission or trust prompt appears in the inbox with the prompt's options.

### Running unattended

- **Out-of-tokens & out-of-context protection.** Switchboard detects quota and context exhaustion across Claude Code,
  Codex CLI, and Antigravity (`agy`) from live account usage, transcripts (`prompt too long`, usage limits), and
  on-screen quota banners. While an agent is exhausted, agent-to-agent `sb send` pings to it are refused immediately
  with the reason, reset time, and healthy peers on the project; queued delivery is held until quota or context
  recovers (while still allowing recovery slash commands like `/compact` and `/clear`); work-queue nudges skip
  exhausted agents; project routing avoids exhausted leads when a healthy peer is available; and `sb agents`,
  `sb context`, and the dashboard surface `no tokens` / `no context` badges.
- **Account handoff & extra usage credits (`sb credits`).** With more than one account of the same kind, a Claude Code
  or Antigravity agent whose account reaches 95 % of a limit moves to another account before the next message is typed
  into it, or before it is launched. An idle agent with nothing queued stays where it is. If the limit hits mid-step,
  the agent moves at once and is told to continue. A Claude Code agent under 80,000 tokens of context resumes the same
  session; a larger one, and every Antigravity agent, starts a new session with a carry-over brief containing the
  ledger state, last request, recent actions and last reply. Accounts listed as parked are never picked automatically.
  For Antigravity accounts with paid AI credits, the hub polls balances, tracks hourly burn rate, runway, and spend
  history (`sb credits`), and provides a per-agent owner toggle (`⚡` on the pane header or `sb credits --agent ID
  --on|--off`) that sets `useG1Credits` per session so only chosen agents spend extra credits.
- **Context auto-clear.** A Claude Code or Codex conversation that passes its model's context mark is cleared only at
  a pause: turn finished, empty input box, no dialog, no background shells, and nobody viewing the terminal. If a turn
  fails on `prompt too long`, delivery fails cleanly instead of deadlocking auto-clear. The old conversation is
  outlined into project memory, and the next message to the agent starts with a pointer to that outline and the ledger
  state.
- **Stuck-terminal & transient API error recovery.** An Antigravity terminal at rest is checked automatically:
  - Asks for `/compact` (or hits the prompt-size error): Switchboard types `/compact` and queues a carry-on note.
  - Unsupported XHigh thinking level (`400`): Switchboard lowers the model to High, relaunches, and resumes the last
    request.
  - Transient API errors (`404 NOT_FOUND`, `408`, `500`, `502`, `503`, `504`): Switchboard automatically pokes the
    agent to pick up where it left off (up to 3 retries within 30 minutes) before escalating to the owner inbox.
  - Other non-retryable API errors are reported in the Owner Inbox with the exact error text.
- **Rewind.** **Transcript** on a pane puts a Claude Code or Antigravity agent back to the moment before one of its
  messages: the CLI exits, the transcript is cut, and the same session resumes. Files on disk, jobs and the work
  queue stay. The same tool edits single transcript entries for Claude Code, Codex and Antigravity.
- **End of day.** `sb wrapup --close` asks every running agent to stop at a safe point, save, report and exit.
  `sb brief` prints what each active agent was asked and said, the open decisions and the work queue.

![Quick visual guide: account handoff, context auto-clear, stuck-terminal recovery and rewind, the Owner Inbox, the phone gate, Omni Prompt Mode and the views](docs/media/guide_unattended_and_phone.png)

```bash
sb send myproject "Read the README and list what is unclear."      # a project name goes to its lead
sb send tasker "Run the unit tests and report failures." --wait    # --wait prints the reply
sb status MESSAGE_ID                       # state, reply, or the reason a message is waiting
sb context --search "idempotency key"
sb memory 41 --at 7                        # message 7 of conversation 41 and its neighbours, from the transcript
sb helper "List the TODO comments under src/." --minutes 10
sb attest --claim "Load test passed at 400 rps" --job JOB_ID --file results/load.md
sb ask "The retry path can double a charge. Hold the release?" --options hold,ship
sb broadcast "Stop at a safe point and commit."                    # owner only: every running agent
sb wrapup --close && sb brief --hours 24   # owner only: end of day
```

| Team view | Inbox |
|---|---|
| ![Team view: the agent network, message counts and a cross-agent timeline](docs/screenshots/team.png) | ![Inbox: agents' questions grouped by project, with answer buttons](docs/screenshots/inbox.png) |

| Insights: tokens, cost, tools and activity | Hermes Agent next to the built-in agent |
|---|---|
| ![Insights page: billed tokens, estimated cost, tool calls and per-agent cards](docs/screenshots/insights.png) | ![A Hermes Agent terminal and a built-in agent terminal side by side on one project](docs/screenshots/hermes.png) |

## Host Control Plane

The Host Control Plane is the part of the hub that decides what counts as established on a project. An agent's
statement is a proposal. The hub checks the evidence the proposal names, on the host, and writes down only what
passed. It works the same for every agent because it looks at files, commands and job records, never at a model.
The full specification is [docs/HOST-CONTROL.md](docs/HOST-CONTROL.md); the code is `switchboard/ledger.py`,
`switchboard/claims.py` (`verify_proposal`) and `switchboard/branches.py`.

| Capability | Enforced by Switchboard, for every agent | Needs atlas-ingine (local GPU runtime) |
|---|---|---|
| Typed Verified Ledger with a SHA-256 hash chain | yes | optional integration |
| Rendering ledger state into a fixed size budget | yes | no |
| Commit gate with `vl-` and `rej-` receipts | yes | no |
| Ledger state given to a session after a clear or an account move | yes | no |
| Branch search over stages of 5, 3, 2 and 1 candidates | yes, with one shared prompt prefix | copy-on-write key-value (KV) cache branching in video memory |
| Retrieval of verified lessons across tasks, with no weight changes | yes | no |
| Local copy-on-write KV cache, thermal KV, custom quantization | no | yes |

Switchboard enforces the first six rows itself, at the level of the host and its HTTP API, for agents on any provider.
The last row is work inside an inference engine and is not in this repository. docs/HOST-CONTROL.md names the gate
the "Zero-Trust Subagent Commit Gate" and the retrieval "cross-task continual learning retrieval".

### What the Verified Ledger records

A ledger is one append-only file per scope, `ingine/ledger_<scope>.jsonl` under the state folder (mode 0600). A scope
is a project id, an agent id, or `omni` for Prompt Mode. Each line is one entry with a sequence number, the hash of
the previous entry, its own SHA-256 hash, who wrote it, the receipt it belongs to, and a type: `fact`, `constraint`,
`blocker`, `artifact` (a file path with its SHA-256 and size), `verdict` (a command or job outcome the hub checked),
`repair` (an error signature, the rule that fixed it, and the verdict that showed it), `winner`, `checkpoint`,
`supersede`, `revoke`, or `observation`. An `observation` is unverified and never appears in rendered state or in
lesson retrieval.

The code never edits or removes an entry. A correction appends a `supersede` entry and a withdrawal appends a
`revoke` entry; the current state is computed by reading the file with those applied. `sb ledger verify` recomputes
every hash and checks the sequence. It reports an edited line, a reordered line, or a line removed from the middle
of the file. [Security](#security) lists what it does not detect.

### What the commit gate checks

`verify_proposal` treats a proposal as untrusted and checks each piece of evidence it names, up to 24 of each kind:

| Evidence | Check |
|---|---|
| File (`--file PATH`) | exists, is not empty, and matches the SHA-256 when one is given as `PATH:SHA256`; the hub records the hash it computed |
| Command (`--cmd "CMD"`) | the hub runs it without a shell in the proposal's folder, for 30 seconds by default and 60 at most, and requires exit status 0 |
| Job (`--job ID`) | is in the hub's database, is not failed, stopped or still queued, did not exit non-zero, and its script is not a stub |
| Git (HTTP API only) | `HEAD` starts with an expected commit, and optionally the working tree is clean |

- **Every check passes:** the gate appends a rollup `verdict` whose id is the receipt (`vl-` and 8 hex digits), one
  `artifact` per file, one `verdict` per command and job, and the facts, constraints, blockers, repairs and winners
  the proposal declared.
- **Any check fails, or no evidence is named:** the gate appends nothing to the ledger, writes the proposal and its
  failed checks to `ingine/proposals_<scope>.jsonl` with a `rej-` receipt, and returns the failures.

An agent may propose only to the scope of its own project or its own agent id. Revoking an entry is owner only. A
helper's result reaches its parent marked `[UNVERIFIED HELPER PROPOSAL]` unless it went through the gate or cites a
`vl-` receipt that is in the ledger.

### Where verified state reaches a model

Rendered state lists constraints, facts, the last 16 artifacts, the last 10 verdicts, blockers and up to five
lessons, chosen by words shared with the task when there is one. It stops at a character budget of four times its
token setting (600 to 900 tokens at the points below). The hub puts it:

1. in front of the task when `sb dispatch` starts a new agent on a project;
2. in the brief of a helper, from its parent's project;
3. in the system message of each turn sent to the local atlas-ingine server, from Prompt Mode or for an atlas-ingine
   agent;
4. at the start of the next message after an auto-clear, with the project's passing `att-` receipts from the last 6
   hours;
5. in the carry-over brief when an account move starts a new session, with the same receipts;
6. in the shared prefix of a branch search.

Nowhere else: an ordinary `sb send` message and a Prompt Mode prompt routed to a Switchboard agent carry no ledger
state.

### What branch search does

`sb branch run` tries several candidate solutions to one task and keeps the best one that an external verifier
passed. The hub calls no model here: it runs the two commands it is given. Every branch receives the same prefix on
standard input, the rendered ledger state and the task, so a provider's prompt cache can reuse it if the branch
command sends it first. Stages run in parallel, with 5, 3, 2 and 1 branches by default and at most 6 stages of 16.
`--branch-cmd` produces a candidate in its own new folder, `--verify-cmd` grades it (exit status 0 passes, or it
prints JSON with `ok`, `score` and `error_signature`), and the best candidates of a stage, with their scores or
errors (`SB_BRANCH_FEEDBACK`), feed the next. A later candidate replaces the best passing one only with a strictly
higher score. The winner goes through the commit gate with repair rules made from the errors it resolved. When no
branch passes, nothing verified is written; the error signatures go in one unverified `observation`. Each search,
including the branches that lost, is recorded in `ingine/branches/<id>.json`.

### Commands

`SCOPE` defaults to the caller's project, or to `omni` outside an agent. Name the scope whenever an entry id follows.

```bash
sb ledger show myproject                  # chain status, entries per type, the last 15 entries
sb ledger verify myproject                # recompute every hash; exit status 1 when the chain is broken
sb ledger render myproject --max-tokens 600 --query "retry path"
sb ledger lessons myproject --query "timeout" --top-k 3
sb ledger proposals myproject             # committed (vl-) and rejected (rej-) proposals
sb ledger propose myproject --claim "Retry path fixed" \
  --file results/load.md --cmd "python3 -m unittest tests.test_retry" --fact retry.max=3
sb ledger revoke myproject ENTRY_ID --reason "replaced by the new config"     # owner only

sb branch run --scope myproject --task "Make tests/test_retry.py pass" \
  --branch-cmd "python3 $PWD/tools/try_fix.py" --verify-cmd "python3 $PWD/tools/grade.py" --stages 5,3,2,1
sb branch list --scope myproject
sb branch show SEARCH_ID
```

Branch and verify commands run in a new empty folder, so name scripts by absolute path. The other flags are in
[docs/CLI.md](docs/CLI.md#verified-ledger-and-branch-search) and the HTTP routes in
[docs/HOST-CONTROL.md](docs/HOST-CONTROL.md).

### What it does not do

- It does not judge whether the evidence proves the claim. The proposer chooses the files and commands, and the
  facts a proposal declares are recorded once its checks pass.
- It does not sandbox verification, branch or verify commands. They run as the owner's Unix user from the hub
  process, with a time limit only (60 seconds in the gate; 60 by default and 120 at most in branch search).
- It does not stop on a broken chain. `sb ledger verify` reports it and rendered state is headed `chain=TAMPERED`,
  but entries are still read and appended.
- It does not write a commit as one transaction: entries are appended one at a time, each under a lock on the scope.
- It does not remove branch folders. They stay under the folder `sb branch run` was called from.
- It changes no model weights and does no KV cache branching. Lesson retrieval is a lookup of `repair` and `winner`
  entries ranked by words shared with the query, then score, then recency.

## Fleet, jobs and queues

![Quick visual guide: the master work queue, the per-project compute queue, bounded jobs, fleet and halt, chains and the result ledger, the Vast.ai chainer](docs/media/guide_compute_queue_fleet.png)

**Master work queue (`sb work`).** One list on the overview that the owner and every agent edit, with priority,
status (todo, doing, blocked, done, dropped), owner and project. An item added with `--check 'command'` can be marked
done only when the hub runs that command and it exits 0.

**Project compute queue (`sb queue`).** Every project has one queue for work that should run, stored in the hub's
database and mirrored to `~/.local/state/switchboard/queues/<project>.json` so other programs can read it. Agents add
items with a pool, a priority (default 50, lower runs first) and a `--key` that stops a duplicate enqueue. A
fleet-manager agent or script claims the highest-priority unblocked item atomically, holds it on a lease (default 30
minutes), links the job it launches, and records the result. The hub releases expired leases and closes items whose
linked job has finished. The queue launches nothing itself.

**Jobs (`sb run`).** The one way to launch work. The hub picks a host with enough free threads, memory and graphics
card memory (VRAM) after that host's reserve, and starts the command there as a transient systemd user unit
`sb-job-<id>` with `MemoryMax` and `RuntimeMaxSec`. Defaults are 1 thread, 2 GiB and 12 hours. When nothing fits, the
job is queued with the reason and retried at every probe. After 20 minutes a job is booked at what it uses, not what
it declared. Heavy processes that did not come through `sb run` are listed as untracked. When paired with a GPU
workboard, idle lease decay checks peer GPUs belonging to the same multi-GPU job so a waiting card in a tandem/pipeline
workload is not reaped while its partner card is actively computing.

**Fleet and halt (`sb fleet`, `sb halt`).** Hosts are ssh aliases in `~/.config/switchboard/hosts.json`; with no file
the fleet is this machine. The hub probes each host every 30 seconds by piping a standard-library script through ssh,
so nothing is installed remotely. `sb halt` is owner only: it writes a HALT file on every host and stops the tracked
jobs. `sb halt --install-guards` adds systemd drop-ins that refuse to start a matching unit while the file exists, so
timers and restart loops cannot bring work back before `sb unhalt`.

**Chains and soak jobs (`sb chain`).** A pool is a named group of slots on one host. `sb chain add` queues a job on a
pool; `--after ID` or `--after-job JID` runs it after another, and `--soak` makes it a standing job that is queued
again each time it exits 0 or is preempted. The hub launches chain tasks itself, gives a failing task up to 5
attempts, and messages the agents a pool names when its queue runs low.

**Autopilot and the result ledger (`sb autopilot`).** Before a finished job's unit is collected, the hub saves the
last 120 lines of its log, hashes the output files named in its command line or log (SHA-256) and appends a record to
`results_ledger.jsonl`, a separate file from the Verified Ledger. The same loop pauses new chain launches when a disk
is nearly full and stops a job that has shown no processor, graphics card or log progress for 90 minutes, after saving
its log and waking both the owning agent and the project lead (with a live Vast instance warning if any external Vast
VM is running); adopted, protected, `--remote-driver`/`--no-stall-kill`, and jobs with an active SSH/remote child
process are never stall-killed. No model is involved in this. A fallback consults a local model only when every
Antigravity account is out of quota or the owner switches it on; that model has no tools and may choose only among
`noop`, `stop_runaway`, `retry_chain`, `resume_chain` and `page_owner`.

**Vast.ai chainer & orphan watchdog (`sb vast`).** An owner switch, off by default, that needs the `vastai` CLI and spends money. When
on, it rents graphics card (GPU) instances only while a project queue holds runnable `--pool vast` items, runs the
next compatible item on a warm instance, and destroys an instance as soon as nothing compatible is waiting. It never
changes or destroys an external instance it did not create unless opted in (`--external-max-idle-min`), counts external
instances toward the slot limit, monitors live external Vast VMs even when the chainer is off (paging the owning agent,
project lead and Owner Inbox immediately if a matching driver job stops or after 15 minutes with zero active local
`sb` jobs), and stops on `sb halt`. Its default caps are 6 slots, $2.00 per slot per hour, $10.00 per hour across all slots, a $5.00 credit
floor, 180 minutes per slot, no idle time before teardown and no warm standby; `sb vast config` changes them
([flags](docs/CLI.md#owner-only)).

```bash
sb work add "Write the load report" --check 'test -s results/load.md'   # done only if this exits 0
sb queue add "Nightly eval" --pool gpu --pri 25 --key eval-nightly -- python eval.py
sb queue claim --pool gpu --by manager-1          # a fleet manager takes the next item
sb queue start 7 --job JOB_ID                     # link the job; the hub closes the item when it ends
sb run --name eval --threads 8 --mem 16 --gpu 24 --hours 6 -- python eval.py
sb jobs show JOB_ID --log 80                      # sb stop JOB_ID stops it
sb fleet                                          # every host: free threads, memory, VRAM, jobs, untracked work
sb chain pool gpu --host host-a --min-queue 2
sb chain add --pool gpu --name sweep --soak --max-runs 20 -- ./sweep.sh
sb halt --reason "desktop is lagging"             # owner only: stop tracked jobs on every host; sb unhalt lifts it
```

Placement rules, the hosts file, halt guards and optional placement backends are in [docs/FLEET.md](docs/FLEET.md);
[examples/hosts.example.json](examples/hosts.example.json) is a starting hosts file.

![Project cards with seats and marked agents, three hosts with free threads, RAM and GPUs, and four running jobs](docs/screenshots/fleet.png)

## Phone

The hub stays on `127.0.0.1`. An optional gate (`./install.sh --phone`, or `python3 -m switchboard.gate`, port 8810)
sits in front of it and lets exactly one paired phone through over HTTPS, by Tailscale or your own domain. You pair
by scanning a QR code that is valid for 10 minutes and works once. The phone's browser makes a key that cannot be
exported and signs a fresh challenge at every sign-in. Sessions last 24 hours. Pairing another phone signs the first
one out. The gate needs the Python `cryptography` package; the hub does not. Setup: [docs/PHONE.md](docs/PHONE.md).

![The Phone dialog showing a one-time QR code that pairs exactly one phone](docs/screenshots/phone-pair.png)

## Reference

### Supported agents and accounts

| Agent | You need | Switchboard runs | Delivery confirmed by |
|---|---|---|---|
| Claude Code | Claude Pro or Max, or an Anthropic API key | `claude` in a pseudo-terminal, resumed by session id | the session transcript |
| Codex CLI | ChatGPT Plus, Pro or Business, or an OpenAI API key | `codex` in a pseudo-terminal, resumed by thread id | the rollout file |
| Gemini CLI | a Google account or a Gemini API key | `gemini` in a pseudo-terminal | the screen (the input box clears) |
| Hermes Agent | a Hermes install with its own models and providers | `hermes chat` in a pseudo-terminal, resumed by session id | its session database, read-only |
| Antigravity CLI | Google AI Pro or Ultra | `agy` in a pseudo-terminal, resumed by conversation id | its transcript log |
| Built-in agent | any OpenAI-compatible endpoint: Anthropic, OpenAI, Gemini, OpenRouter, Ollama, vLLM, LM Studio | `python3 -m switchboard.agent` in a pseudo-terminal | its own transcript |
| atlas-ingine agent | a local [atlas-ingine](https://github.com/Atlas3DSS/atlas-ingine) server on `127.0.0.1:8003` | no terminal: the hub posts each message to the server over HTTP | the hub's own transcript |

Several logins of the same CLI are several accounts. The control bar moves an agent to another account, model or
project, pauses its queue, stops it or removes it. [Limits](#limits) lists which features cover which agents.

### The `sb` command

Every agent has `sb` on its PATH and a short note about it at launch. `sb --help` prints a summary. Every command,
its flags, examples and common workflows are in [docs/CLI.md](docs/CLI.md).

| Group | Commands |
|---|---|
| Agents and projects | `sb setup`, `sb agents`, `sb projects`, `sb whoami`, `sb wiki`, `sb nodes`, `sb summon`, `sb helper`, `sb helpers`, `sb dispatch`, `sb relaunch`, `sb clear` |
| Messages and questions | `sb send`, `sb status`, `sb reply`, `sb ask`, `sb notify`, `sb inbox` |
| Context, memory and claims | `sb context`, `sb note`, `sb memory`, `sb attest` |
| Verified Ledger and branch search | `sb ledger`, `sb branch` |
| Work and compute | `sb work`, `sb queue`, `sb run`, `sb jobs`, `sb stop`, `sb adopt`, `sb fleet`, `sb chain`, `sb autopilot`, `sb credits`, `sb vast` |
| Owner only | `sb broadcast`, `sb wrapup`, `sb brief`, `sb reads`, `sb outside`, `sb sessions`, `sb resume`, `sb subagents`, `sb trust`, `sb halt`, `sb unhalt`, `sb retention`, and the switches of `sb nodes`, `sb memory`, `sb fleet`, `sb autopilot`, `sb credits` (`--price`, `--agent`) and `sb vast` |

Owner-only commands act across projects. The hub accepts them from the dashboard, a Switchboard shell pane, the
owner's own terminal or the paired phone, and refuses them from agents, except agents of the project named
`switchboard`. `sb run`, `sb queue add` and `sb chain add` take the job's command after `--`.

### Architecture

```
browser --HTTP / WebSocket--> hub (hub.py) --unix socket--> ptyholder --pty--> claude / codex / gemini / hermes / agy
   ^                           |  SQLite: hub.db                         (one holder per agent; survives hub restarts)
   +------ sb (bin/sb) --------+  session transcripts  <-- read to confirm delivery
                               |  ledger, proposal and branch files under ingine/
                               +--HTTP--> local atlas-ingine server (no terminal)
                               +--ssh--> fleet hosts: probe, systemd units sb-job-<id>, HALT file
phone --HTTPS--> your proxy --> gate (gate.py, 127.0.0.1:8810) --> hub
```

There is no build step: Python's standard library on the server, plain JavaScript and a vendored xterm.js in the
browser. State is one SQLite database plus files under `~/.local/state/switchboard`. A small holder process owns each
agent's pseudo-terminal, which is why a terminal outlives the browser tab and a hub restart. Jobs start in
`switchboard-jobs.slice` with a condition that refuses to start while the HALT file exists.

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) lists the modules under `switchboard/`, the launch command per provider
and the HTTP API. Outside the package, `bin/sb` is the command line, `install.sh` writes the
systemd user units, `web/` is the page (`app.js`, `viz.js`, `omni.js` and a vendored xterm.js), and `tests/` holds
unit tests, fake CLIs and browser checks.

### Files and environment

Accounts are in `~/.config/switchboard/accounts.json` (mode 0600: it can hold API keys), the optional fleet file in
`~/.config/switchboard/hosts.json`, and all state under `~/.local/state/switchboard/` (0700): the hub database,
terminal scrollback, ledger files under `ingine/`, job logs and the HALT file. `SB_PORT`, `SB_STATE`, `SB_HUB` and
the other environment overrides, with every path, are in [docs/CLI.md](docs/CLI.md#files-and-environment).

## Security

Enforced by code:

- The hub binds to `127.0.0.1` only and has no login. It refuses a request whose `Host` header is not a loopback name
  with the hub's port or a name in `SB_ALLOWED_HOSTS` (DNS rebinding), whose `Origin` is another site, or whose write
  is form-encoded, multipart or plain text.
- For writes and terminal connections the hub does not trust what a caller says about itself. It finds the process
  on the other end of the socket and walks up its ancestors to the agent it descends from. An agent may write only
  through the routes listed in `switchboard/barrier.py` and only inside its own project; a route not listed is owner
  only. Terminal connections are accepted only from the owner's page, terminal or phone gate.
- An agent may propose only to its own project's ledger scope, and may not revoke entries. The gate accepts a
  proposal without evidence in two cases only: from branch search, whose verifier has already graded the winner, and
  from the owner's own terminal or page when the request sets `allow_host_assert`.
- `sb ledger verify` detects an edited, reordered or removed earlier line through the hash chain.
- API keys stay in `accounts.json` (0600) and in the environment of the agents that use them; the web API returns
  only a masked hint. State folders are 0700; databases, ledger files and helper results are 0600.
- The phone gate serves only its pairing page without the paired phone's key, and turns away new attempts after 20
  failures in ten minutes from one client.
- The Vast.ai chainer is off until the owner turns it on, and rents within its [caps](#fleet-jobs-and-queues).

Depends on the operator:

- Keeping the hub's port off the network; a phone goes through the phone gate behind HTTPS.
- The permission modes of the vendor CLIs. The built-in agent asks before each command or edit unless `/auto` is on.
- Which agents sit in the project named `switchboard` (they act for the owner across all projects), what `sb reads`
  and `sb outside` open, and which hosts are in the fleet.
- Which commands a proposal names as evidence, and reading what the ledger recorded. A `vl-` receipt means the named
  checks passed, not that the work is correct.
- Installing halt guards on units that restart themselves.

Not protected:

- Every agent runs as the owner's Unix user, with the owner's files and shell. The barrier is a boundary between
  cooperating agents, not a sandbox. An agent that goes looking can read `accounts.json`, write the HALT file, call
  `systemctl`, or edit the hub's database and ledger files directly.
- Reads are not identity-checked. A GET request is attributed by the `X-Switchboard-Agent` header that `sb` sends, so
  a local process that leaves the header out reads what the owner reads, including other projects' context and
  ledgers.
- A local process the hub cannot place (no terminal, no agent above it) may still call the routes that are open to
  agents, including sending a message to an agent.
- The ledger's hash chain is not signed and has no copy outside the file. Verification does not detect removal of
  the newest entries, or a file rewritten with recomputed hashes.
- Commands named in proposals and branch searches run unsandboxed as the owner's user, and redaction in project
  memory matches known credential patterns only.

## Limits

- Linux only (it uses `/proc` and Unix pseudo-terminals). `sb run` needs systemd user services.
- Switchboard cannot read Gemini CLI's session files, so it confirms a typed message from the screen and does not
  record replies.
- Coverage by agent. Mid-turn push, account handoff and rewind: Claude Code and Antigravity. Fork with Summon and
  auto-clear: Claude Code and Codex. Out-of-tokens / out-of-context protection, ghost agents, helpers and transcript
  entry editing: Claude Code, Codex and Antigravity. Stuck-terminal recovery (auto-compact, XHigh downgrade, transient
  404/5xx auto-poke) and extra usage credits toggle: Antigravity. Gemini CLI, Hermes Agent and the built-in agent get
  a detached terminal and message delivery only, and an atlas-ingine agent has no terminal. Helpers also need a model
  whose size the hub knows. Mid-turn push is off by default.
- The memory writer needs a Claude account, the Antigravity CLI or Codex.
- `sb attest`, claim checks and the commit gate verify that named evidence exists and passes. They do not judge
  whether the work is correct.
- `sb helper` cannot attach a `verify_spec`, and `sb ledger propose` has no flag for the git check. Both are
  available through the HTTP API.
- `web/omni.js` defines a per-agent pane for atlas-ingine agents, but the page does not mount it. Prompt Mode is the
  page's surface for a local atlas-ingine server, and voice input in Prompt Mode needs that server.
- The project compute queue launches nothing by itself, except `--pool vast` items while the Vast.ai chainer is on.
  Other pools need a fleet-manager agent or script that claims items, or a chain.
- There are no performance figures. The diagrams show structure and defaults.

## Tests

```bash
python3 -m unittest tests.test_host_control -v        # ledger, commit gate, rehydration, branch search, routes
python3 -m unittest tests.zero_chrome_test -v         # Prompt Mode in headless Chromium; skipped without one
for t in tests/test_*.py; do python3 -m unittest tests.$(basename $t .py) || break; done
```

Tests keep their state in temporary folders. `tests.zero_chrome_test` is not matched by the loop and is run by name:
it starts a hub on a free port and compares screenshots of Prompt Mode at rest, after the ledger strip is shown and
hidden, and after a Ctrl+F10 round trip, using a browser from `CHROME` or the usual Chromium names.
`tests.test_terminals` drives real pseudo-terminals with a fake CLI and takes a couple of minutes.
`tests.test_placers` reads the processors in use on the machine, so its pinning case can fail on a busy host. The
launch cases in `tests.test_jobs` start and stop transient systemd user units and are skipped without a user manager;
fleet tests never raise a real HALT. The browser checks in `tests/ui/` drive a headless Chromium against a test-mode
hub whose agents run `tests/fake_cli.py`.

## License

MIT. See [LICENSE](LICENSE). The page vendors xterm.js and qrcode-generator (MIT, `web/vendor/`), and the Insights,
Context and Team views follow the layout of [bowenliang123/dsh-context](https://github.com/bowenliang123/dsh-context)
(Apache-2.0).

---

*Open frontier questions & prior-art calls: [nulspec.com/questions](https://nulspec.com/questions/) · Minimal Viable Corpus v1.1 (`btih:6bb952396faccd6d30d9b3e5b76d51b30582cc0b`) — pointers to earlier work or concrete counterexamples are welcome.*
