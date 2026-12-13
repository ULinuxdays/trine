# trio: let Claude Code, Codex and Antigravity work as one team

## Context

You run three coding agents on this machine, each on its own subscription:
Claude Code (`claude` 2.1.345), Codex (`codex` 0.177.1) and Antigravity
(`agy` 1.5.29). Today they cannot see or call each other. You want them to hand
work to each other, talk while they collaborate, run their own subagents, and
do it under a credit dial that works like the effort level inside a single
model. You also want team modes, for example one high-effort manager with two
lower-effort workers. The form was left to me.

**Outcome:** one small local tool, `trio`, loaded by all three. From inside any
of them (or from the terminal) you pick a mode and a spend level; the work is
split across the three, and every run ends with a line saying what it used.

## Calls I made (correct any of these)

1. **Form:** a shared bridge each tool loads (MCP server + skill), plus a `trio`
   terminal command. Not a separate app, not live chat windows.
2. **Credit dial:** one setting per run, `low / medium / high / max`, the same
   words as effort levels. It sets effort per role, subagent allowance, review
   rounds, jobs at once, and a token ceiling.
3. **Modes:** `lead`, `council`, `relay`, `pair`. Custom modes re-cast and
   re-tier one of those four flows; they don't define new flows.
4. **Casting is a default, not a wall.** A manager may hand a task to any of the
   three, its own brand included. Tier, ceiling and depth limits are enforced.
5. **The ceiling counts fresh input + output tokens**, equal across the three
   tools unless you set a per-tool weight. Cached input is recorded, not counted.
6. **Workers never run with permission checks off**, and a worker cannot start
   its own team.
7. **From the terminal, `trio`'s own code steps through the mode**; the default
   manager there is Claude (`--manager` or config changes it).
8. **Built in Python's standard library**, living in `/home/uday/Work/trio`.

## What I found (drives the design)

- All three run headless (`claude -p`, `codex exec`, `agy -p`), accept a model
  and effort level per run, can resume a session, and can be held to a JSON
  schema for their final answer.
- All three load MCP servers (`claude mcp add`, `codex mcp add`, `agy mcp add`)
  and skills. None has an MCP server registered yet.
