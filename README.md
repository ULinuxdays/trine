# trio

trio lets three AI coding tools, Claude Code (`claude`), Codex (`codex`) and Antigravity
(`agy`), hand work to each other. You pick a mode for how they work together and a spend
level for how hard they work, and trio meters their tokens against a ceiling.

It needs Linux, Python 3.11 or newer at `/usr/bin/python3` (standard library only), and the
tools you put on a team, signed in. Jobs look up bare tool names only in absolute `PATH` entries.

## Install

```
./trio setup     # registers trio in each tool, installs the skill, links ~/.local/bin/trio
trio doctor      # checks each tool (found, version, signed in, trio registered, skill installed)
                 # and the ~/.local/bin/trio link; exits non-zero on any problem
```

`setup` prints each change and creates `~/.config/trio/config.toml` if missing.
trio rejects unknown config keys and names the offending key in the error line.
Open sessions reload edits on the next trio call. State and logs live in `~/.local/state/trio`.

## From the terminal

```
trio run --mode lead "add dark mode to the settings page"
trio run --mode council --spend medium "should we move the cache to sqlite?"
trio run --mode relay "add retries to the HTTP client"
trio run --mode pair --cap 200k "fix the failing date test"
trio status            # the newest five runs; trio status r7 for one run
trio log j3            # a job's full answer
trio stop r7           # stop a run; trio stop j3 cancels one job
trio cap r7 2M         # raise the ceiling of a run an agent is still driving (0 for none)
trio usage             # tokens trio's jobs used per day, last 7 days (--days N)
```

`trio run` exits 0 when done, 3 when done with review issues left unresolved, 1 when stopped or
failed, 2 when trio refuses the command (bad usage, an unknown run or tool, a missing program), 130
when interrupted. `--manager` and `--workers codex,agy` set the roles; `--cwd` sets the folder.

## From inside Claude Code, Codex or Antigravity

Say it in plain words, for example:
> use trio, lead mode, low spend: add dark mode to the settings page

The agent you are talking to becomes the manager. It starts a run, hands jobs to the
other tools, reviews their work, and ends by telling you the run's usage.

The first time, your tool may ask you to approve trio's tools; allow them. With nobody there
to ask (a headless session), Claude Code needs `--allowedTools`, Codex needs
`--approve-for-me`, and Antigravity needs allow rules in its own settings: it names the rule
when it refuses, for example `mcp(trio/team_start)`.

## Modes

| Mode | Shape | Good for |
|---|---|---|
| `lead` | One manager plans, hands out and reviews; two workers build | Building things |
| `council` | All three answer, read each other's answers, revise; one merged answer | Decisions, designs, stubborn bugs |
| `relay` | Plan, build, check, each by a different tool | Changes that need a check |
| `pair` | One does, one checks | Cheapest collaboration |

When you don't name the workers, Codex takes the checker's seat in `relay` and `pair`
if it is on the team: its read-only sandbox can still run tests.

Add your own under `[modes.<name>]` in the config.

## Spend levels

| Spend | Manager effort | Worker effort | Worker subagents | Skills in jobs | Review rounds | Jobs at once | Ceiling |
|---|---|---|---|---|---|---|---|
| `low` | medium | low | none | off | 1 | 2 | 300k tokens |
| `medium` | high | low | up to 2 | off | 2 | 2 | 1M |
| `high` | xhigh | medium | up to 4 | on | 3 | 3 | 3M |
| `max` | max | high | any | on | 5 | 3 | none |

Antigravity runs at `high` when a level asks for more. The ceiling counts fresh input plus output
tokens. Edit the levels in the config. With skills off, jobs on Claude and Antigravity start
without your skills and slash commands, which about halves what a Claude job costs to start
(roughly 14k to 7k tokens). Set `skills = true` under `[spend.<level>]` to give them back.

Set `day_ceiling` in the config for all runs combined (default 0 for none). At the daily cap,
jobs finish but no job or run starts until midnight. Codex reports usage only at turn end. A Codex
job stopped before it has reported any usage counts as its cap or, if larger, its prompt's estimate.

## Known limits

- Inside a tool, trio meters and limits only delegated jobs. You set the manager's effort there.
- Workers share a folder. trio asks the manager to split files among them but doesn't enforce it.
- A job over its budget is stopped only as promptly as its tool reports usage.
- Claude jobs run with background commands switched off.
- A Claude job costs about 18k tokens more when no job like it ran in the last hour or so: Claude
  Code writes its prompt cache then, and trio counts cache writes. A job with another answer
  format pays it separately, so a `lead` manager uses one format for its plan and its reviews.
- A read-only job (a checker, a council answer) can run commands only on Codex. Claude refuses them
  and carries on; Antigravity refuses what nobody is there to approve. trio tells the worker so, and
  if a call is refused anyway it asks once more for an answer. To allow a command, add a rule to
  Antigravity's own settings, for example `command(pytest)` under `permissions.allow`.
- A `trio run` that stops at its ceiling cannot be continued: start it again with a higher
  `--cap`. `trio cap` is for a run an agent inside a tool is still driving.
- After all jobs finish, `trio status` shows a run driven inside a tool as `idle`, never `done`.
- A dead runner can leave a job `running` for up to about 15 seconds before trio marks it `failed`.
- Workers are kept from starting teams by their environment and their place in the process
  tree; a worker that detaches itself from both is not caught.
- When a job ends, trio also stops whatever the tool started that still carries the job's
  marker in its environment. It misses processes started with a cleaned environment.

## Uninstall

```
trio setup --remove
```

This removes the registrations, the skill files and the link, reporting any failed removal
as `✗` and exiting non-zero. It leaves the config and the state folder and prints where they are.
