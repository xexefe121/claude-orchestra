# How it works

## Codex leads on macOS

The [Codex skill](../codex/skills/orchestra/SKILL.md) uses the Code tab in
Claude Desktop. Codex checks the project, submits a tagged task, revisits
the session by ID and verifies the result. The local desktop-state helper
records observed status. It cannot send tasks or watch the UI by itself.
The optional Neon runner in this skill uses the signed-in Antigravity
desktop app for optimization. Its conversation IDs stay with that runner.

## Claude leads

The Claude skill tells Opus when to work inline and when to delegate.
One small runner starts each large bounded worker task: codex-run for sol,
agy-run for Gemini 4 Neon through the Antigravity CLI. No workflow files,
task board, brief/report templates, or review chains are required.
The skill and runner are the source of truth.

## Five steps

1. **Inline or delegate:** Opus handles small work and defects it can locate.
   sol handles large bounded work and computer use. Gemini 4 Neon profiles
   bottlenecks and optimizes measured performance. Compare the same workload
   before and after and check for regressions. Sonnet handles frontend as a native
   background subagent. Every delegation needs acceptance evidence.
2. **Dispatch:** write a 200 to 400 word scratch prompt: Outcome, Where,
   Constraints, Acceptance. Pass it to codex-run or agy-run in the background.
   Keep working in disjoint files; at most two writers, sol and neon counted
   together. Wait for notification, not polling. codex-run defaults to
   `gpt-6.1-sol`, agy-run to `gemini-4-neon-medium`; both default to effort
   `medium` and no timeout unless `-TimeoutMin` is given.
3. **Review:** Opus checks acceptance results and relevant diff hunks.
   UI work needs a screenshot. No routine model reviewers.
4. **When the result is wrong:** Opus fixes clear defects inline. Resume once
   only for a large fix. A second failure returns to Opus to rescope or escalate.
5. **Handoff:** near 200k chat context, write `.orchestra/handoff.md`, at most
   40 lines. Record goal, readiness, done/running work, run/thread/conversation IDs,
   decisions, next action, and backlog. Continue in a new chat with "takeover".

## Runner and state

Windows uses `scripts/codex-run.ps1`; macOS/Linux use `scripts/codex-run.py`.
The runner starts `codex exec`, forces standard service tier, limits tool
output, and adds shell and git rules. It captures output and enforces a deadline only when one is given.
Windows uses a job object to stop the worker and descendants together.
Output is a status/token summary followed by a bounded final message.
Run artifacts live in `.orchestra/runs/`: metadata `.json`, events `.jsonl`,
stderr `.err.log`, and final message `.last.md`. They are diagnostics, not
workflow files. The runner creates `.orchestra/.gitignore` when absent.

## Antigravity runner (agy-run)

Windows uses `scripts/agy-run.ps1`; macOS/Linux use `scripts/agy-run.py`.
Both run one task through the official Antigravity CLI, `agy`, in headless
print mode with the project folder as the working directory:
`agy --model gemini-4-neon-<effort> --output-format stream-json
--dangerously-skip-permissions --disable-slash-commands [--conversation <id>]
[--print-timeout <n>s] --print=<prompt>`. The prompt travels as one
`--print=` argument so a prompt that begins with `-` is safe; stdin is closed
without data. The runner appends output, git, attribution, browser, and
blocked-task rules to the prompt (plus the PowerShell 5.1 shell rule on
Windows). On Windows a command line over 32,000 characters fails before
launch with a request to shorten the prompt.

Neon only: there is no model parameter. The runner builds the slug from the
validated effort (`low`, `medium`, `high`, `xhigh`), checks it against
`^gemini-4-neon-(low|medium|high|xhigh)$`, and refuses to launch otherwise.
It also checks the full command line for exactly one `--model` with a neon
slug, and compares the model `agy` reports in its `init` event; a mismatch
kills the whole process tree and fails the run.
No environment variable changes the model. The binary comes from
`ORCHESTRA_AGY` (used by the tests for a fake CLI), then `agy` on `PATH`,
then on Windows `%LOCALAPPDATA%\Microsoft\WinGet\Links\agy.exe`.

Timeouts: none by default and no upper cap. With `-TimeoutMin` above 0, `agy`
gets `--print-timeout <seconds>s`, and the runner kills the whole process tree
at that limit plus 60 seconds as a backstop (a job object on Windows, plus
`taskkill` in the Python runner there; a process group on macOS/Linux). Resume a run with `-Resume`/`--resume`
and the conversation ID from its status line; the runner passes it as
`--conversation`.

Run files in `.orchestra/runs/` use the same id format as codex-run with an
`agy-` prefix: raw stdout NDJSON in `.jsonl`, stderr in `.err.log`, the final
response in `.last.md`, and metadata in `.json` (worker `agy`, model, effort,
conversation ID, status, exit code, seconds, token usage, resume ID, prompt
size, start and finish times). The final response is the `result` event's
`response`, or the streamed `agent_response` text when no result event
arrives. Token counts: `in` is input plus cache-read tokens, `cached` is the
cache-read share of `in`, and `out` is output tokens.

Status mapping: `done` when `agy` exits 0 and the result status is `SUCCESS`;
`timeout` when the result reports `print_timeout` or the backstop killed the
run; otherwise `failed`, with the result error or the last stderr line in the
output. The runner exits 0 for `done` and 1 otherwise, like codex-run.

`/orchestra`, explicit dispatch requests, "takeover", or "handover" activate
the skill in the current chat. Old folders and memory notes do not activate it.
Opus is the only reviewer. Astra then Fable are for named blockers only.

## Computer use and limits

Computer use is sol only; agy-run has none.
`-ComputerUse` requires the Codex desktop app and native `node_repl`/Sky tool.
Windows checks the app and holds one machine-wide GUI lock. The worker must
preflight native control and return an end-state screenshot path.
See [computer-use.md](../skills/orchestra/computer-use.md).

Workers run with full disk access and no approval prompts. Prompt rules are
not isolation; GUI workers control the real desktop. Use a separate account
or VM for stronger limits. macOS/Linux are verified by mock tests in CI only;
live runs and computer use on macOS are not yet verified by the author.
