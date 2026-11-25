# Harness map · Day 14

Each part I built, and the part of Claude Code that does the same job.
"Not checked" means this map names no source for that cell. It does
not mean the product lacks the part. Sources are numbered at the end.
Products change: the course read these pages in November 2026.

1. The loop: `loop.py`. Claude Code: the agent loop [1][2].
2. Request assembly with a stable prefix: `prompt.py`. Claude Code:
   prompt caching [2].
3. Instruction file: `AGENTS.md`. Claude Code: `CLAUDE.md`, or
   `AGENTS.md` when a project has no `CLAUDE.md` [3].
4. Path jail and permission policy: `permissions.py`. Claude Code:
   permission rules and modes, such as plan mode [4], and an opt-in
   sandbox for shell commands' files and network [5].
5. Offload and compaction: `context.py`. Claude Code: compacts the
   conversation into a summary [1][2].
6. Hooks and stop checks: `hooks.py`. Claude Code: hooks, with a Stop
   hook [6].
7. Goal with evidence: `goal.py`. Claude Code: `/goal` [7].
8. Budgets and stop reasons: `budget.py`. Claude Code: the Agent SDK
   ends a run with `error_max_turns` or `error_max_budget_usd` [2].
9. Judge in its own context: `judge.py`; mine plays back verdicts
   written by hand, no model. Claude Code: `/goal` asks a separate
   evaluator, a model that reads the conversation, not the files [7].

10. Fresh session per item, progress file: `backlog.py`. Claude Code:
    not checked; the method is in [8].
11. Subagents: `subagent.py`. Claude Code: subagents, each in its own
    context window [9].
12. Skills: `skills.py`. Claude Code: skills, a `SKILL.md` each [10].
13. Session log and resume: `session.py`. Claude Code: not checked.
14. Bench: `bench.py`. Not a product part: my own measurement. The
    words for it (task, trial, grader) are in [11].

Runner: `runner.py`. Claude Code runs headless as `claude -p` [12],
and inside GitHub workflows through its GitHub Action [13].
What mine does not have: a live model, an OS sandbox, network rules,
MCP servers for outside tools [14], parallel agents, a user interface.

## Sources

[1] https://code.claude.com/docs/en/how-claude-code-works
[2] https://code.claude.com/docs/en/agent-sdk/agent-loop
[3] https://code.claude.com/docs/en/memory
[4] https://code.claude.com/docs/en/permission-modes
[5] https://code.claude.com/docs/en/sandboxing
[6] https://code.claude.com/docs/en/hooks-guide
[7] https://code.claude.com/docs/en/goal
[8] https://www.anthropic.com/research/effective-harnesses-for-long-running-agents
[9] https://code.claude.com/docs/en/sub-agents
[10] https://code.claude.com/docs/en/skills
[11] https://www.anthropic.com/research/demystifying-evals-for-ai-agents
[12] https://code.claude.com/docs/en/headless
[13] https://code.claude.com/docs/en/github-actions
[14] https://code.claude.com/docs/en/mcp

Checked by me: row 7, November 2026.