- Each already manages its own subagents (Claude's Agent tool, Codex
  multi-agent, Antigravity's swarm). Only the bridge between them is missing.
- Token caps are uneven: Claude has `--max-budget-usd`; Codex's `token_budget`
  is "under development"; Antigravity has only `--print-timeout`. A cap that
  covers all three has to be enforced by `trio` itself.
- Checked once the MCP server existed (see "Real-tool findings" below): a
  headless worker cannot use MCP tools, so workers are offered none and the
  board runs on briefs and end-of-answer notes.

### Probe results (2026-12-11, fixtures in `tests/fixtures/`)

Every tool wrote a file without prompting, resumed its session, returned a
schema-shaped answer, and reported token usage.

| | Claude | Codex | Antigravity |
|---|---|---|---|
| Headless command | `claude -p … --output-format stream-json --verbose` | `codex exec --json --skip-git-repo-check …` | `agy -p … --output-format stream-json` |
| Effort | `--effort <tier>` | `-c model_reasoning_effort=<tier>` | `--effort <tier>` |
| Doing role | `--permission-mode auto` | `-s workspace-write -c approval_policy="never"` | `--mode auto` |
| Checking role | `--permission-mode plan` | `-s read-only` | `--mode plan` |
| Resume | `--resume <session_id>` | `codex exec resume <thread_id> …` (no `-s`/`-C`; use `-c sandbox_mode=…` and the process cwd) | `--conversation <conversation_id>` |
| Schema | `--json-schema '<json>'` → `result.structured_output` | The format is added to the prompt. Trio takes the JSON object from the final message, checks it, and asks once more if it is missing or wrong. | `--json-schema '<json>'` → `result.structured_output` |
| Session id | `result.session_id` | `thread.started.thread_id` | `init.conversation_id` |
| Final text | `result.result` | last `item.completed` with `item.type == "agent_message"` | `result.response` |
| Usage arrives | per assistant message (partial output count) and in `result.usage` | only in `turn.completed` (end of turn) | per finished `agent_response` step (live) and in `result.usage` |
| Fresh input | `input_tokens + cache_creation_input_tokens` | `input_tokens − cached_input_tokens` | `input_tokens` |
| Cached input | `cache_read_input_tokens` | `cached_input_tokens` | `cache_read_tokens` |
| Output | `output_tokens` | `output_tokens` | `output_tokens` (includes thinking) |
| On resume, totals are | for this call only | **cumulative for the thread**: subtract the earlier total | per-step figures are for this call; `result.usage` is **cumulative** |

Consequences for the build:

- Antigravity runs at `high` when a spend level asks for more.
- Claude jobs set `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` to keep commands in the foreground.
- Stdin must be closed (`/dev/null`) for all three, or Claude and Codex wait on it.
- Live cap enforcement is possible for Claude and Antigravity. Claude's usage
  is not fully live: most of its output tokens are only counted at the final
  event. Codex reports usage only when its turn ends, so a Codex job is bounded
  by the time limit and counted afterwards.
- A bare "say ok" costs roughly 29k tokens on Claude (17k fresh), 15k on Codex
  (3k fresh) and 10k on Antigravity (all fresh): each worker pays its tool's
  start-up prompt. The 300k `low` ceiling therefore holds roughly a dozen jobs.

### Real-tool findings (2026-12-11, trio installed, low spend)

- **Codex prompt cache:** With `--output-schema`, Codex used 12120 fresh input
  tokens and read none from cache, even on an immediate repeat. With the
  format in the prompt it used 2627 fresh tokens and read 9472 from cache.
- **All four modes ran to `done`**, each under the 300k low ceiling: `pair`
  29k tokens in 18 s, `lead` 76k in 39 s, `relay` 40k in 84 s, `council` 43k
  in 52 s. One trivial job costs about 3k (Codex), 3k to 15k (Antigravity) or
  13k to 16k (Claude) before it does anything.
- **Resume works on all three through trio**, including Codex's
  `-c sandbox_mode` on `exec resume` and Antigravity's `--conversation`. A
  Codex follow-up was metered at 183 tokens, so subtracting the session's
  earlier total is right.
- **A headless worker cannot use MCP tools.** Claude in plan mode declines.
  Codex answers "MCP tool call requires approval, but approval policy is
  never". On Antigravity the attempt ends the job. Only the skip-all flags
  would change this, so at worker depth the server lists no tools and refuses
  every call.
- **Antigravity ends its turn on a refusal.** In `--mode plan` it refuses shell
  commands, MCP calls and file reads outside the working folder, with or
  without `--sandbox`; the turn then ends with an empty answer and exit code
  0, and stderr recommends the skip-all flag. In `--mode auto` commands run.
  trio tells a read-only Antigravity worker so in its brief, and when a turn
  still ends refused it starts the tool once more on the same conversation
  and asks for the answer. That worked on the real tool, and the job's usage
  was the sum of both turns.
- **Only Codex's read-only mode can still run commands** (its sandbox), so it
  is the default checker.
- **Depth:** Claude and Antigravity pass `TRIO_DEPTH`, `TRIO_RUN` and
  `TRIO_JOB` on to their MCP servers. Codex passes only what `mcp add --env`
  set, so for Codex the process ancestry (a runner above the server) is what
  marks a worker. All three were seen with a runner ancestor.
- **Tiers:** all three tools accept `low`, `medium`, `high`, `xhigh` and `max`.
- **Ceiling:** `--cap 1` stopped a real Claude job over its cap at 13k tokens
  with the `trio cap` hint, and `trio cap` reopened the run.
- **Notes:** Codex heads its notes as a markdown heading and the others often
  write "None."; both are handled, and a job with no real notes posts nothing.
- **Setup:** `trio setup --remove` left no MCP entry, skill folder or link in
  any tool, and `trio setup` put them back.
- **Not driven:** interactive sessions inside Codex and Antigravity, which need
  a person to approve trio's tools. A headless Claude session acting as the
  manager did ask the other two a question through trio and report the usage
  line.
- **Managers without a person:** a headless Claude Code session drives trio
  when started with `--allowedTools` naming trio's tools, and a headless Codex
  session when started with `--approve-for-me` (its automatic review approved
  every trio call). A headless Antigravity session cannot: nobody is there to
  approve `mcp(trio/team_start)`, and the turn ends with no answer. In an
  interactive session each tool asks the person instead.
- **Codex probes the server** with `resources/list` (its `list_mcp_resources`
  tool); trio answers with an empty list.
- **Start-up cost and skills:** a one-word headless Claude job cost 13.6k, 11.6k and
  13.6k fresh tokens as trio first started it, and 6.5k, 6.5k, 6.6k and 6.4k with
  `--disable-slash-commands`; `--strict-mcp-config` on top made it no cheaper. On
  Antigravity the same option took 2.8k to 2.2k. So the `low` and `medium` levels
  start jobs without skills.
- **Real runs with skills off** (`low`): `pair` 23k tokens (30k before) and
  `lead` 22k (43k before). A Claude job cost about 18k more when no job like it
  had run in the last hour or so (a `lead` run right after the change cost 58k):
  Claude Code writes its prompt cache then, and trio counts cache writes as fresh
  input; the plan and the reviews of a lead run used to have two answer formats
  and paid this twice.

## Approaches considered

| Route | Trade-off | Verdict |
|---|---|---|
| Shared bridge in each tool (MCP server + skill) with a terminal command on top | Most moving parts, but the three gain the ability themselves and all work passes one meter | **Chosen** |
| Separate conductor app only | Simple, but you can't pull in the others mid-session | Folded in as `trio run` |
| Live side-by-side sessions messaging each other | Nice to watch; no reliable way to wake an idle session in any of the three | Rejected (fragile) |
| Skills only, each tool shells out to the others | Quickest; nothing can meter or cap credits | Rejected (misses the core need) |

## Goals, non-goals, anti-goals

**Goals**
- Any of the three can hand a task to any of the three, get the result, and
  send follow-ups to the same worker.
- Workers on one run can leave notes for each other.
- One spend dial per run regulates credits, with a hard token ceiling behind it.
- Team modes as presets, plus user-defined ones.
- Works the same from inside each tool and from the terminal.

**Non-goals (v1)**
- Live windows of the three chatting.
- Routing by which subscription has quota left.
- Dashboards, git-worktree isolation per worker, cloud or remote agents.

**Anti-goals** (would make it a failure even if it works)
- Burning credits silently. Every run reports usage; no job starts past the ceiling.
- Runaway recursion. A worker cannot start its own team.
- Workers running with all permission checks switched off.

## Design

```
 Claude Code ─┐                          ┌─ claude -p    worker (+ its own subagents)
 Codex       ─┼─ MCP tools ─▶ trio core ─┼─ codex exec   worker (+ its own subagents)
 Antigravity ─┘  + skill          │      └─ agy -p       worker (+ its own subagents)
 terminal: trio run ─────────────▶│
                                  ├─ state (sqlite): runs, jobs, board, usage
                                  └─ config.toml: tiers, spend levels, modes
```

**How a session looks (inside Claude Code, `lead` mode at `low`):**

```
you     use trio, lead mode, low spend: add dark mode to the settings page
claude  team_start(lead, low)      → run r7 · ceiling 300k · codex@low, antigravity@low
        delegate(codex, "toggle + CSS variables …")   → j1
        delegate(antigravity, "tests for the toggle") → j2
        wait(j1, j2)   board: codex → antigravity "toggle id is #theme-switch"
        reply(j1, "contrast fails on the sidebar, fix it")   wait(j1)
        done · used 151k of 300k (codex 98k · antigravity 53k)
```

### Who drives a mode

- **Inside a tool:** the agent you are talking to drives. `team_start` hands it
  the role sheet and the recipe for the mode; it then uses `delegate`, `wait`
  and `reply`.
- **From the terminal (`trio run`):** `trio`'s own code steps through the mode.
  For `lead` it asks the manager for a plan as structured output, starts the
  worker jobs, gives the results back to the same manager session to review,
  and repeats up to the review-round limit. `pair` and `relay` have no manager.
  `council` ends with one merge job by the manager tool. No headless agent has
  to call MCP tools for this to work, and no run pays for an idle manager.

### Spend dial

Defaults live in `~/.config/trio/config.toml` and are meant to be edited. The
token ceilings are starting guesses to tune after build step 2.

| Spend | Manager effort | Worker effort | Each worker's own subagents | Skills in jobs | Review rounds | Jobs at once | Run ceiling |
|---|---|---|---|---|---|---|---|
| `low` | medium | low | none | off | 1 | 2 | 300k tokens |
| `medium` | high | low | up to 2 | off | 2 | 2 | 1M |
| `high` | xhigh | medium | up to 4 | on | 3 | 3 | 3M |
| `max` | max | high | worker decides | on | 5 | 3 | none, meter only |

Each level also says whether jobs may use the tool's skills and slash commands
(`skills`): off at `low` and `medium`, on at `high` and `max`.

- A tier maps to each tool's own effort flag (`claude --effort`, Codex
  `model_reasoning_effort`, `agy --effort`). The model stays whatever that tool
  is set to unless the config names one per tier.
