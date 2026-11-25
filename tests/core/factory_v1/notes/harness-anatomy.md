# Harness anatomy · Day 1

Agent = model + harness. The model returns text and tool requests. Everything
else is code I own.

## What I already built in Month 3, and its harness name

| Month 3 part | Harness part | Where it will live here |
|---|---|---|
| controller loop (`run_agent`, max calls, deadline) | the loop and its stop rules | `loop.py` (Day 2), budgets (Day 9) |
| `run_tool`, argument models, error codes | tools | `tools.py` (Days 2 and 3) |
| approvals for effects | permissions | `permissions.py` (Day 3) |
| checkpoints and state | session log, resume | `session.py` (Day 7) |
| tracing | session log, run history | `session.py` (Day 7), factory history (Day 22) |
| evals on scenarios | harness evals | `bench.py` (Day 13) |
| replay driver | scripted model | `model.py` (today) |

## What a coding harness adds that my Month 3 agent did not have

- instruction files (`AGENTS.md`) and prompt assembly: Day 4
- context management (offloading, compaction, notes): Day 5
- a workspace jail and command rules: Day 3
- hooks and backpressure: Day 6
- goals checked by evidence, long-running loops: Days 8 to 11
- subagents and skills: Day 12

## One sentence I can defend

A scripted turn file is what a model "says"; whether a file changes, a
command runs or the run is called done is decided by my code.
