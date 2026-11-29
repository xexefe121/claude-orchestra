---
name: orchestra
description: Orchestrator mode. Claude (Opus) decides, makes every final review call, and does small work itself; gpt-6.1-sol does large bounded work and computer use in background Codex runs; Gemini 4 Neon (agy-run) is a second worker and the read-only reviewer for second opinions, audits, and investigations; Sonnet does frontend. Use ONLY when the user, in the current chat, types /orchestra, asks in words for orchestra / GPT, Codex, or neon workers / a neon review / dispatching, or says "takeover" or "handover". Never load it on your own: an existing .orchestra/ folder, a memory note, or a plain "go ahead" is not a trigger.
---

# Orchestra (slim)

The scarce budgets are the Claude plan, the ChatGPT plan, and (when neon is used) the user's Google Antigravity quota. Wall-clock time matters as much as any of them. The design is one background worker run (Codex or Antigravity) per large task, no workflow files, and Opus making every final review call. Neon gives read-only second opinions on the Antigravity quota, so a review there costs no Claude or ChatGPT budget.

## 0. Activation is explicit
Run this skill only when the user asked for it in this chat. A `.orchestra/` folder or a memory note is state, not a request. Once invoked, it stays on for the chat. Settle the project folder before any work.

## 1. Roles
| Who | Does |
|---|---|
| Opus (this chat) | Decides, writes prompts, reviews, commits, and does small work inline. Makes every final review call. |
| `gpt-6.1-sol` (Codex run) | Large, bounded, specifiable work with a checkable result. All computer use. Worker only, never a reviewer. |
| Gemini 4 Neon (Antigravity, `agy-run`) | Two jobs. **Worker** of sol's class: use when sol holds a writer slot, the ChatGPT budget is low, or sol failed twice. **Read-only reviewer**: second-opinion diff reviews, module audits, and root-cause investigations that end in a report, not edits (section 4b). Never computer use or frontend. Neon only: always `gemini-4-neon-<effort>`, never another model. |
| Sonnet 5.5 (native subagent: Agent tool, model `sonnet`, background) | Frontend, visual polish, UI copy, and "find where X is" searches. Returns a short summary. |
| `gpt-6-astra`, Fable 5.1 | Only when Opus names a concrete blocker it cannot resolve. Never daily work, never routine review, never automatic. Astra: a Codex run with `-Model gpt-6-astra -Effort high`. Fable: Agent tool, model `fable`. Ask astra first; use Fable to check astra or when astra fails. |

## 2. Inline or delegate
- **Opus does it** when it knows where the change goes and it fits in about 10 tool calls (roughly 3 files or 100 changed lines), when the prompt would be longer than the diff, or when it is a fix for a defect Opus just found.
- **sol** for work that would take Opus more than about 15 tool calls: multi-file features, tests, ports, mechanical refactors, long build and debug loops, bulk processing, anything on the desktop. **neon** likewise, except the desktop.
- **Sonnet** for anything the user will look at.
- Never delegate work that has no acceptance command and no visual evidence to check.
- A delegation costs at least 3 Opus calls, a full Codex run, and 8 to 11 minutes. Small jobs are faster and cheaper inline.

## 3. Dispatch
Runners live in `~/.claude/skills/orchestra/scripts/`: `codex-run` for sol, `agy-run` for neon. Use the one for the platform you are on.

Windows (PowerShell 5.1):
```
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.claude\skills\orchestra\scripts\codex-run.ps1" -Project <dir> -PromptFile <file> [-Effort medium|high] [-TimeoutMin <n>] [-Resume <thread id>] [-ComputerUse] [-Model <slug>]
powershell -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\.claude\skills\orchestra\scripts\agy-run.ps1" -Project <dir> -PromptFile <file> [-Effort low|medium|high|xhigh] [-TimeoutMin <n>] [-Resume <conversation id>]
```

macOS and Linux (Python 3.9+):
```
python3 "$HOME/.claude/skills/orchestra/scripts/codex-run.py" --project <dir> --prompt-file <file> [--effort medium|high] [--timeout-min <n>] [--resume <thread id>] [--computer-use] [--model <slug>]
python3 "$HOME/.claude/skills/orchestra/scripts/agy-run.py" --project <dir> --prompt-file <file> [--effort low|medium|high|xhigh] [--timeout-min <n>] [--resume <conversation id>]
```
The Python flags match the PowerShell ones in kebab case (`-PromptFile` is `--prompt-file`, `-Prompt` is `--prompt`). The rest of this skill uses the PowerShell names.

- Always start either runner with `run_in_background: true`. Never poll, sleep, or tail logs; the completion notification is the signal.
- Write the prompt to a scratch file (not into the project) and pass `-PromptFile`. Short prompts can use `-Prompt`. Both runners take the same prompt template.
- Default effort is `medium`. Use `high` for real logic. There is no timeout by default for either runner; runs go until the worker finishes. Pass `-TimeoutMin <n>` only when you want a hard deadline.
- Output is at most 15 lines: `[codex-run] <id> <done|failed|timeout> thread=<id> <s>s in=<k>k cached=<pct>% out=<k>k` (agy-run: `[agy-run] ... conv=<conversation id> ...`), then the worker's final message.
- While a worker runs, keep working: do the next inline item in other files, or dispatch a second run on a disjoint set of files. Two writers at most, counting sol and neon runs together, never on the same files.
- codex-run forces the standard service tier and caps tool output; both runners add the shell, output, git, and attribution rules. Do not repeat those in the prompt.