- Whoever delegates may pick a lower tier per task, never a higher one than the
  run allows. `--cap <tokens>` sets the ceiling; `trio cap <run> <tokens>`
  raises it on a run an agent inside a tool is still driving (a `trio run` that
  stops at its ceiling cannot be continued, and is started again with a higher
  `--cap`).

**Ceiling rules**
- At the ceiling, nothing new starts. A `reply` counts as a new job.
- Each job's own cap is a third of the ceiling (configurable), or whatever the
  run has left if that is less. The worker is told its budget in its brief.
- A job that passes its cap is stopped as promptly as that tool's output shows
  it, with a per-job time limit (default 30 minutes) as backstop. Its edits
  stay in the folder, its session is kept, and it is marked "stopped over cap"
  so the manager can continue it through the MCP `reply` tool once there is
  room.
- `day_ceiling` in the config sets a ceiling for all runs of a day together
  (0, the default, means none): once the day's total reaches it no run or job
  starts until midnight; jobs already running finish. It counts the jobs created
  since local midnight as `trio usage` does, and is checked when a run starts
  and when a job is admitted.

**What the meter counts**
- Per job it records fresh input, cached input and output tokens as each tool
  reports them. The ceiling counts fresh input + output.
- A token counts the same on all three by default; `[weights]` in the config
  lets you make one tool's tokens count for more.
