#!/usr/bin/env python3
"""Headless Antigravity (Gemini 4 Neon) runner for orchestra; Python 3.9+, standard library only.

Talks to the local Antigravity language server over HTTP: creates or reuses an Antigravity project
rooted at --project (so file writes there need no approval), starts a conversation on
gemini-4-neon-<effort>, waits until it is idle, and prints a codex-run style summary.
Verified on macOS; Windows and Linux are covered by mock tests only.
"""
import argparse, datetime as dt, hashlib, json, math, os, shutil, signal, socket, subprocess, sys, time, uuid
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

WINDOWS = os.name == "nt"
LS = "exa.language_server_pb.LanguageServerService/"
CS = "product.v1.ConversationService/"
BLOCK_POLLS, IDLE_POLLS = 5, 10  # Polls an approval prompt / a reply-less idle state may last.
GUIDANCE = """You run headless: nobody can answer questions or approve prompts.
Focus on profiling and optimization. Measure the same workload before and after changes.
Report commands, units, sample counts and correctness checks. Flag missing evidence or regressions.
Do not delegate to other agents, invoke skills or control the desktop.
Work only inside {project}. Writing files outside it raises an approval prompt and stalls the run.
Do not open a browser or ask the user questions.
{shell}
Keep tool output small: read line ranges or filter; never print whole large files or logs.
Touch only what the task needs. Do not run git commands that change history (commit, push, reset, rebase, checkout, stash, clean).
Never add AI attribution anywhere.
If blocked, stop and say exactly what is missing.
Final message under 300 words: files changed, commands run with results, open risks."""


def gemini_home():
    return Path(os.environ.get("ORCHESTRA_GEMINI_HOME") or Path.home() / ".gemini")