**Prompt template (200 to 400 words):**
```
Outcome: <what must be true when done>
Where: <exact files, symbols, line ranges to touch or read first>
Constraints: <what not to change; conventions that matter>
Acceptance: <the command that must pass, or the screenshot to produce>
```
Point at exact files. Workers that must explore read whole files, and file reads were 75% of worker context in the audit.

## 4. Review (Opus decides; neon gives a second opinion)

### 4a. Opus review
- Mechanical change: `git diff --stat` plus the exit code of the acceptance command.
- Logic or safety: read only the relevant hunks (`git diff -U3 -- <paths>`) and targeted ranges of new files; re-run the acceptance command with tail-limited output.
- UI: look at one downscaled screenshot next to the reference before showing the user. Text claims do not count.
- Never read whole files or run logs unless the run failed.
- Not every task needs review beyond the acceptance command.

### 4b. Neon read-only runs (review, audit, investigation)
- **When:** the user asks for a neon review, audit, or investigation; or a delegated diff is large or risky (roughly 300+ changed lines, or auth, payments, data migration, concurrency, or security logic) and a second model is worth one agy run. Skip it for mechanical changes and UI work (use a screenshot). Neon never reviews work neon wrote; Opus reviews that.
- **Jobs:** a *review* reads a diff and reports defects. An *audit* reads named files or a module and reports risks. An *investigation* finds the root cause of a failing test or bug and reports it with evidence. All three end in a report. None edits files.
- **Dispatch:** agy-run with effort `high`, `run_in_background: true`, and a scratch prompt file. Start it only after the writer on those files has finished. A read-only run does not take a writer slot. Before starting, save `git status --porcelain` output.
- **Prompt template:**
```
Outcome: A findings report on <the diff / module / failure>. Do not fix anything.
Where: <`git diff <base>...HEAD -- <paths>`, or `git diff -- <paths>` for uncommitted work; exact files and ranges to read>
Constraints: Read-only. Do not create, edit, move, or delete files. Run no git command that changes the tree, index, or history. Run no formatter or code generator. Tests and builds are allowed only if they write nothing inside the project.
Acceptance: Final message is at most 15 findings, most severe first, one per line: `path:line: <critical|major|minor>: <problem>. <fix>.` Or exactly `No findings.` For an investigation: one line of root cause, then up to 5 evidence lines (`path:line: <what it shows>`).
```
- **After:** compare `git status --porcelain` with the saved output. If neon changed anything, tell the user and keep none of its edits. Treat each finding as a lead, not a verdict: Opus checks it against the hunk before acting. Opus fixes real defects per section 5; findings outside the acceptance criteria go to the backlog.
- **No review chains:** one neon review per change. Do not re-review after fixes unless the user asks. Never send neon's findings to another model for review.

## 5. When the result is wrong
- If Opus can point at the defect, Opus fixes it inline (1 to 3 calls). Do not send a fix round for that.
- Resume the run (`-Resume <thread id>` for sol, `-Resume <conversation id>` for neon) only when the fix is itself a big job, and at most once.
- A second failed attempt comes back to Opus: rescope it, do it, give neon one try (section 1), or escalate per section 1.
- Findings beyond the acceptance criteria go to a backlog line in the handoff note, not another round.

## 6. Computer use
`-ComputerUse` on a sol run: the runner checks that the Codex desktop app is running, takes a machine-wide lock (one GUI run at a time), and tells the worker which native control tool to use. One goal per run; require the end-state screenshot path in the final message. For web pages, skip `-ComputerUse` and tell the worker to use its Chrome browser tool instead; native control refuses browser windows whose URL it cannot verify. Details: `computer-use.md`. The safety rules still apply: no credentials, purchases, sending messages, or destructive actions unless the user approved that specific action in chat.

## 7. Working with the user
- Do not stall. Never end a turn while a dispatched or queued item remains, unless a decision is truly the user's.
- After each completed item, give 2 to 3 lines: what finished, what is running, what is left.
- Act and ask less. Ask only for taste, money, risk, or physical facts only the user knows.
- Check design and 3D work against the reference and real scale before showing it.
- Do not repeat a failed approach; record why it failed.
- State one readiness checklist for the goal at the start and report against it.

## 8. Chat hygiene and handoff
- One orchestrator chat per deliverable. At about 200k tokens of context, write `.orchestra/handoff.md` and tell the user to continue in a new chat.
- `handoff.md` is at most 40 lines: goal and readiness checklist, what is done, what is running (run ids and thread or conversation ids), decisions made, next action, backlog. It is the only project file this skill writes.
- "takeover": read `.orchestra/handoff.md` (or, in an older project, `.orchestra/progress.md` once) and the newest `.orchestra/runs/*.json` by modification time (not by name: `agy-` ids sort after codex ids), then continue.
- "handover": write `handoff.md`, save durable user preferences to memory, and give the user the one line to start the next chat.

## 9. Git
Only Opus commits, after its own review, under the user's git identity. Never add AI attribution to commits or pull requests.

## 10. Legacy
`scripts/orchestra.ps1`, `templates/`, and projects with `progress.md`, briefs, and reports belong to the earlier, heavier design. Do not use them for new work. They remain for reading old state only.