- If a tool reports no usage, `trio` estimates from text length and marks the
  figure "estimated".
- Codex reports usage only when it ends: a Codex job stopped before then
  (cancelled, over the time limit, or settled elsewhere while it ran) is booked
  at its cap, or at the prompt estimate when that is larger, marked "estimated".

### Modes

| Mode | Shape | Good for |
|---|---|---|
| `lead` | One manager a tier or more above two workers; the manager plans, hands out, reviews, and does not do the work | Building things |
| `council` | All three answer the same question separately at the same tier, read each other's answers, revise once; the manager merges | Decisions, designs, stubborn bugs |
| `relay` | Plan → build → review, each step by a different tool | Changes that need a check |
| `pair` | One does, one checks (two tools) | Cheapest collaboration |
| custom | `[modes.<name>]` in the config: pick one of the four flows, then set who plays what and at which tier | Your own |

Default casting: the tool you are in is manager or first; the other two fill
the rest. From the terminal the manager is Claude unless `--manager` or the
config says otherwise. When the workers are not named, Codex takes the
checker's seat in `relay` and `pair` if it is on the team, because its
read-only sandbox can still run tests. Casting is advice to the manager, not a
restriction on `delegate`.

### Talking to each other

- **Manager ↔ worker:** direct. `delegate` starts a job, `wait` collects it,
  `reply` continues that worker's own session with a follow-up.
- **Worker ↔ worker:** a shared board per run. Each worker's brief includes the
  newest 20 messages that fit in both 30,000 bytes and the space left in the
  120,000-byte brief. It counts omitted messages when the notice fits.
  Trio posts the notes at the end of each answer as one line.
  Workers get no trio tools, because no headless tool will call them.
  A council member's first answer is briefed without the board, so
  the three first answers are independent.
- **Own subagents:** each worker's brief states its allowance from the spend
  table; it uses its tool's native subagents within that.

### Pieces

