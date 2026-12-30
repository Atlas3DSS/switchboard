# `sb` command reference

`sb` (`bin/sb`) is the command line that the owner and every agent use to talk to the hub. It sends HTTP requests to
`http://127.0.0.1:8802` (`SB_HUB` overrides). `sb --help` prints a summary and `sb <command> --help` the flags of one
command. This page covers every top-level command the argument parser defines.

Conventions:

- `sb run`, `sb queue add` and `sb chain add` take the job's command after `--`. Everything after the first `--`
  belongs to the job.
- A project name in place of an agent name means that project's lead.
- An agent may call a command only for its own project. Commands under [Owner only](#owner-only) are refused from
  agents, except agents of the project named `switchboard`.
- `SCOPE` in the ledger commands is a ledger name: a project id, an agent id, or `omni` for Prompt Mode.

## Agents and projects

| Command | What it does |
|---|---|
| `sb setup` | Ask which subscriptions and API keys you have, in the terminal (the Setup page asks the same, and adds the Antigravity CLI) |
| `sb agents` | List agents with state, account and project |
| `sb projects` | List projects with their next step |
| `sb whoami` | Who the calling agent is and what its project may reach |
| `sb wiki [project] [--all] [--json]` | A project's wiki: goals, last deliverable, seats, sessions; `--all` prints one line per project |
| `sb nodes [project] [--provision]` | A project's 3-floor seats (`lead` PM · Neon, `middle` Fat Middle · Carbon, `basement` Basement · Astra); `--provision` backfills missing default seats unstarted |
| `sb summon <agent> "task" [--fork] [--model M] [--title T]` | Start a side agent beside another; `--fork` copies its conversation (Claude Code and Codex) |
| `sb helper "task" [--minutes 10] [--model M] [--blind]` | Start a temporary helper on a smaller model of the caller's CLI; 1 to 60 minutes; at most two per agent; `--blind` opens under Blind Curtain |
| `sb helpers` | The caller's helpers and where their results are |
| `sb dispatch <project> "task" [--cwd DIR] [--title T] [--model M] [--provider P] [--idem KEY]` | Start a new agent on a project with one task (infers provider from `--model` when omitted); the project's verified ledger state is put in front of the task |
| `sb relaunch <agent> [--model M] [--effort E] [--provider P] [--account A] [--confirm]` | Exit an agent's CLI and start it again on the same session; `--provider` moves it to another CLI with a carry-over note; `--confirm` interrupts a working agent |
| `sb clear <agent>` | Start a headless agent's conversation over; a terminal agent is cleared by typing `/clear` in its terminal |

## Messages and questions

| Command | What it does |
|---|---|
| `sb send <agent\|project> "text" [--wait] [--timeout 3600] [--from NAME]` | Type a message into that terminal once; `--wait` prints the reply and exits 0 when done, 1 when failed, 2 when still running after the timeout (seconds); text `-` or no text reads standard input |
| `sb status <message-id>` | One message as JSON: state, reply, or why it is waiting |
| `sb reply <turn> "text"` | Record the reply to a message that arrived as a pointer carrying a turn id (agents in a pane the hub did not start) |
| `sb ask "question" [--options a,b] [--project P] [--block [--timeout 90] [--pause-dispatch] [--json]]` | File a decision for the owner; `--block` waits synchronously for the answer (and `--pause-dispatch` holds new project dispatches until answered) |
| `sb notify "text" [--info] [--project P] [--idem KEY]` | Put a need in the owner's inbox; `--info` marks it as an FYI |
| `sb inbox [--project P] [--json]` | Open requests; an agent sees its own project's |
| `sb inbox done <id> ["answer"]` | Answer a decision (owner only), or dismiss or acknowledge an item |
| `sb inbox ignore <id>` | Close an item without telling the agent |

## Context, memory and claims

| Command | What it does |
|---|---|
| `sb context [--notes 12]` | The project's agents with what each was last asked and said, and the project's notes |
| `sb context <agent> [--n 12] [--tools]` | One agent's recent conversation |
| `sb context --search "words"` | Search every conversation on the project |
| `sb context --project P` | The same views for a project the owner let yours read |
| `sb note "text" [--project P] [--kind note\|ethnographic]` | Leave a short note for the project's other agents (`--kind ethnographic` or an `ethnographic note` prefix tags verbatim author notes with zero weight in formal audit verdicts) |
| `sb fieldnote [list\|append\|config] ["text"] [--project P] [--path FILE] [--json]` | Verbatim append-only owner ethnographic fieldnotes (`Entry N` sequential append, zero prior-byte alteration, zero weight in formal verdicts) |
| `sb tokenrate [--hours 24] [--bucket-hours 1\|2] [--project P] [--account A] [--provider P] [--fresh] [--json]` | Cross-provider hourly/2h token rates alongside verified completion counters (attests, queue done, GPU jobs); flags `PARTIAL` if any provider is unreadable |
| `sb memory [--n 8] [--project P]` | The project's memory and the conversations on record |
| `sb memory <n> [--at M] [--around 2] [--tail N]` | One conversation's outline; with `--at`, message M and its neighbours in full; with `--tail`, its last messages |
| `sb attest --claim "..." [--job ID] [--file PATH] [--quote PATH "text"]` | Have the hub check evidence before reporting work as done; each flag may repeat; exits 1 when something did not hold |

## Verified Ledger and branch search

`SCOPE` defaults to the caller's project, or to `omni` outside an agent. Name the scope whenever an entry id follows.
Every action takes `--json`. The checks are described in [HOST-CONTROL.md](HOST-CONTROL.md).

| Command | What it does |
|---|---|
| `sb ledger [show] [SCOPE]` | Chain status, entries per type, the last 15 entries |
| `sb ledger verify [SCOPE]` | Recompute every hash and check the sequence; exits 1 when the chain is broken |
| `sb ledger render [SCOPE] [--max-tokens 1000] [--query "..."]` | The rendered verified state, as it is given to agents |
| `sb ledger lessons [SCOPE] [--query "..."] [--top-k 5]` | Verified repairs and winners that share words with the query |
| `sb ledger proposals [SCOPE]` | Committed (`vl-`) and rejected (`rej-`) proposals |
| `sb ledger propose [SCOPE] --claim "..." [--file PATH[:SHA256]] [--cmd "CMD"] [--job ID] [--fact K=V] [--constraint K=V] [--blocker K=V] [--repair SIG=RULE] [--winner TASK_ID=SUMMARY] [--cwd DIR]` | Submit a proposal through the commit gate; evidence flags may repeat; exits 1 when rejected |
| `sb ledger revoke SCOPE ENTRY_ID [--reason "..."]` | Owner only: append a revoke entry for a ledger entry |
| `sb branch [list] [--scope SCOPE]` | Recent branch searches |
| `sb branch show <search-id>` | One search as JSON, including the branches that lost |
| `sb branch run --task "..." --branch-cmd "..." --verify-cmd "..." [--scope SCOPE] [--stages 5,3,2,1] [--max-tokens 800] [--tag TAG] [--no-commit]` | Run a branch search; exits 1 when no branch passed or the commit was rejected |

```bash
sb ledger show myproject
sb ledger verify myproject
sb ledger render myproject --max-tokens 600 --query "retry path"
sb ledger lessons myproject --query "timeout" --top-k 3
sb ledger proposals myproject
sb ledger propose myproject --claim "Retry path fixed" \
  --file results/load.md --cmd "python3 -m unittest tests.test_retry" --fact retry.max=3
sb ledger revoke myproject ENTRY_ID --reason "replaced by the new config"

sb branch run --scope myproject --task "Make tests/test_retry.py pass" \
  --branch-cmd "python3 $PWD/tools/try_fix.py" --verify-cmd "python3 $PWD/tools/grade.py" --stages 5,3,2,1
sb branch list --scope myproject
sb branch show SEARCH_ID
```

A file is given as `PATH:SHA256` only when the part after the last colon is 64 characters. Commands run without a
shell, as the owner's Unix user. Branch and verify commands run in a new empty folder, so name scripts by absolute
path.

## Multi-account quota, spawn, sweep, and collapse

| Command | What it does |
|---|---|
| `sb quota [status] [--provider P] [--providers P1,P2\|any] [--max-per-account 4] [--refresh] [--json]` | Per-account 5h/weekly headroom ranked by bottleneck `min(5h_left, weekly_left)`, active slots, and backoff state (`sb accounts` is an alias) |
| `sb quota plan --tasks N [--providers P1,P2\|any] [--max-per-account 4] [--json]` | Deterministic wave distribution plan across all healthy accounts |
| `sb quota lease [--count N] [--providers P1,P2] [--ttl 600] [--exclude A,B] [--json]` | Atomically lease slot(s) on the highest-headroom healthy account(s) |
| `sb quota release <lease-id>` | Release an active slot lease immediately |
| `sb quota report-429 <account> [--lease ID] [--retry-after S] [--reset-at ISO] [--reason "..."]` | Put an account into rate-limit/auth cooldown and return the next healthy spill account |
| `sb spawn [--project P] [--title T] [--providers P1,P2\|any] [--model M] [--models JSON] [--cwd DIR] [--blind] [--task\|--prompt "..."] [--prompt-file PATH] [--out PATH] [--timeout 600] [--exclude A,B] [--allow-headless-sb-commands] [--json]` | Spawn an agent pane (or ephemeral headless worker when `--out` is set, writing atomic output + `<out>.receipt.json` with `out_sha256` and rejecting semantic failure JSON payloads even on exit 0) on the highest-headroom healthy account, with automatic 429 and expired-login spill |
| `sb sweep run <manifest.jsonl\|json> [--project P] [--providers P1,P2\|any] [--model M] [--models JSON] [--cwd DIR] [--out-dir DIR] [--max-per-account 4] [--max-concurrency N] [--timeout 600] [--retries 4] [--exclude A,B] [--blind] [--allow-headless-sb-commands] [--wait] [--json]` | Run a quota-governed N-task fan-out across all healthy accounts with per-account caps, verified semantic checkpoint resume, and per-task 429/auth-expired spill |
| `sb sweep list\|status <id>\|cancel <id> [--project P] [--json]` | List sweeps, check per-task progress and account distribution, or cancel a running sweep |
| `sb collapse [status] [--project P] [--json]` | Show idle-agent collapse status (OFF by default) and `>7d` stale-queue auto-collapse status (ON by default) |
| `sb collapse wake [--project P] [--agent A] [--providers P1,P2] [--json]` | Deterministically wake/respawn a collapsed agent or project lead on the highest-headroom account |

## Work and compute

| Command | What it does |
|---|---|
| `sb work [--all] [--project P] [--agent A]` | The master work queue; `--all` adds finished items |
| `sb work add "title" [--project P] [--pri 1\|2\|3] [--agent A] [--detail "..."] [--check 'cmd']` | Add an item; with `--check`, done requires the hub to run the command and get exit status 0 |
| `sb work show <n>` | One item with its detail and check |
| `sb work done\|start\|block\|drop <n> [--note "..."]` | Set an item's status |
| `sb work set <n> [--status S] [--pri N] [--agent A] [--project P] [--title T] [--detail "..."] [--note "..."] [--check 'cmd']` | Change an item |
| `sb work rm <n>` | Remove an item |
| `sb queue [list] [--pool P] [--state S] [--all] [--json] [--project P]` | The project's compute queue |
| `sb queue add "title" [--pool P] [--pri N] [--key K] [--kind K] [--after ID] [--work '#N'] [--soak] [--max-runs K] [--retries 3] [--paused] [--note "..."] [--payload JSON] [-- cmd...]` | Add an item; priority is 1 to 100 and lower runs first (default 50); `--key` stops a duplicate enqueue; `--threads`, `--mem`, `--gpu`, `--hours`, `--host`, `--lane` and `--cwd` record what the job needs |
| `sb queue show <id>` | One item with its audit log |
| `sb queue next [--pool P] [--kind K] [--max-pri N]` | Peek at the highest-priority unblocked item |
| `sb queue claim [--pool P] [--kind K] [--max-pri N] [--id ID] [--by NAME] [--lease-min 30]` | Atomically claim the highest-priority unblocked item, or one item by id |
| `sb queue start <id> [--job JID]` | Mark an item running and link a job; the hub closes the item when the job ends |
| `sb queue heartbeat <id> [--lease-min N]` | Renew a claim's lease |
| `sb queue done <id> [--summary "..."] [--result PATH] [--force-manual-reconcile --attest ATT_ID]`, `sb queue fail <id> [--error "..."] [--requeue]` | Record the outcome; compute items require a linked passing `sb run` job unless manually reconciled with `--force-manual-reconcile`, a verified `--attest` receipt, and an existing `--result` file |
| `sb queue release\|pause\|resume\|cancel\|retry <id>` | Move an item through its other states |
| `sb queue set <id> [--pri N] [--pool P] [--kind K] [--title T] [--work '#N'] [--after ID] [--job JID] [--note "..."] [--result PATH] [--summary "..."]` | Change an item |
| `sb queue lull [status\|on\|off] [--project P] [--lull-min 10] [--cooldown-min 30] [--opt-out\|--opt-in] [--target AGENT] [--json]` | Idle-GPU lull keeper: sends one quiet, cooldown-bounded nudge to the project lead/fleet manager when idle GPUs match unblocked queued work |
| `sb run --name NAME [--host H] [--threads 1] [--mem 2] [--gpu GIB] [--gpu-uuid U] [--hours 12] [--cwd DIR] [--project P] [--lane batch\|interactive] [--protected] [--remote-driver\|--no-stall-kill] -- command` | Launch tracked, bounded work on the fleet; `--mem` and `--gpu` are in GiB; `--remote-driver`/`--no-stall-kill` exempts SSH/remote supervisors from zero-CPU stall kills while keeping `--hours` |
| `sb jobs [--all] [--project P] [--host H] [--mine]` | Running jobs; `--all` adds finished ones |
| `sb jobs show <id> [--log 40]` | One job: placement, resources, state and the last log lines |
| `sb stop <id> [--reason "..."]` | Stop a queued or running job |
| `sb adopt <unit\|pid> --name NAME [--host H] [--project P] [--threads N] [--mem GIB] [--gpu GIB]` | Watch an existing unit as a job without relaunching it; adopted jobs are never halted |
| `sb fleet [--json]` | Every host: reachability, free threads, memory, graphics card memory, jobs and untracked work |
| `sb fleet check`, `sb fleet show <host>` | Probe every host now; one host in full |
| `sb chain [status] [--pool P] [--all] [--json]` | Chain pools and their tasks |
| `sb chain add --pool P --name N [--after ID] [--after-job JID] [--soak] [--max-runs K] [--retries 5] [--priority N] [--notify a,b] [--threads 4] [--mem 16] [--gpu GIB] [--gpu-uuid U] [--hours H] [--cwd DIR] [--lane batch\|interactive] [--project P] -- cmd` | Queue a chained job; `--soak` makes it a standing job that is queued again after exit status 0 or preemption |
| `sb chain show\|pause\|resume\|cancel\|retry <id>` | Inspect or control one chain task |
| `sb chain pool <name> [--host H] [--min-queue N] [--notify a,b] [--cooldown S] [--cpu-only] [--pause\|--resume]` | Configure a chain pool and its low-queue alerts |
| `sb autopilot [status] [--json]`, `sb autopilot results [--n 20] [--project P] [--json]`, `sb autopilot log` | Guard status; archived job results; the audit log |
| `sb credits [--refresh] [--n 20] [--json]` | Antigravity extra usage credits: balance, burn rate, runway, turn/token efficiency and recent spend/top-up events |
| `sb vast [status] [--json]` | The Vast.ai chainer's slots, spend and caps |

## First-class League, Cantorian & Monkey Gym primitives

| Command | What it does |
|---|---|
| `sb cantorian [list\|show\|create\|op] ...` | First-class symmetric two-pole comparison objects (`left`/`right`, `held_fixed`, `falsifier`, ops `split`/`compare`/`replay`/`defer`/`reopen`, zero pruning from proximity/silence/score) |
| `sb gym [list\|status\|show\|create\|op\|link\|events\|independence] ...` | All 7 project-scoped Monkey Gym records (`question`, `cantorian`, `witness`, `claim`, `league_entry`, `run`, `boundary`) with `--expected-rev`, `--cmd-id`, explicit 4-way witness status (`measured_zero`, `silence`, `invalid`, `missing`), and evidence-root `independence` checks |
| `sb league [status\|division\|receipt\|ingest\|nogood\|advisory\|index\|loop\|publish-check] ...` | First-class League Board: Belnap `T/F/B/U` tracking, cost separation (`raw`/`overhead`/`paid`/`unknown`), `Brine` nogoods, relational telescoping, `ranking_cannot_activate=True`, and cap-2 read-only advisories |
| `sb profile [list\|show\|create\|preflight] ...` | Immutable named launch profiles pinning required env keys, flags, artifact paths/SHAs, and post-spawn liveness/child-crash watchers |
| `sb axiom [status\|cert\|verify\|check] ...` | Fail-closed Axiom 0 coprocessor certification registry (formal boundary proof, NO-side falsifiers, Toggle-OFF parity, and verifiable receipts) |
| `sb digest [--project P] [--json]` | Signal-only compact summary of completed work, best metrics, pending closeouts, and anomalies since last digest |

## Airlock, phase gates, subagent lock, and provider ban

| Command | What it does |
|---|---|
| `sb airlock [status\|breaks\|escalate\|resolve\|policy] ...` | Cross-Project Airlock (`S=0` envelopes on cross-project messages), fail-closed break escalation (`abrk-*`), and owner-only policy overrides |
| `sb oofda [status\|show\|verify\|trigger\|observe\|orient\|falsify\|decide\|act\|done\|override\|policy] ...` | Deterministic fail-closed 5-phase OOFDA (`Observe->Orient->Falsify->Decide->Act`) launch gate with SHA-256 hash-chained receipts |
| `sb oodpfa [status\|show\|verify\|trigger\|observe\|orient\|decide\|plan\|falsify\|act\|done\|override\|policy] ...` | Canonical deterministic fail-closed 6-phase OODPFA (`Observe->Orient->Decide->Plan->Falsify->Act`) launch gate with host-verified plan/falsification receipts |
| `sb subagent-lock [status\|classify\|enable\|disable\|policy] ...` | PreToolUse subagent hard lock (`bin/sb-pretool-guard`) + Pre-LLM `<2 ms` NLP spawn classifier/router; `enable`/`disable`/`policy` are owner-only |
| `sb provider-ban [status\|ban\|unban] ...` | Network-wide categorical provider hard-block status (`claude` banned by default); `ban`/`unban` are strictly owner-only |

## Owner only

The hub accepts these from the dashboard, a Switchboard shell pane, the owner's own terminal or the paired phone.

| Command | What it does |
|---|---|
| `sb broadcast "text" [--project P] [--agents a,b] [--now]` | Queue one message for every running agent, or for the named agents; `--now` interrupts agents that are working |
| `sb wrapup ["extra"] [--project P] [--close] [--now]` | Ask every running agent to stop at a safe point, save and report; `--close` exits each terminal once it has reported |
| `sb brief [--hours 24] [--json]` | What every running or recently active agent was asked and said, wrap-up replies, the work queue and open decisions |
| `sb reads PROJECT [P2 ...] [--none] [--quiet]` | Let PROJECT's agents read P2's context and files, never write; the list replaces the old one; PROJECT alone shows it |
| `sb outside PROJECT [--read on\|off] [--write on\|off] [--quiet]` | Let PROJECT read or write outside its folder; bare shows the two switches |
| `sb sessions ["words"] [--all] [--limit 15]` | Search past sessions |
| `sb resume <session-id> [--project P] [--title T]` | Reopen a past session as an agent |
| `sb subagents [--model M] [--hours 72] [--agent A] [--limit 15]` | Recent subagents and the agent or session that spawned each |
| `sb nodes PROJECT --set ROLE [--agent A] [--model M] [--provider P]` | Fill a seat or change its model or account type |
| `sb nodes PROJECT --pickup ROLE`, `--fold`, `--reserve AGENT`, `--unreserve AGENT`, `--brief ROLE` | Pick a seat back up; retire the agents outside the seats; hold an agent out of the seats or release it; print a seat's brief |
| `sb nodes --default-provider TYPE` | The account type every seat starts on |
| `sb trust [--hours 168]`, `sb trust --require AGENT`, `sb trust --release AGENT` | Claims checked per agent; tick or untick an agent's attest box |
| `sb inbox adopt <id> <project>` | File an inbox item under a project |
| `sb projects kill <project>` | Remove a project's agents, conversations and hub records; its files stay |
| `sb queue rm <id>` | Delete a queue item |
| `sb halt [--reason "..."] [--host H] [--workloads]` | Raise HALT: tracked jobs stop and nothing launches; `--workloads` also disables units matching `workload_units` |
| `sb unhalt [--host H]` | Lower HALT |
| `sb halt --install-guards`, `--list-guards`, `--remove-guards` | systemd drop-ins that refuse to start while HALT exists |
| `sb fleet add-host NAME --ssh ALIAS [--desktop] [--order N]` | Probe a host, then add it to `hosts.json` |
| `sb fleet wsl-keepalive [DISTRO]` | Print the Windows command that keeps a WSL host running |
| `sb autopilot on\|off\|auto`, `sb autopilot credits-on\|credits-off\|credits-auto`, `sb autopilot run` | Local-model fallback mode; the quota guard for Antigravity agents; run one pass now |
| `sb credits --price USD_PER_1K\|off`, `sb credits --agent ID --on\|--off [--confirm]` | Set optional dollar rate per 1,000 credits; allow or forbid one Antigravity agent from spending extra account credits |
| `sb vast on`, `sb vast off [--destroy]`, `sb vast tick` | Switch the Vast.ai chainer; `--destroy` removes its instances at once; run one pass now |
| `sb vast config [--slots N] [--max-dph X] [--max-total-dph X] [--min-credit X] [--ttl-min N] [--idle-s N] [--warm-standby on\|off] [--preset NAME] [--gpu QUERY] [--image IMAGE] [--disk GB] [--projects a,b] [--external-orphan-min N] [--external-max-idle-min M] [--external-max-wall-hours H]` | Set the chainer's caps, what it rents, and external Vast orphan watchdog thresholds; presets are `rtxp6k`, `rtxp6k-2x`, `rtxp6k-4x`, `gb10`, `rtx5090`, `rtx4090`, `any24` |
| `sb vast destroy <slot-or-instance-id> [--reason "..."]` | Destroy one slot |
| `sb memory --usage`, `--on`, `--off`, `--cap N\|none`, `--idle HOURS`, `--model M` | What project memory costs, and its switches (`--cap none` disables the daily cap and re-queues capped sessions) |
| `sb memory --project P --versions`, `--restore [N]`, `--set FILE` | Earlier versions of a project's memory, go back, correct by hand |
| `sb collapse on\|off\|run [--project P] [--idle-min 30] [--lead-idle-min 60] [--pin A] [--unpin A] [--dry-run] [--json]` | Enable/disable or trigger lossless idle-agent scale-to-zero collapse (preserves 100% of transcripts & memory on disk; wakes on message) |
| `sb collapse stale [--project P] [--days 7] [--stale-on\|--stale-off] [--dry-run] [--json]` | Configure or run the `>7d` stale work/queue auto-collapse rule (drops stale open work, cancels stale non-running queue items; never deletes history or touches running jobs) |
| `sb seal [status\|arm\|break\|disarm\|receipt] [--minutes 240] [--allow HOST:PORT,...] [--reason "..."] [--json]` | Host-scoped Break-Glass Browser/Egress Seal with SHA-256 hash-chained ledger (`certifies_zero_unknowns: false`) |
| `sb retention [--run] [--set key=N ...]` | What the hub keeps and for how long; `--run` cleans up now |

Defaults of the Vast.ai chainer:

| Setting | Default | Flag on `sb vast config` |
|---|---:|---|
| Active slots | 6 | `--slots` |
| Price per slot | $2.00 per hour | `--max-dph` |
| Price across all slots | $10.00 per hour | `--max-total-dph` |
| Credit floor | $5.00 | `--min-credit` |
| Lifetime of one slot | 180 minutes | `--ttl-min` |
| Idle teardown | 0 seconds | `--idle-s` |
| Warm standby | off | `--warm-standby` |

## Hub settings

Mid-turn push and the account handoff threshold have no `sb` command. The owner sets them over HTTP from the owner's
own terminal:

```bash
curl -s -X POST http://127.0.0.1:8802/api/settings -H 'Content-Type: application/json' \
  -d '{"delivery": {"push": true}, "handoff": {"at": 90}}'
```

`delivery` takes `push`, `push_only` and `push_off` (lists of agent ids). `handoff` takes `enabled`, `at` (50 to
100), `compact_at`, `reserve` and `parked` (lists of accounts).

## Examples

```bash
# agents and messages
sb agents
sb send myproject "Read the README and list what is unclear."
sb send tasker "Run the unit tests and report failures." --wait
sb status MESSAGE_ID
sb summon lead "Review the open diff." --fork
sb helper "List the TODO comments under src/." --minutes 10
sb relaunch tasker --model MODEL

# context, memory and claims
sb context architect --n 30
sb context --search "idempotency key"
sb note "Decision: the cart id is the idempotency key."
sb memory
sb memory 41 --at 7
sb attest --claim "Load test passed at 400 rps" --job JOB_ID --file results/load.md

# questions for the owner
sb ask "The retry path can double a charge. Hold the release?" --options hold,ship
sb notify "Nightly eval finished." --info

# work and compute
sb work add "Fix the retry path" --project myproject --pri 1
sb work add "Write the load report" --check 'test -s results/load.md'
sb work start 12
sb work done 12
sb queue add "Nightly eval" --pool gpu --pri 25 --key eval-nightly -- python eval.py
sb queue claim --pool gpu --by manager-1
sb queue start 7 --job JOB_ID
sb queue done 7 --summary "accuracy 0.91" --result results/eval.json
sb run --name eval --threads 8 --mem 16 --gpu 24 --hours 6 -- python eval.py
sb jobs show JOB_ID --log 80
sb stop JOB_ID --reason "wrong config"
sb fleet show host-a
sb chain pool gpu --host host-a --min-queue 2
sb chain add --pool gpu --name sweep --soak --max-runs 20 -- ./sweep.sh
sb autopilot results

# owner only
sb inbox
sb inbox done ITEM_ID "hold"
sb broadcast "Stop at a safe point and commit."
sb wrapup --close
sb brief --hours 24
sb reads myproject otherproject
sb outside myproject --read on --write off
sb trust --require tasker
sb fleet add-host host-a --ssh host-a
sb halt --reason "desktop is lagging"
sb unhalt
sb vast config --slots 2 --max-dph 1.50 --ttl-min 120
sb vast on
sb vast off --destroy
```

## Workflows

| Goal | Steps |
|---|---|
| Start a project | **+ Project** and **+ Agent** on the page, then `sb send myproject "task"` |
| Hand a task to another agent and wait | `sb send tasker "task" --wait` |
| Split off a side task | `sb summon lead "task" --fork`, or `sb helper "task"` for a short one on a smaller model |
| Pick up where another agent stopped | `sb context --search "words"`, then `sb memory` and `sb memory <n> --at M` |
| Report finished work with evidence | `sb attest --claim "..." --job ID --file PATH`, then put the receipt id in the report |
| Record a checked result for the project | `sb ledger propose --claim "..." --file PATH --cmd "CMD"`, then cite the `vl-` receipt |
| Run a job now | `sb run --name N --threads T --mem G [--gpu G] -- command`, then `sb jobs show <id>` |
| Queue work for whichever machine frees up | `sb queue add "title" --pool P --key K -- command`; a manager runs `sb queue claim --pool P`, `sb run`, `sb queue start <id> --job <jid>` |
| Keep a pool busy overnight | `sb chain pool P --host H`, then `sb chain add --pool P --name N --soak -- command` |
| Rent graphics cards within a budget | `sb vast config --slots N --max-dph X`, `sb vast on`, then `sb queue add "title" --pool vast -- command` |
| Stop everything | `sb halt --reason "..."`, later `sb unhalt` |
| Ask the owner | `sb ask "question" --options a,b`; the owner answers in the inbox or with `sb inbox done <id> "answer"` |
| End the day | `sb wrapup --close`, then `sb brief` |

## Files and environment

| Path | What |
|---|---|
| `~/.config/switchboard/accounts.json` | your accounts, written by Setup or `sb setup` (mode 0600: it can hold API keys) |
| `~/.config/switchboard/hosts.json` | optional: the fleet's hosts, reserves and job settings |
| `~/.local/state/switchboard/` | hub database, terminal scrollback, uploads (0700; databases 0600) |
| `~/.local/state/switchboard/ingine/` | `ledger_<scope>.jsonl`, `proposals_<scope>.jsonl` and `branches/<id>.json` (0600) |
| `~/.local/state/switchboard/inbox/` | the full text of each batch of messages typed into an agent (0600, kept 7 days) |
| `~/.local/state/switchboard/helpers/`, `queues/` | each helper's result (0600); one JSON snapshot per project compute queue |
| `~/.local/state/switchboard/job_logs/`, `results_ledger.jsonl` | archived job logs and the result ledger |
| `~/.local/state/switchboard/agy_credits.jsonl` | Antigravity extra usage credit spend and top-up ledger |
| `~/.local/state/switchboard/phone.json` | the paired phone's public key and hashed sessions (0600) |
| `~/.local/state/switchboard/HALT` | present while a halt is raised |

Environment overrides: `SB_PORT` (8802), `SB_STATE`, `SB_CONFIG` (the accounts file), `SB_WORKSPACE`, `SB_HUB` (for
`sb`), `SB_ALLOWED_HOSTS` (extra `host:port` names to accept, for example behind a reverse proxy), `SB_HOSTS` (the
fleet file), `SB_FLEET_PROBE_S` (30), `SB_GATE_PORT` (8810), `ATLAS_INGINE_URL` (`http://127.0.0.1:8003`).