class Api:
    def __init__(self, port, token):
        self.base, self.token = "http://127.0.0.1:%d/" % port, token

    def __call__(self, method, body, timeout=30):
        request = urllib.request.Request(self.base + method, data=json.dumps(body).encode("utf-8"), method="POST", headers={
            "Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            try: message = json.loads(error.read()).get("message", "")
            except (ValueError, AttributeError): message = ""
            raise RuntimeError(("%s: HTTP %d %s" % (method, error.code, message)).strip()) from None


def launch():
    # Best effort; only the macOS path is verified.
    try:
        if sys.platform == "darwin":
            return subprocess.run(["open", "-g", "-a", "Antigravity"], capture_output=True, timeout=20).returncode == 0
        if WINDOWS:
            exe = Path(os.environ.get("LOCALAPPDATA") or "missing") / "Programs" / "Antigravity" / "Antigravity.exe"
            if not exe.is_file(): return False
            os.startfile(str(exe))
            return True
        exe = shutil.which("antigravity")
        if not exe: return False
        subprocess.Popen([exe], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def hub(wait=90):
    deadline = None
    while True:
        files = sorted((gemini_home() / "antigravity" / "daemon").glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for path in files:
            try:
                info = json.loads(path.read_text(encoding="utf-8"))
                port, token = int(info["httpPort"]), str(info["csrfToken"])
                with socket.create_connection(("127.0.0.1", port), timeout=2): pass  # Stale files outlive a quit app.
                return Api(port, token)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if deadline is None:
            if os.environ.get("ORCHESTRA_NEON_NO_LAUNCH") or not launch():
                raise RuntimeError("BLOCKED: Antigravity is not running (no live language server); open the Antigravity app and sign in.")
            deadline = time.monotonic() + wait
        elif time.monotonic() >= deadline:
            raise RuntimeError("BLOCKED: Antigravity did not start its language server within %d s; open the app and sign in." % wait)
        time.sleep(1)


def uri_path(uri):
    path = urllib.parse.unquote(urllib.parse.urlparse(uri).path)
    if WINDOWS and len(path) > 2 and path[0] == "/" and path[2] == ":": path = path[1:]
    return os.path.normcase(os.path.normpath(path)) if path else ""


def project_id(api, folder):
    want = os.path.normcase(os.path.normpath(str(folder)))
    for path in sorted((gemini_home() / "config" / "projects").glob("*.json")):
        try: project = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError): continue
        if not isinstance(project, dict) or not project.get("id") or project.get("archived"): continue
        for resource in (project.get("projectResources") or {}).get("resources") or []:
            if uri_path(resource.get("folderUri") or (resource.get("gitFolder") or {}).get("folderUri") or "") == want:
                return project["id"]
    # The server stores a project created without an id under an empty file name, so always send one.
    new_id, uri = str(uuid.uuid4()), folder.as_uri()
    name = "orchestra %s %s" % (folder.name, hashlib.sha1(uri.encode("utf-8")).hexdigest()[:6])
    api(LS + "CreateProject", {"project": {"id": new_id, "name": name,
        "projectResources": {"resources": [{"folderUri": uri}]}}, "backend": "BACKEND_TYPE_LOCAL"})
    return new_id


def pick_model(api, model, effort):
    configs = api(LS + "GetCascadeModelConfigData", {}).get("clientModelConfigs") or []
    by_id = {c.get("modelId"): c for c in configs if c.get("modelId")}
    for candidate in (model + "-" + effort, model):
        if candidate in by_id:
            quota = by_id[candidate].get("quotaInfo") or {}
            return candidate, quota.get("remainingFraction"), quota.get("resetTime", "")
    raise RuntimeError("Model %s is not offered by this Antigravity account; neon ids: %s" %
                       (model, ", ".join(sorted(k for k in by_id if "neon" in k)) or "none"))


def steps_of(api, conversation):
    return api(LS + "GetCascadeTrajectorySteps", {"cascadeId": conversation}).get("steps") or []


def reply_text(step):
    reply = step.get("plannerResponse") or {}
    return reply.get("modifiedResponse") or reply.get("response") or ""


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--project", default=os.getcwd()); prompts = parser.add_mutually_exclusive_group()
    prompts.add_argument("--prompt"); prompts.add_argument("--prompt-file")
    parser.add_argument("--effort", choices=("low", "medium", "high", "xhigh"), default="medium")
    parser.add_argument("--model", choices=("gemini-4-neon",), default="gemini-4-neon"); parser.add_argument("--timeout-min", type=float, default=0)
    parser.add_argument("--resume", default="", help="conversation id of an earlier neon run")
    args = parser.parse_args()
    if not math.isfinite(args.timeout_min) or args.timeout_min < 0:
        parser.error("--timeout-min must be 0 (no timeout) or a positive number of minutes")
    timeout = args.timeout_min * 60 if args.timeout_min > 0 else None
    poll = float(os.environ.get("ORCHESTRA_NEON_POLL") or 3)
    now = lambda: dt.datetime.now(dt.timezone.utc).isoformat()
    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    record = dict(id=run_id, worker="antigravity", status="failed", conversation_id=args.resume, project_id="",
                  model=args.model, effort=args.effort, seconds=0, input_tokens=0, cached_input_tokens=0,
                  output_tokens=0, quota_remaining=None, exit_code=1, started=now(), finished=None)

    def stop(*_): raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, stop)  # A killed runner cancels the Antigravity run too.
    base = api = None; baseline = 0; failure, final, started = "", "", time.monotonic()
    try:
        project = Path(args.project).resolve(strict=True)
        if not project.is_dir(): raise ValueError("Project must be a directory.")
        folder = project / ".orchestra"
        (folder / "runs").mkdir(parents=True, exist_ok=True)
        if not (folder / ".gitignore").exists(): (folder / ".gitignore").write_bytes(b"*\n")
        base = str(folder / "runs" / run_id)
        prompt = (Path(args.prompt_file).read_bytes().decode("utf-8-sig") if args.prompt_file else
                  args.prompt if args.prompt is not None else sys.stdin.buffer.read().decode("utf-8"))
        shell = ("Shell is Windows PowerShell: no `&&` or `||`; `rg`/`findstr` exit 1 means no match."
                 if WINDOWS else "Shell is bash/zsh: use POSIX shell syntax; `rg` exit 1 means no match.")
        prompt += "\n\n" + GUIDANCE.format(project=project, shell=shell)
        api = hub()
        if args.resume:
            baseline = len(steps_of(api, args.resume))
            api(LS + "SendAgentMessage", {"recipient": args.resume, "content": prompt})
            conversation = args.resume
        else:
            model, quota, reset = pick_model(api, args.model, args.effort)
            record.update(model=model, quota_remaining=quota)
            if quota is not None and quota <= 0: raise RuntimeError("BLOCKED: %s quota exhausted until %s." % (model, reset or "unknown"))
            record["project_id"] = project_id(api, project)
            created = api(CS + "CreateConversation", {"projectId": record["project_id"], "title": "orchestra " + run_id,
                          "model": model, "tags": ["orchestra"], "prompt": [{"text": prompt}]})
            conversation = created["conversation"]["id"]
        record["conversation_id"] = conversation
        asking = idle = 0
        while True:
            time.sleep(poll)
            steps = steps_of(api, conversation)[baseline:]
            state = (api(CS + "GetConversation", {"conversationId": conversation}).get("state") or {}).get("runState", "")
            asks = [s for s in steps if s.get("status") == "CORTEX_STEP_STATUS_WAITING" and s.get("requestedInteraction")]
            asking = asking + 1 if asks else 0
            if asking >= BLOCK_POLLS:
                ask = asks[-1]["requestedInteraction"]
                resource = (ask.get("permission") or {}).get("resource") or {}
                record["status"] = "blocked"
                failure = "BLOCKED: approval prompt " + ("%s %s" % (resource.get("action"), resource.get("target"))
                                                         if resource else json.dumps(ask)[:200])
                break
            idle = idle + 1 if state == "RUN_STATE_IDLE" else 0
            planner = [s for s in steps if s.get("type") == "CORTEX_STEP_TYPE_PLANNER_RESPONSE"]
            if idle >= 2 and planner and reply_text(planner[-1]):
                final = reply_text(planner[-1]); record["status"] = "done"
                break
            if idle >= IDLE_POLLS:
                errors = [s for s in steps if "ERROR" in s.get("status", "")]
                failure = "Idle without a final reply." + (" " + json.dumps(errors[-1])[:300] if errors else "")
                break
            if timeout is not None and time.monotonic() - started >= timeout:
                record["status"] = "timeout"; failure = "Timed out after %g min." % args.timeout_min
                break
    except (Exception, KeyboardInterrupt) as error:
        failure = str(error) or "Interrupted."
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        record["seconds"] = round(time.monotonic() - started, 1)
    conversation = record["conversation_id"]
    if api and conversation and record["status"] != "done":
        try: api(LS + "CancelCascadeInvocation", {"cascadeId": conversation}, timeout=10)
        except Exception: pass
    if api and conversation:
        try:
            for step in steps_of(api, conversation)[baseline:]:
                usage = (step.get("metadata") or {}).get("modelUsage") or {}
                record["input_tokens"] += int(usage.get("inputTokens", 0)) + int(usage.get("cacheReadTokens", 0))
                record["cached_input_tokens"] += int(usage.get("cacheReadTokens", 0))
                record["output_tokens"] += int(usage.get("outputTokens", 0))
            if base:
                markdown = api(LS + "ConvertTrajectoryToMarkdown", {"conversationId": conversation}).get("markdown", "")
                Path(base + ".md").write_text(markdown, encoding="utf-8")
        except Exception as error:
            failure = failure or "Readback failed: %s" % error
    record["exit_code"] = 0 if record["status"] == "done" else 124 if record["status"] == "timeout" else 1
    if base:
        Path(base + ".last.md").write_text(final, encoding="utf-8")
        if failure: Path(base + ".err.log").write_text(failure + "\n", encoding="utf-8")
        record["finished"] = now(); Path(base + ".json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    cached = round(100 * record["cached_input_tokens"] / record["input_tokens"]) if record["input_tokens"] else 0
    quota = "" if record["quota_remaining"] is None else " quota=%d%%" % round(100 * record["quota_remaining"])
    print("[neon-run] %s %s conv=%s %s %.1fs in=%.1fk cached=%d%% out=%.1fk%s" % (
        run_id, record["status"], conversation, record["model"], record["seconds"],
        record["input_tokens"] / 1000, cached, record["output_tokens"] / 1000, quota))
    if record["status"] == "done":
        lines = final.splitlines()
        for line in lines[:13]: print(line[:200])
        if len(lines) > 13 or any(len(line) > 200 for line in lines[:13]): print("... (full: %s.last.md)" % base)
        return 0
    print(" ".join(failure.splitlines())[:300])
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