| Piece | Job |
|---|---|
| Adapters (`claude`, `codex`, `agy`) | Build the headless command for a tier, permission level and session; parse output into text, session id, usage |
| Runner | One detached process per job: starts the tool, logs output, meters usage, enforces the cap and time limit, stores the result |
| Store | sqlite file under `~/.local/state/trio/` holding runs, jobs, board messages, usage; logs beside it |
| Team | Turns mode + spend into a role sheet and briefs; steps through the mode for `trio run`; enforces tier, ceiling and depth limits |
| MCP server (`trio mcp`) | Tools: `team_start`, `delegate`, `wait`, `reply`, `board_post`, `board_read`, `status`, `cancel` |
| CLI | `trio run`, `status`, `log`, `stop`, `cap`, `usage`, `mcp`, `setup`, `doctor` |
| Skill | One `SKILL.md` installed for all three: when to use trio, the recipe for each mode, spend etiquette |

### Rules that keep it safe

- **Permissions:** doing roles may read and edit inside the working folder and
  run commands under each tool's own auto/sandbox mode (`claude
  --permission-mode auto`, `codex --sandbox workspace-write`, `agy --mode
  auto`). Checking roles are read-only (`plan` / `read-only`). `trio` never
  passes a skip-all-permissions flag and v1 has no switch for it.
- **Depth:** Trio passes the caller's depth explicitly to each runner as
  `TRIO_DEPTH`, keeping any higher inherited value, and the runner gives its
  tool that depth plus one. Even if the tool drops the variable, trio reads
  the nearest runner's initial depth from
  `/proc` and takes the largest of that depth plus one, the runner ancestor
  count and its own `TRIO_DEPTH`. Trio caps the result at one above the largest
  allowed `max_depth`. At `max_depth` (default 1) or above,
  the MCP server lists no tools and refuses every call, and the `trio` command
  refuses to start or change runs.
- **Cleanup:** When a job ends, trio also stops whatever the tool started that
  still carries the job's `TRIO_JOB` and `TRIO_HOME` environment markers, but
  it misses processes started with a cleaned environment.
- **Waiting:** `delegate` returns at once with a job id and `wait` blocks for a
  bounded time, so no tool's MCP timeout is hit.
- **Module path:** trio's command, MCP server and runner run in Python's isolated mode
  (`-I`) and add only trio's own folder to the module path,
  so nothing in the working folder or in `PYTHONPATH` can be imported by trio.
  The tools still get the person's own `PYTHONPATH`.
- **Tool paths:** Jobs resolve bare tool names using only absolute `PATH` entries.
  A configured path with a folder is relative to where trio started unless
  already absolute. The runner starts the checked absolute path.
- **Runner liveness:** The runner touches `logs/<job>.alive` before starting the
  tool and about once a second until the job ends. If the runner is missing
  from `/proc`, allow 15 seconds from the last heartbeat or job start before
  declaring it gone. Ignore heartbeats more than two seconds in the future
  or after the larger of the loaded and current time limits plus the stop
  and exit grace periods and 60 seconds. Lowering `job_timeout_minutes`
  while a job runs can end it at the lowered limit if its runner is hidden
  from `/proc`.
  A stop request for a live runner hidden from `/proc` goes through
  `logs/<job>.cancel`. Both files are removed at the end.
  If the runner has just died, `cancel` can leave the job showing `running`
  for up to about 15 seconds before the next sweep marks it `failed`.
- **Output:** The runner skips lines longer than 16 MiB and logs one warning
  for each skipped line.

### Limits to know up front

- From inside a tool, `trio` cannot change the effort of the session you are
  typing in, and cannot meter it. In-session, the manager's effort is whatever
  you set, and the meter covers delegated work only. `trio run` starts the
  manager itself, so there both are controlled and counted.
- Workers share the working folder. The manager is told to give them
  non-overlapping files; there is no automatic isolation in v1.
- Codex reports its usage only when a turn ends, so its cap can stop it
  between turns, not in the middle of one.
- A read-only Antigravity job (a checker, a council answer) cannot run
  commands. A person can allow specific ones in Antigravity's own settings
  (`permissions.allow`); trio does not.
- A `trio run` that stops at its ceiling cannot be continued: start it again
  with a higher `--cap`. `trio cap` is for a run an agent inside a tool is
  still driving.
- A Claude job costs about 18k tokens more when no job like it ran in the last
  hour or so: Claude Code writes its prompt cache then, and trio counts cache
  writes. A job with another answer format pays it separately, so a `lead`
  manager uses one format for its plan and its reviews.
- A run driven from inside a tool is never marked done: `trio status` shows it
  `idle` once its jobs have finished.

### How it gets made

- **Python 3 standard library only**, run as `/usr/bin/python3`. No installs,
  and it doesn't depend on the mise-managed Node path. The MCP server speaks
  the stdio protocol directly; tests use `unittest`.
- **Lives in** `/home/uday/Work/trio` as a new git repo, with the command
  linked into `~/.local/bin/trio` (already on your PATH).
- **Name:** `trio` (no clash on this machine).

## Files to create

```
/home/uday/Work/trio/
  trio                      launcher, linked to ~/.local/bin/trio
  triolib/config.py         defaults + ~/.config/trio/config.toml
  triolib/paths.py          paths for config, state and job files
  triolib/usage.py          token counts and arithmetic
  triolib/store.py          sqlite: runs, jobs, messages, usage
  triolib/adapters/{base,claude,codex,agy}.py
  triolib/context.py        worker depth and runner identity checks
  triolib/runner.py         detached per-job process
  triolib/leftovers.py      stops processes still carrying a finished job's marker
  triolib/answer_format.py  requests, extracts and checks JSON answers
  triolib/team.py           modes, spend levels, briefs, limits
  triolib/engine.py         steps through flows for `trio run`
  triolib/display.py        cleans text for command output
  triolib/mcp_server.py     stdio MCP server and its tools
  triolib/cli.py            run / status / log / stop / cap / usage / mcp / setup / doctor
  triolib/setup.py          registers the server and skill in all three tools
  skill/SKILL.md
  tests/                    unittest, with fake claude/codex/agy from recorded output
  docs/superpowers/specs/2026-12-11-trio-design.md   this design, committed
