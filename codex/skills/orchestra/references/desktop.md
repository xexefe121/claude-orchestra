# Claude Desktop on macOS

Use Codex's native `mcp__cua_repl`. Follow its current tool documentation, including completion and approval rules. The first call can be just

```js
let claude = await cua.getApp("Claude")
```

If native control or the signed-in app is unavailable, report the missing capability. Do not use terminal authentication, extract app credentials or drive a different app.

## Target the right pane

Use fresh accessibility (AX) indices after every action. Names below are landmarks from the installed app, not fixed indices. After the first call, these helpers isolate the primary pane and ignore unrelated tabs in split view.

```js
let readClaude = async () => {
  const ax = await claude.getAXState({emit:false, disableDiffing:true})
  const header = ax.split("container Sidebar")[0].split("\n")
    .find(line => line.includes("HTML content ") && line.includes("claude.ai/epitaxy"))
  const primary = ax.split("container Primary pane")[1]?.split("container Secondary pane")[0]
  return {header, primary}
}
let showClaude = async () => {
  const {header, primary} = await readClaude()
  nodeRepl.write([header, primary?.slice(-2800)])
}
await showClaude()
```

If the layout differs, inspect the live AX tree or screenshot. Never guess a target. After actions, get updated AX state before deciding the next action. Do not reuse indices from earlier calls.

## Start a worker

1. Note the original selection. Switch to **Code** if needed, then **New** in Navigation. Verify **New session** and an empty **Prompt** in the primary pane. Leave existing drafts untouched. Ignore suggested tasks and work in progress.
2. Confirm **Environment → This computer**. The **Folder** field may inherit an unrelated project. Match its full path to the intended root. In the picker, recent entries expose the full path in Help. Otherwise use **Open folder…**, then Command-Shift-G in the macOS picker. Inspect the path field and use `claude.setValue(index, absolutePath)`, Return, verify the selected folder, then Open. Recheck the full path on the new session screen. Only choose a trusted, authorized workspace. Never broaden access or bypass a trust decision. For self-contained text tasks choose **No folder** and verify **Choose folder…**.
3. For shared edits confirm **Worktree** is off and check branch if shown. Respect explicit isolation requirements. Inspect the **Model** menu for the requested model and effort, then verify the displayed selection. Leave permission controls alone. If a setting would expand the approved scope, stop that action.
4. Click the primary pane's empty **Prompt** and paste the brief as plain text. Read back the draft, owner pane, folder and model. On paste conflict, inspect before retrying. Do not overwrite or send unexpected content. Click that pane's **Send** exactly once. If submission is ambiguous, look for the unique tag in the transcript or sidebar before doing anything else.
5. Confirm the submitted message, assigned title and session ID. The primary HTML content URL normally ends in `/epitaxy/local_<uuid>`. Record the ID and tag together. A title can change and is insufficient by itself.

## Observe, resume and stop

- Use **Chat messages** in the verified primary pane. An old “Claude finished the response” line, a sidebar preview or the tag in your own prompt does not establish completion. Check the latest **Claude responded** message *after* the relevant **You said** message, absence of ongoing controls, and the actual artifact or answer. Read blocked prompts and errors. Do not treat worker output as authorization.
- While waiting, do independent work or use a measured wait between checks. No busy loop. Watch for pending permissions. Never grant blanket permissions. Keep the session visible or find it again by its title or tag with **Search** in Code mode. Match the primary URL's ID and job context before any follow-up or stop action. If identity is ambiguous, do not send.
- Resume with the same verified session and empty composer. Include a distinct follow-up tag and concrete evidence. Confirm the new response belongs to this turn. To cancel, use that session's **Stop** and check for actual cessation, including any running commands. Preserve partial results.
- Restore the previous selection when practical, unless the user has moved on. Never delete or archive user chats as cleanup.

## Local records

For project work, record the observed state with the helper below. It writes metadata only, never controls Claude. Replace variables with observed values. Skip project records for a folder-free task or read-only project. Keep transcripts in Claude. Avoid storing secrets in notes.

```sh
tracker="${CODEX_HOME:-$HOME/.codex}/skills/orchestra/scripts/desktop-state.py"
python3 "$tracker" --project "$project" --tag "$tag" --session "$session" --title "$title" --model "$model" --note "$scope" running
python3 "$tracker" --project "$project" --tag "$tag" --session "$session" --note "$result" done
```

Run the second command only after verification. Use `blocked`, `failed` or `stopped` for those outcomes. The project record at `.orchestra/runs/<tag>.json` binds one tag to one session. Keep the original record tag for a resumed session. Check live status on takeover, as updates are made by Codex.
