# Switchboard

Switchboard is a local hub that runs several AI coding agents side by side as real terminals, grouped by project, on
your own machine. Agents on a project message each other, share context and memory on demand, launch bounded jobs on
the machines you have, and keep working while you are away. The hub listens on `127.0.0.1:8802` and is plain Python
with nothing to `pip install`.

![Why Switchboard: the vendors' own CLIs side by side, projects kept apart, compute scheduled and bounded, and unattended running](docs/media/why_switchboard.png)

1. **The vendors' own CLIs, side by side on one page.** Claude Code, Codex CLI, Gemini CLI, Hermes Agent and Antigravity CLI each run as the real interactive program in a detached pseudo-terminal that outlives the browser tab and a hub restart. A built-in agent covers any OpenAI-compatible endpoint, and a native pane talks to a local atlas-ingine server. The hub imports only the Python standard library: [supported agents](#supported-agents-and-accounts), [quick start](#quick-start), [architecture](#architecture)
2. **Projects kept apart, agents inside one working together.** The hub identifies a caller from its process ancestry, so an agent acts inside its own project only. Inside a project, a message is delivered once (typed into an idle terminal and confirmed from the session transcript), context is pulled when needed and never pushed, project memory cites the conversation behind every line, and a claim of finished work is checked against the jobs and files it names: [guide](#2-messages-shared-context-memory-and-checked-claims), [commands](#sb-command-reference), [security](#security)
3. **Compute on several machines, scheduled and bounded.** One master work queue, one compute queue per project, and one launch command that places work on a host with room as a systemd unit with memory and runtime limits. Chains and soak jobs keep a pool busy, one command stops tracked work everywhere, and an owner switch rents up to six Vast.ai GPU slots under spending caps: [guide](#3-queues-jobs-the-fleet-and-rented-gpus), [workflows](#workflows)
4. **Keeps running unattended.** An agent moves to another of your accounts before a usage limit stops it, a conversation that passes its model's context mark is cleared at a pause with an outline kept, a stuck terminal is recovered or reported, and decisions wait in one inbox that one paired phone can reach over HTTPS: [guide](#4-running-unattended-and-your-phone), [limits](#limits)

## What it is

A single local daemon, the hub, serves one web page. The page shows your projects, and each project shows its agents
as terminal panes. An agent is the vendor's own command-line program, started by the hub in a pseudo-terminal that a
small holder process keeps alive. Every agent also gets a command, `sb`, for talking to the hub: sending a message to
another agent, reading shared context, queueing work, launching a job, or asking you a question.

![Overview: the work queue, accounts with their limits, and project cards with their agents](docs/screenshots/overview.png)

Every screenshot is a demo instance with made-up projects, hosts and conversations.

## Why it exists

Running several agents by hand breaks down in the same few places. Each row is something the hub does instead.

| Without a hub | With Switchboard |
|---|---|
| Agents sit in separate terminals and cannot reach each other; scripted keystrokes land twice or in the middle of a draft | `sb send` types a message once, only into an idle terminal with an empty input box, and confirms it from the session transcript |
| An agent on one project reads or changes another project's work | Each agent is confined to its project by the hub; you open read or write access per project |
| Every agent keeps its own picture of the project, and it is lost when a conversation is cleared | Shared context is read on demand, and a cited project memory is written when a conversation ends |
| "Done" is reported for jobs that never ran or files that do not exist | `sb attest` has the hub check the named job ids and files first |
| Jobs are started by hand on whatever machine the agent is on, and nobody can list or stop them | `sb run` places, bounds and tracks every job; `sb halt` stops them on every host |
| A usage limit, a full context window or a permission prompt stops an agent until someone looks | Account handoff, auto-clear, stuck-terminal recovery and the Owner Inbox |

## How to use it

Four guides follow the same order as the summary above. Each has a diagram, the matching screenshots and a block of
commands to copy.

### 1. Install it and start your first agents

![Quick visual guide: install Switchboard, name your accounts, create a project, add agents, message them, watch the overview](docs/media/guide_setup_first_agents.png)

The page has two levels. The overview (`#/`) holds the work queue, your accounts, a card per project and the fleet.
A project page holds that project's agents as tabs and one to four terminal panes.

- **+ Project** makes a project with its own folder in your workspace. Each project has four seats (lead, architect,
  tasker, janitor) and a live wiki page. A message sent to a project goes to its lead.
- **+ Agent** adds an agent: pick the account, model and folder, or give a session id to resume. Nothing launches
  until you open the agent or send to it. Tick **Ghost** for an agent sealed to its own task: it cannot read the
  project's context, memory or other agents, and every record of it is erased when you remove it.
- On a pane, three marks pin an agent as the project's lead, illustrator or architect, **attest** makes it back any
  "done" with `sb attest`, and **Context**, **Memory** and **Transcript** open that agent's context view, memory
  files and rewind tool.
- Along the top of a project: **Summon** (a side agent beside the focused one, optionally a fork of its
  conversation), **+ Shell**, **Read out / Write out**, **Queue**, **Team**, **Insights**, **Memory**, **Shared**,
  **Sources** and **Kill project**, which removes the project's agents, conversations and hub records and leaves
  its files.

| A project: two agents side by side | First-run setup |
|---|---|
| ![Two agent terminals on one project; the tabs show which agent is lead, illustrator and architect](docs/screenshots/project.png) | ![Setup page: subscriptions detected on this machine and API endpoints](docs/screenshots/setup.png) |

<details>
<summary><b>Copy-paste commands: install, list, send, summon, seats</b></summary>

```bash
git clone https://github.com/Atlas3DSS/switchboard.git
cd switchboard
./install.sh                         # puts sb on your PATH, starts the hub as a systemd user service
# open http://127.0.0.1:8802/ and add a project and an agent

sb agents                            # every agent and its state
sb projects                          # every project and its next step
sb send myproject "Read the README and list what is unclear."      # a project name goes to its lead
sb send tasker "Run the unit tests and report failures." --wait    # --wait prints the reply
sb summon lead "Review the open diff." --fork                      # a side agent with a copy of lead's conversation
sb helper "List the TODO comments under src/." --minutes 10        # a temporary helper on a smaller model

sb nodes myproject                   # the four seats and who holds each
sb wiki myproject                    # goals, last deliverable, seats and sessions
sb whoami                            # run inside an agent: who it is and what its project may reach
```

</details>

### 2. Messages, shared context, memory and checked claims

![Quick visual guide: single delivery, delivery status, pulled context, cited project memory, attested claims, the project barrier](docs/media/guide_messaging_context_memory.png)

**Messages.** `sb send <agent> "text"` queues a message in the hub. The hub types it into the agent's terminal once,
as a paste followed by Enter, when the screen shows the agent idle with an empty input box. The message counts as
delivered when its text appears in the session transcript and as done when a reply follows. A message that is not
seen there within 180 seconds is marked failed, not typed again. The one exception is a message the CLI took into
its own queue and then lost before reading it: that one is queued a second time, once. The same idempotency key, or
the same sender and text within 10 minutes, returns the existing message, and a message more than 6 agent hops from
you is refused. Messages that arrive while an agent works go in together as one batch that names each sender, with every
message in full in a file only you can read.

**Delivery status.** A queue that is not moving says why: the agent is paused, in a turn, has unsent text in its
input box, or shows a choice only you can make. The pane's pending-messages dialog and `sb status <message-id>` show
it. When a message has waited 120 seconds behind a working Claude Code, Codex or Antigravity agent, the hub sends one
Esc so the batch lands at the next prompt. Unsent text left untouched in the input box is saved to
`saved_drafts.jsonl` and cleared, and a message held behind an open dialog pages you instead of being typed.

**Mid-turn push (optional, off by default).** Claude Code and Antigravity accept a message while a turn is running.
With the `delivery.push` setting on, the hub types a waiting message into a busy terminal at once and the CLI reads
it at its next step. The message then moves through accepted, read and done. While the agent stays busy, an
accepted message has no deadline; one still unread after 15 minutes gets a single Esc on Claude Code and pages you
on Antigravity. `delivery.push_only` and `delivery.push_off` limit push to, or exclude, named agents.

**Shared context.** Nothing is pushed into an agent's context. Each agent is told at launch that `sb context` exists.
It lists the project's agents with what each was last asked and said, and the project's notes; `sb context <agent>`
shows one agent's recent conversation and `sb context --search "words"` searches every conversation on the project.
`sb note "text"` leaves a short note for the others.

**Project memory.** Three layers, each citing the one below: the project's memory (at most 5,000 characters, every
line ending in its source), an outline per conversation (points under ASKED / DONE / DECIDED / OPEN / DETAILS, each
quoting the messages it came from), and the transcript on disk. A small model with no tools writes the first two
when a conversation is cleared, sits idle for 2 hours with something new, or its agent is removed. The hub checks
the result: a point whose quote is not in the transcript is dropped, and so is a memory line that cites nothing.
Secrets are redacted before anything is sent, and the last 10 versions are kept.

**Checked claims.** `sb attest --claim "..." --job ID --file PATH` has the hub check the evidence before an agent
reports work as done. A job must exist and be running or have exited 0, and the script it runs must not be a stub;
a file must exist and not be empty. The hub returns a receipt id (`att-…`) to put in the report, or "Are you sure?"
with what did not hold. An agent with the attest box ticked is asked for a receipt whenever it reports completion
without one. Antigravity agents are watched by default.

**The project barrier.** An agent may call only the routes listed in `switchboard/barrier.py`, and only for its own
project. Every agent runs as your Unix user, so the hub does not trust what a caller says about itself: it finds the
process on the other end of the socket and walks up its ancestors to the agent it descends from. `sb reads` lets one
project read another's context and files, and `sb outside` lets a project read or write outside its folder. Agents
of the project named `switchboard` act for you across all projects.

![Team view: the agent network, message counts and a cross-agent timeline](docs/screenshots/team.png)

<details>
<summary><b>Copy-paste commands: send, context, notes, memory, attest, access</b></summary>

```bash
sb send tasker "Implement docs/retry.md and run the load test." --wait
sb status MESSAGE_ID                 # state, read time and the reason a message is waiting

sb context                           # each agent's last ask and reply, plus the project's notes
sb context architect --n 30          # one agent's recent conversation
sb context --search "idempotency key"
sb note "Decision: the cart id is the idempotency key."

sb memory                            # the project's memory, each line citing its source
sb memory 41                         # the outline of conversation 41
sb memory 41 --at 7                  # message 7 and its neighbours in full, from the transcript

sb attest --claim "Load test passed at 400 rps" --job JOB_ID --file results/load.md
```

Owner only, from the dashboard, a Switchboard shell pane or your own terminal:

```bash
sb reads myproject otherproject      # myproject's agents may read otherproject (never write)
sb outside myproject --read on --write off
sb trust                             # per agent: claims checked and how many did not hold
sb trust --require tasker            # tick tasker's attest box

# turn mid-turn push on for Claude Code and Antigravity agents
curl -s -X POST http://127.0.0.1:8802/api/settings \
  -H 'Content-Type: application/json' -d '{"delivery": {"push": true}}'
```

</details>

### 3. Queues, jobs, the fleet and rented GPUs

![Quick visual guide: the master work queue, the per-project compute queue, bounded jobs, fleet and halt, chains and the result ledger, the Vast.ai chainer](docs/media/guide_compute_queue_fleet.png)

**Master work queue (`sb work`).** One list on the overview that you and every agent edit, with priority, status
(todo, doing, blocked, done, dropped), owner and project. An item added with `--check 'command'` can be marked done
only when the hub runs that command and it exits 0.

**Project compute queue (`sb queue`).** Every project has one queue for work that should run, stored in the hub's
database and mirrored to `~/.local/state/switchboard/queues/<project>.json` so other programs can read it without
asking the hub. Agents add items with a pool, a priority (default 50, lower runs first) and a `--key` that stops a
duplicate enqueue. A fleet-manager agent or script claims the highest-priority unblocked item atomically, holds it
on a lease (default 30 minutes), links the job it launches, and records the result. The hub releases expired leases
and closes items whose linked job has finished. Every change is kept in an audit log shown by `sb queue show <id>`.

**Jobs (`sb run`).** The one way to launch work. The hub picks a host with enough free threads, RAM and VRAM after
that host's reserve, and starts the command there as a transient systemd user unit `sb-job-<id>` with `MemoryMax`
and `RuntimeMaxSec`. Defaults are 1 thread, 2 GiB and 12 hours. When nothing fits, the job is queued with the
reason and retried. Jobs are tracked under the agent that launched them (`sb jobs`, `sb jobs show <id>`, `sb stop`).
Heavy processes that did not come through `sb run` are listed as untracked.

**Fleet and halt (`sb fleet`, `sb halt`).** Hosts are ssh aliases in `~/.config/switchboard/hosts.json`; with no
file the fleet is this machine. The hub probes each host every 30 seconds by piping a standard-library script
through ssh, so nothing is installed remotely. `sb halt` is yours alone: it writes a HALT file on every host and
stops the tracked jobs, and `sb halt --install-guards` adds systemd drop-ins that refuse to start a workload while
the file exists, so timers and restart loops cannot bring work back before `sb unhalt`. Details:
[docs/FLEET.md](docs/FLEET.md).

**Chains and soak jobs (`sb chain`).** A pool is a named group of slots on one host. `sb chain add` queues a job on
a pool; `--after ID` or `--after-job JID` runs it after another, and `--soak` makes it a standing job that is
queued again each time it exits 0 or is preempted. The hub launches chain tasks itself, gives a failing task up to
5 attempts, and messages the agents a pool names when its queue runs low or its cards sit idle.

**Autopilot and the result ledger (`sb autopilot`).** Before a finished job's unit is collected, the hub saves the
last 120 lines of its log, hashes the output files named in its command line or log (SHA-256) and appends a record
to `results_ledger.jsonl`; `sb autopilot results` lists them. The same loop pauses new chain launches when a disk is
nearly full and stops a job that has shown no CPU or GPU activity for 90 minutes, after saving its log; adopted and
protected jobs are never stopped. No model is involved in any of this. A fallback consults a local model only when
every Antigravity account is out of quota, or when you switch it on. That model is given no tools and may choose
only among five actions (`noop`, `stop_runaway`, `retry_chain`, `resume_chain`, `page_owner`).

**Vast.ai chainer (`sb vast`).** An owner switch, off by default, that needs the `vastai` CLI. When on, it rents
instances only while a project queue holds runnable `--pool vast` items, runs the next compatible item on a warm
instance, and destroys an instance as soon as nothing compatible is waiting.

| Default | Value | Flag on `sb vast config` |
|---|---:|---|
| Active slots | 6 | `--slots` |
| Price per slot | $2.00 per hour | `--max-dph` |
| Price across all slots | $10.00 per hour | `--max-total-dph` |
| Credit floor | $5.00 | `--min-credit` |
| Lifetime of one slot | 180 minutes | `--ttl-min` |
| Idle teardown | 0 seconds | `--idle-s` |
| Warm standby | off | `--warm-standby` |

The chainer never changes or destroys an instance it did not create, and it counts such instances toward the slot
limit. It also stops on `sb halt`.

![Project cards with seats and marked agents, three hosts with free threads, RAM and GPUs, and four running jobs](docs/screenshots/fleet.png)

<details>
<summary><b>Copy-paste commands: work queue, project queue, jobs, fleet, chains, Vast.ai</b></summary>

```bash
# what needs doing
sb work add "Fix the retry path" --project myproject --pri 1
sb work add "Write the load report" --check 'test -s results/load.md'   # done only if this exits 0
sb work start 12 && sb work done 12

# what should run
sb queue add "Nightly eval" --pool gpu --pri 25 --key eval-nightly -- python eval.py
sb queue                             # this project's queue
sb queue claim --pool gpu --by manager-1          # a fleet manager takes the next item
sb queue start 7 --job JOB_ID                     # link the job; the hub closes the item when it ends
sb queue done 7 --summary "accuracy 0.91" --result results/eval.json

# run it now
sb run --name eval --threads 8 --mem 16 --gpu 24 --hours 6 -- python eval.py
sb jobs                              # running jobs
sb jobs show JOB_ID --log 80
sb stop JOB_ID --reason "wrong config"

# the machines
sb fleet                             # every host: free threads, RAM, VRAM, jobs, untracked work
sb fleet show gpu-box

# keep a pool busy
sb chain pool gpu --host gpu-box --min-queue 2
sb chain add --pool gpu --name sweep --soak --max-runs 20 -- ./sweep.sh
sb chain                             # pools and their queued and running tasks
sb autopilot results                 # archived job results
```

Owner only:

```bash
sb fleet add-host gpu-box --ssh gpu-box           # an alias from your ~/.ssh/config
sb halt --reason "desktop is lagging"             # stop tracked jobs on every host
sb unhalt
sb vast config --slots 2 --max-dph 1.50 --ttl-min 120
sb vast on                                         # then: sb queue add "render" --pool vast -- CMD
sb vast off --destroy
```

</details>

### 4. Running unattended, and your phone

![Quick visual guide: account handoff, context auto-clear, stuck-terminal recovery and rewind, the Owner Inbox, the phone gate, Omni Prompt Mode and the views](docs/media/guide_unattended_and_phone.png)

**Account handoff.** With more than one account of the same kind, a Claude Code or Antigravity agent whose account
reaches 95 % of a limit moves to another one at its next turn boundary: when it goes idle, before the next message
is typed, or before a stopped agent launches. If the limit hits mid-step, the agent moves at once and is told to
continue. A Claude Code agent with a small context (under 80,000 tokens by default) resumes the same session under
the other account. A larger one, and every Antigravity agent, starts a new session with a carry-over brief of its
last request, recent actions and last reply, and the old session is outlined into project memory. Accounts listed
as parked are never picked automatically.

**Context auto-clear.** A Claude Code or Codex conversation that passes its model's context mark is not cleared
mid-turn. The hub waits for a natural pause (turn finished, empty input box, no dialog, no background shells), then
types the clear command. The old conversation is outlined into project memory, and the next message to reach the
agent starts with a pointer to that outline.

**Stuck terminals.** An Antigravity terminal whose turn ends asking for `/compact` gets it typed, followed by a note
to carry on. One whose turn dies on an API error is reported in your inbox with the error text. A terminal waiting
on a permission or trust prompt appears in the inbox with the prompt's options.

**Rewind.** **Transcript** on a pane puts a Claude Code or Antigravity agent back to the moment before one of its
messages: the CLI exits, the transcript is cut, and the same session resumes from there. Files on disk, jobs and
the work queue stay. The same tool edits single transcript entries for Claude Code, Codex and Antigravity.

**Owner Inbox.** Agents file decisions with `sb ask "question" --options a,b` and needs with `sb notify "text"`.
The inbox groups them by project with answer buttons; the asking agent receives your answer as a message.

**Phone.** The hub has no login and stays on `127.0.0.1`. An optional gate (`python3 -m switchboard.gate`, port
8810) sits in front of it and lets exactly one paired phone through over HTTPS, by Tailscale or your own domain.
You pair by scanning a QR code that is valid for 10 minutes and works once. The phone's browser makes a key that
cannot be exported and signs a fresh challenge at every sign-in; sessions last 24 hours. Pairing another phone
signs the first one out. Setup: [docs/PHONE.md](docs/PHONE.md).

**Omni Prompt Mode.** Ctrl+F10 swaps the dashboard for a single input bar. A prompt that starts with `@agent` or
`project:` goes to that agent or to the project's lead, and the reply is shown under it. Other prompts go to a
local atlas-ingine server when one is running, and to a project lead when it is not.

**Insights, Team and Context.** Three views drawn as SVG in the page, with no chart library. Insights shows tokens,
estimated cost, tool calls and activity across every agent. Team shows one project's agents, the messages between
them and a timeline. Context shows what fills one agent's context window.

| The inbox: questions with one-click answers | Pair your phone with a QR code |
|---|---|
| ![Inbox: agents' questions grouped by project, with answer buttons](docs/screenshots/inbox.png) | ![The Phone dialog showing a one-time QR code that pairs exactly one phone](docs/screenshots/phone-pair.png) |

| Insights: tokens, cost, tools and activity | Hermes Agent next to the built-in agent |
|---|---|
| ![Insights page: billed tokens, estimated cost, tool calls and per-agent cards](docs/screenshots/insights.png) | ![A Hermes Agent terminal and a built-in agent terminal side by side on one project](docs/screenshots/hermes.png) |

<details>
<summary><b>Copy-paste commands: inbox, wrap-up, handoff settings, phone gate</b></summary>

```bash
# from an agent
sb ask "The retry path can double a charge. Hold the release?" --options hold,ship
sb notify "Design for sync conflicts is ready for review."
sb notify "Nightly eval finished." --info          # FYI, no action needed
sb relaunch tasker --model MODEL                   # exit a CLI and start it again on the same session
```

Owner only:

```bash
sb inbox                              # every open request, per project
sb inbox done ITEM_ID "hold"          # answer a decision; no answer dismisses or acknowledges
sb brief --hours 24                   # what every active agent was asked and said, open decisions, the work queue
sb wrapup --close                     # every running agent: stop at a safe point, save, report, exit

# move agents at 90 % instead of 95 %
curl -s -X POST http://127.0.0.1:8802/api/settings \
  -H 'Content-Type: application/json' -d '{"handoff": {"enabled": true, "at": 90}}'

# the phone gate (needs the Python cryptography package)
python3 -m switchboard.gate
tailscale serve --bg --https=443 http://127.0.0.1:8810
```

</details>

## Supported agents and accounts

| Agent | You need | Switchboard runs | Delivery confirmed by |
|---|---|---|---|
| Claude Code | Claude Pro or Max, or an Anthropic API key | `claude` in a pseudo-terminal, resumed by session id | the session transcript |
| Codex CLI | ChatGPT Plus, Pro or Business, or an OpenAI API key | `codex` in a pseudo-terminal, resumed by thread id | the rollout file |
| Gemini CLI | a Google account or a Gemini API key | `gemini` in a pseudo-terminal | the screen (the input box clears) |
| Hermes Agent | a Hermes install with its own models and providers | `hermes chat` in a pseudo-terminal, resumed by session id | its session database, read-only |
| Antigravity CLI | Google AI Pro or Ultra | `agy` in a pseudo-terminal, resumed by conversation id | its transcript log |
| Built-in agent | any OpenAI-compatible endpoint: Anthropic, OpenAI, Gemini, OpenRouter, Ollama, vLLM, LM Studio | `python3 -m switchboard.agent` in a pseudo-terminal | its own transcript |
| atlas-ingine pane | a local [atlas-ingine](https://github.com/Atlas3DSS/atlas-ingine) server on `127.0.0.1:8003` | no terminal: the hub streams the server's HTTP replies into a native pane | the hub's own transcript |

Several logins of the same CLI are several accounts. The control bar moves an agent to another account, model or
project, pauses its queue, stops it or removes it.

What the hub can do differs by agent:

| | Claude Code | Codex CLI | Gemini CLI | Hermes Agent | Antigravity CLI | Built-in agent | atlas-ingine pane |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| Detached pseudo-terminal | yes | yes | yes | yes | yes | yes | no |
| Mid-turn push | yes | no | no | no | yes | no | no |
| Fork with Summon | yes | yes | no | no | no | no | no |
| Ghost agent | yes | yes | no | no | yes | no | no |
| Auto-clear | yes | yes | no | no | no | no | no |
| Account handoff | yes | no | no | no | yes | no | no |
| Rewind | yes | no | no | no | yes | no | no |
| Edit a transcript entry | yes | yes | no | no | yes | no | no |

## `sb` command reference

Every agent has `sb` on its PATH and a short note about it at launch. `sb --help` prints the full list, and
`sb <command> --help` the flags of one command.

**Agents and projects**

| Command | What it does |
|---|---|
| `sb agents` | List agents with state, account and project |
| `sb projects` | List projects |
| `sb whoami` | Who the calling agent is and what its project may reach |
| `sb wiki [project] [--all]` | A project's live wiki: goals, last deliverable, seats, sessions |
| `sb nodes [project]` | A project's seats and who holds each |
| `sb summon <agent> "task" [--fork]` | Start a side agent beside another; `--fork` copies its conversation |
| `sb helper "task" [--minutes 10] [--model M]` | A temporary helper on a smaller model that reports back and retires (at most two per agent) |
| `sb helpers` | The caller's helpers and where their results are |
| `sb dispatch <project> "task"` | Start a new agent on a project with one task |
| `sb relaunch <agent> [--model M] [--effort E] [--provider P] [--confirm]` | Exit an agent's CLI and start it again on the same session, or on another CLI |
| `sb clear <agent>` | Start that agent's conversation over |
| `sb subagents [--model M] [--hours 72] [--agent A]` | Recent subagents and the agent or session that spawned each |

**Messages and questions**

| Command | What it does |
|---|---|
| `sb send <agent\|project> "text" [--wait]` | Type a message into that terminal once; a project goes to its lead; `--wait` prints the reply |
| `sb status <message-id>` | One message: state, read time, reply, or why it is waiting |
| `sb ask "question" [--options a,b]` | File a decision for the owner; the answer arrives as a message |
| `sb notify "text" [--info] [--project P]` | Put a need in the owner's inbox; `--info` marks it as an FYI |

**Context, memory and claims**

| Command | What it does |
|---|---|
| `sb context [agent] [--n N] [--tools]` | The project's agents (last ask and reply) and notes, or one agent's recent conversation |
| `sb context --search "words"` | Search every conversation on the project |
| `sb context --project P` | The same for a project the owner let yours read |
| `sb note "text"` | Leave a short note for the project's other agents |
| `sb memory [--n 8]` | The project's memory and the conversations on record |
| `sb memory <n> [--at M] [--around 2] [--tail N]` | One conversation's outline, or message M and its neighbours in full |
| `sb attest --claim "..." [--job ID] [--file PATH] [--quote PATH "text"]` | Have the hub check evidence before reporting work as done |

**Work and compute**

| Command | What it does |
|---|---|
| `sb work [--all] [--project P]` | The master work queue |
| `sb work add "title" [--project P] [--pri 1\|2\|3] [--agent A] [--detail "..."] [--check 'cmd']` | Add an item; with `--check`, done requires the command to exit 0 |
| `sb work done\|start\|block\|drop <n> [--note "..."]`, `sb work set <n> ...`, `sb work rm <n>` | Change an item |
| `sb queue [list] [--pool P] [--state S] [--all] [--json]` | The project's compute queue |
| `sb queue add "title" [--pool P] [--pri N] [--key K] [--after ID] [--soak] [-- cmd...]` | Add an item |
| `sb queue show <id>` | One item with its audit log |
| `sb queue next\|claim [--pool P] [--by NAME] [--lease-min 30]` | Peek at, or atomically claim, the highest-priority unblocked item |
| `sb queue start <id> [--job JID]` | Mark an item running and link a job |
| `sb queue heartbeat\|done\|fail\|release\|pause\|resume\|cancel\|retry <id>` | Move an item through its states |
| `sb run --name NAME [--host H] [--threads N] [--mem GIB] [--gpu GIB] [--hours H] [--cwd DIR] -- command` | Launch tracked, bounded work on the fleet |
| `sb jobs [--all] [--project P] [--host H] [--mine]`, `sb jobs show <id> [--log N]` | Running jobs; one job with its log tail |
| `sb stop <id> [--reason "..."]` | Stop a queued or running job |
| `sb adopt <unit\|pid> --name NAME` | Watch an existing unit as a job without relaunching it |
| `sb fleet [--json]`, `sb fleet check`, `sb fleet show <host>` | Every host with free threads, RAM and VRAM; probe now; one host in full |
| `sb chain [status] [--pool P] [--all]` | Chain pools and their tasks |
| `sb chain add --pool P --name N [--after ID] [--after-job JID] [--soak] [--max-runs K] -- cmd` | Queue a chained or standing soak job |
| `sb chain show\|pause\|resume\|cancel\|retry <id>` | Inspect or control one chain task |
| `sb chain pool <name> [--host H] [--min-queue N] [--notify a,b] [--pause\|--resume]` | Configure a chain pool and its alerts |
| `sb autopilot [status\|results\|log]` | The result ledger, guards and their audit log |
| `sb vast [status]` | The Vast.ai chainer's slots, spend and caps |

**Owner only.** These act across projects, so the hub accepts them from the dashboard, a Switchboard shell pane,
your own terminal or the paired phone, and refuses them from agents.

| Command | What it does |
|---|---|
| `sb broadcast "text" [--project P]` | Type one message into every running agent |
| `sb wrapup ["extra"] [--close] [--now]` | Every running agent: stop at a safe point, save, report |
| `sb brief [--hours 24]` | What every active agent was asked and said, open decisions, the work queue |
| `sb inbox [--project P]`, `sb inbox done <id> ["answer"]` | Open requests across projects; answer, dismiss or acknowledge one. An agent sees its own project's items and cannot answer a decision |
| `sb reads PROJECT [P2 ...] [--none]` | Let PROJECT's agents read P2's context and files, never write |
| `sb outside PROJECT [--read on\|off] [--write on\|off]` | Let PROJECT read or write outside its folder |
| `sb sessions ["words"] [--all]`, `sb resume <session-id>` | Search past sessions; reopen one as an agent |
| `sb nodes PROJECT --set ROLE --agent A`, `--pickup ROLE`, `--fold` | Fill a seat, pick one back up, retire the agents outside the seats |
| `sb trust [--hours 168]`, `sb trust --require\|--release AGENT` | Claims checked per agent; tick or untick an agent's attest box |
| `sb projects kill <project>` | Remove a project's agents, conversations and hub records; its files stay |
| `sb halt [--reason "..."] [--host H] [--workloads]`, `sb unhalt [--host H]` | Stop tracked jobs everywhere and keep them stopped; lift it |
| `sb halt --install-guards \| --list-guards \| --remove-guards` | systemd drop-ins that refuse to start while HALT exists |
| `sb fleet add-host NAME --ssh ALIAS [--desktop] [--order N]` | Probe a host, then add it to `hosts.json` |
| `sb autopilot on\|off\|auto`, `credits-on\|credits-off\|credits-auto`, `run` | Local-model fallback mode; the quota guard for Antigravity agents; run one pass now |
| `sb vast on\|off\|config\|destroy\|tick` | Switch the Vast.ai chainer, set its caps, destroy a slot |
| `sb memory --usage \| --on \| --off \| --cap N \| --idle HOURS \| --model M` | What project memory costs, and its switches |
| `sb memory --project P --versions \| --restore [N] \| --set FILE` | Earlier versions of a project's memory, go back, correct by hand |
| `sb retention [--run] [--set key=N ...]` | What the hub keeps and for how long |

## Workflows

| Goal | Steps |
|---|---|
| Start a project | **+ Project**, **+ Agent** for a lead, then `sb send myproject "task"` |
| Hand a task to another agent and wait | `sb send tasker "task" --wait` |
| Split off a side task | `sb summon lead "task" --fork`, or `sb helper "task"` for a short one on a smaller model |
| Pick up where another agent stopped | `sb context --search "words"`, then `sb memory` and `sb memory <n> --at M` |
| Report finished work with evidence | `sb attest --claim "..." --job ID --file PATH`, then put the receipt id in the report |
| Run a job now | `sb run --name N --threads T --mem G [--gpu G] -- command`, then `sb jobs show <id>` |
| Queue work for whichever machine frees up | `sb queue add "title" --pool P --key K -- command`; a manager runs `sb queue claim --pool P`, `sb run`, `sb queue start <id> --job <jid>` |
| Keep a pool busy overnight | `sb chain pool P --host H`, then `sb chain add --pool P --name N --soak -- command` |
| Rent GPUs within a budget | `sb vast config --slots N --max-dph X`, `sb vast on`, then `sb queue add "title" --pool vast -- command` |
| Stop everything | `sb halt --reason "..."`, later `sb unhalt` |
| Ask the owner | `sb ask "question" --options a,b`; the owner answers in the inbox or with `sb inbox done <id> "answer"` |
| End the day | `sb wrapup --close`, then `sb brief` |

## Quick Start

Requirements: Linux, or Windows with WSL2. Python 3.10 or newer. A browser. No Python packages for the hub. systemd
user services are used for the hub and for `sb run` jobs.

```bash
git clone https://github.com/Atlas3DSS/switchboard.git
cd switchboard
./install.sh            # puts sb on your PATH and starts the hub as a systemd user service
```

Open **http://127.0.0.1:8802/**. The first visit opens **Setup** (`sb setup` asks the same questions in a terminal):

1. **Subscriptions.** Tick the ones you have. Each runs through that vendor's CLI, which you install and log in to
   once. The page shows what is already installed and logged in.

   | You have | Switchboard runs | Install | Log in once |
   |---|---|---|---|
   | Claude Pro / Max | Claude Code | `curl -fsSL https://claude.ai/install.sh \| bash` | `claude`, then `/login` |
   | ChatGPT Plus / Pro / Business | Codex CLI | `npm install -g @openai/codex` | `codex login` |
   | Google account / Google AI plan | Gemini CLI | `npm install -g @google/gemini-cli` | `gemini` |
   | Hermes Agent | Hermes Agent | see [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) | `hermes setup` |
   | Google AI Pro / Ultra | Antigravity CLI (`agy`) | see Google's Antigravity page | `agy`, then sign in |

2. **API keys.** Add as many as you like; each is tested on the spot. Keys run on the built-in agent, which needs
   nothing else installed.

   | Preset | Base URL |
   |---|---|
   | Anthropic | `https://api.anthropic.com/v1/` |
   | OpenAI | `https://api.openai.com/v1` |
   | Google Gemini | `https://generativelanguage.googleapis.com/v1beta/openai/` |
   | OpenRouter | `https://openrouter.ai/api/v1` |
   | OpenAI-compatible | anything that serves `/chat/completions`, for example `http://localhost:11434/v1` (Ollama) |

3. **Defaults.** Pick where new project folders go.

Then make a project (**+ Project**), add an agent to it (**+ Agent**, choose an account), and click the agent to
open its terminal. It starts in the project's folder.

Without systemd, run `./install.sh --no-service` and start the hub yourself with `python3 -m switchboard.hub` from
the repository folder. To add machines, see [docs/FLEET.md](docs/FLEET.md) and
[examples/hosts.example.json](examples/hosts.example.json). To reach the page from a phone, see
[docs/PHONE.md](docs/PHONE.md).

## Architecture

```
browser ──HTTP / WebSocket──▶ hub (hub.py) ──unix socket──▶ ptyholder ──pty──▶ claude / codex / gemini / hermes / agy
   ▲                           │  SQLite: hub.db                              (one holder per agent; survives hub restarts)
   └────── sb (bin/sb) ────────┤  session transcripts  ◀── read to confirm delivery
                               ├──HTTP / SSE──▶ local atlas-ingine server (native pane, no pty)
                               └──ssh──▶ fleet hosts: probe, systemd units sb-job-<id>, HALT file
phone ──HTTPS──▶ your proxy ──▶ gate (gate.py, 127.0.0.1:8810) ──▶ hub
```

There is no build step: Python's standard library on the server, plain JavaScript and a vendored xterm.js in the
browser. State is one SQLite database plus files under `~/.local/state/switchboard`.

How a message is delivered:

1. `sb send` posts the message with an idempotency key. A duplicate returns the existing message.
2. The terminal loop mirrors each agent's screen through a small VT100 model and waits until it shows the agent
   idle with an empty input box. With push on, a busy Claude Code or Antigravity terminal qualifies too.
3. The text is written once as a bracketed paste followed by Enter.
4. The hub reads the session transcript. The message is delivered when its text appears there and done when a
   reply follows. A reply to an agent's message is routed back to the sender once; replies never trigger replies.

How a job is placed:

1. `sb run` records the job under the calling agent and project.
2. The hub picks a host from the inventory after each host's reserve and the holds of running jobs. After 20
   minutes a job is booked at what it uses, not what it declared.
3. The job starts as a transient user unit in `switchboard-jobs.slice`, with a condition that refuses to start
   while the HALT file exists.
4. The hub reads the unit's result, archives the log tail and output hashes, and updates any linked queue item.

## Repository map

| Path | Role |
|---|---|
| `bin/sb` | the command line every agent and the owner use |
| `install.sh`, `systemd/` | installer and the user units for the hub and the phone gate |
| `web/` | the page: `app.js`, `viz.js` (Insights, Context, Team), `omni.js` (Prompt Mode), vendored xterm.js |
| `switchboard/hub.py` | HTTP API, the page, background loops |
| `switchboard/terminals.py`, `ptyholder.py`, `vtscreen.py` | launching CLIs in detached pseudo-terminals, mirroring screens, typing messages once |
| `switchboard/transcript.py`, `discovery.py`, `sessions.py` | reading session transcripts, finding accounts and sessions, the search index |
| `switchboard/hermes.py`, `antigravity.py`, `ingine.py`, `omni.py` | Hermes and Antigravity sessions, the atlas-ingine pane, Prompt Mode |
| `switchboard/barrier.py`, `ghost.py`, `kill.py` | the project barrier, ghost agents, removing a project |
| `switchboard/nodes.py` | seats, marks and the project wiki |
| `switchboard/shared.py`, `memory.py`, `claims.py` | `sb context` and `sb note`, project memory, `sb attest` and claim checks |
| `switchboard/fleet.py`, `inbox.py`, `helpers.py` | broadcast, wrap-up, brief and the work queue; the Owner Inbox; temporary helpers |
| `switchboard/queues.py`, `chains.py`, `autopilot.py`, `vast.py` | project compute queues, chains and soak jobs, the result ledger and guards, the Vast.ai chainer |
| `switchboard/hosts.py`, `probe.py`, `jobs.py`, `placers.py` | host inventory and HALT, the remote probe, `sb run` jobs, optional placement backends |
| `switchboard/handoff.py`, `accounts.py`, `autoclear.py`, `stuck.py`, `rewind.py` | account handoff and usage readings, auto-clear, stuck-terminal recovery, rewind |
| `switchboard/insights.py`, `trace.py`, `team.py` | data behind the Insights, Context and Team views |
| `switchboard/gate.py`, `phone.py` | the phone gate and the one paired phone |
| `switchboard/store.py`, `retention.py` | SQLite state, and what is kept for how long |
| `docs/FLEET.md`, `docs/PHONE.md` | the fleet layer and phone setup in full |
| `docs/media/` | the diagrams in this README; `docs/media/src/render.py` regenerates them from the HTML sources |
| `tests/` | unit tests, fake CLIs and browser checks under `tests/ui/` |

## Files and environment

| Path | What |
|---|---|
| `~/.config/switchboard/accounts.json` | your accounts, written by Setup or `sb setup` (mode 0600: it can hold API keys) |
| `~/.config/switchboard/hosts.json` | optional: the fleet's hosts, reserves and job settings |
| `~/.local/state/switchboard/` | hub database, terminal scrollback, uploads (0700; databases 0600) |
| `~/.local/state/switchboard/inbox/` | the full text of each batch of messages typed into an agent (0600, kept 7 days) |
| `~/.local/state/switchboard/queues/` | one JSON snapshot per project compute queue |
| `~/.local/state/switchboard/job_logs/`, `results_ledger.jsonl` | archived job logs and the result ledger |
| `~/.local/state/switchboard/phone.json` | the paired phone's public key and hashed sessions (0600) |
| `~/.local/state/switchboard/HALT` | present while a halt is raised |

Environment overrides: `SB_PORT` (8802), `SB_STATE`, `SB_WORKSPACE`, `SB_HUB` (for `sb`), `SB_ALLOWED_HOSTS` (extra
`host:port` names to accept, for example behind a reverse proxy), `SB_HOSTS` (the fleet file), `SB_FLEET_PROBE_S`
(30), `SB_GATE_PORT` (8810).

## Security

- The hub has **no login**. It binds to `127.0.0.1` and refuses requests from other websites (Origin check), from
  unexpected host names (DNS rebinding), and form-encoded writes. Anyone who can reach the port on your machine can
  drive your agents, so do not expose the hub itself to a network. To reach it from your phone, use the phone gate:
  without the paired phone's key it serves only its pairing page.
- Agents are kept to their own project by the hub (`switchboard/barrier.py`): the caller is identified from the
  process that opened the connection, so an agent cannot claim to be you or another agent. This is a boundary
  between cooperating agents, not a sandbox. Every agent runs as your Unix user, so one that goes looking can still
  read files on disk, write the HALT file or call `systemctl` itself.
- Agents run as **you**, with your files and your shell. The vendor CLIs apply their own permission modes. The
  built-in agent asks before each command or edit unless you switch on `/auto`.
- API keys stay in `accounts.json` (0600) and in the environment of the agents that use them. The web API returns
  only a masked hint.
- The Vast.ai chainer spends money. It is off until you turn it on, and its caps are in the table
  [above](#3-queues-jobs-the-fleet-and-rented-gpus).

## Limits

- Linux only (it uses `/proc` and Unix pseudo-terminals).
- Switchboard cannot read Gemini CLI's session files, so it confirms a typed message from the screen and does not
  record replies.
- Mid-turn push is off by default and covers Claude Code and Antigravity. Other terminal agents receive messages at
  an idle prompt.
- Auto-clear covers Claude Code and Codex. Account handoff covers Claude Code and Antigravity. Stuck-terminal
  recovery covers Antigravity. Rewind covers Claude Code and Antigravity.
- The memory writer needs a Claude account, the Antigravity CLI or Codex.
- Claim checks verify job ids and file paths. They do not judge whether the work is correct.
- The project compute queue does not launch anything by itself, except `--pool vast` items while the Vast.ai
  chainer is on. Other pools need a fleet-manager agent or script that claims items, or a chain.
- The phone gate needs the Python `cryptography` package; the hub does not.
- There are no performance figures. The diagrams show structure and defaults.

## Tests

```bash
for t in tests/test_*.py; do python3 -m unittest tests.$(basename $t .py) || break; done
```

`tests.test_terminals` drives real pseudo-terminals with a fake CLI and takes a couple of minutes. `tests.test_placers`
reads the CPUs in use on the machine it runs on, so its pinning case can fail on a busy host. Fleet tests use their
own state folder and never raise a real HALT. The browser checks in `tests/ui/` drive a headless Chromium against a
test-mode hub whose agents run `tests/fake_cli.py`.

## License

MIT. See [LICENSE](LICENSE). The page vendors xterm.js and qrcode-generator (MIT, `web/vendor/`), and the Insights,
Context and Team views follow the layout of [bowenliang123/dsh-context](https://github.com/bowenliang123/dsh-context)
(Apache-2.0).