```

`trio setup` changes outside the repo (all reversible with `trio setup --remove`):
- MCP entry named `trio` via `claude mcp add --scope user`, `codex mcp add`, `agy mcp add`
- Skill copied to `~/.claude/skills/trio/`, `~/.codex/skills/trio/`, `~/.gemini/config/skills/trio/`
- `~/.config/trio/config.toml` written with the defaults above

## Build order

1. Create the repo and commit this design.
2. **Probe the three tools** with one trivial headless call each at the lowest
   effort; save the raw output as test fixtures. Confirms: JSON shape, usage
   fields, session resume, effort and model flags, answer formats, permissions, and
   whether a headless worker can call MCP tools. Update the design with what
   comes back.
3. Write the task-by-task build plan from the updated design.
4. Config, store, adapters, runner, tested against the fake tools.
5. Team logic: modes, spend table, ceiling rules, depth guard, step engine.
6. MCP server, tested by piping protocol messages to it.
7. CLI, `setup`, `doctor`, and the skill.
8. Run `trio setup`, then the end-to-end checks below.

## Verification

- `python3 -m unittest discover -s tests` passes (fake tools, no credits used).
- Piping `initialize`, `tools/list` and a `tools/call` to `trio mcp` returns
  valid replies.
- `trio doctor` is green: three tools found and logged in, and `claude mcp
  list`, `codex mcp list`, `agy mcp list` each show `trio`.
- Real run in an empty scratch folder at the cheapest setting:
  `trio run --mode pair --spend low "create hello.txt containing hi, then have the checker confirm it"`.
  The file exists, `trio status` shows a doing job and a checking job on two
  different tools with token counts, and the run prints a usage line.
- `trio run --mode lead --spend low` on a two-part toy task: the manager's plan
  produces two worker jobs and one review, all visible in `trio status`.
- From inside each of the three tools in turn: "use trio, low spend: ask the
  other two what 2+2 is". Jobs appear in `trio status`, answers come back.
- Ceiling: `--cap 1` stops the first job over its cap with a clear message. From
  inside a tool, `trio cap <run> 100000` lets the manager go on; a `trio run` is
  started again with a higher `--cap`.
- Depth: a worker asked to start a team is refused.
- `trio setup --remove` leaves no MCP entry or skill behind in any tool.

All of these were run on 2026-12-11 except the interactive sessions inside
Codex and Antigravity; the results are under "Real-tool findings" above.
