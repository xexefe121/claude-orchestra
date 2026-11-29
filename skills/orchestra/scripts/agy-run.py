#!/usr/bin/env python3
"""Run one task on Gemini 4 Neon through the official Antigravity CLI (agy); Python 3.9+, standard library only.

The model is always gemini-4-neon-<effort>. There is no option or environment variable that selects another model.
The model agy reports in its init event is checked too: a mismatch stops the whole process tree and fails the run.
"""
import argparse, ctypes
import datetime as dt
import json, math, os, re
from pathlib import Path
import signal, struct, subprocess, sys, threading, time, uuid

WINDOWS = os.name == "nt"
EFFORTS = ("low", "medium", "high", "xhigh")
MODEL_PREFIX = "gemini-4-neon-"
NEON_ONLY = re.compile(r"gemini-4-neon-(?:low|medium|high|xhigh)")
# Conversation ids are UUIDs; refusing a leading "-" keeps the id from being read as another agy flag.
CONVERSATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
BACKSTOP_GRACE = 60  # Seconds past --timeout-min before the runner kills the whole process tree itself.
DRAIN_GRACE = 5  # Seconds to wait for output pipes after agy exits; leftover descendants are then killed.
INIT_WATCH_LIMIT = 1 << 20  # Bytes of stdout to scan for the first init event before giving up the live check.
MAX_PRINT_TIMEOUT = 9_000_000_000  # Seconds; Go durations overflow just above 9.2e9 s.
COMMAND_LINE_LIMIT = 32000  # Windows command lines are limited to 32767 characters.
WINDOWS_SHELL = "Shell commands run in Windows PowerShell 5.1: no `&&` or `||`; chain commands with `;`."
GUIDANCE = """Keep tool and command output small: read line ranges or filter; never print whole large files or logs.
Touch only what the task needs. Never run git commands that change history (commit, push, reset, rebase, checkout of other branches, stash) unless the task above says so.
Never add AI attribution anywhere: no Co-Authored-By trailers and no "Generated with" lines in commits, pull requests, code, or docs.
Use browser tools only when the task is about a web page.
If blocked, stop and say exactly what is missing.
Final message under 300 words: files changed, commands run with results, open risks."""


def full_prompt(prompt):
    """The user's prompt, a blank line, then the fixed worker rules."""
    return prompt + "\n\n" + (WINDOWS_SHELL + "\n" if WINDOWS else "") + GUIDANCE


def neon_model(effort):
    """Return the only model this runner may launch, or refuse."""
    model = MODEL_PREFIX + str(effort)
    if not NEON_ONLY.fullmatch(model):
        raise RuntimeError(f"Refusing to run: agy-run only runs Gemini 4 Neon (gemini-4-neon-low|medium|high|xhigh), not {model!r}.")
    return model


def assert_neon(command):
    """Refuse any command line that does not select exactly one Gemini 4 Neon model."""
    flags = command[1:-1]  # The last token is the single --print=<prompt> token.
    models = [flags[i + 1] for i, arg in enumerate(flags[:-1]) if arg == "--model"]
    stray = [arg for arg in flags if arg.startswith(("--model=", "-m", "-p", "--print="))]
    if len(models) != 1 or stray or not NEON_ONLY.fullmatch(models[0]) or not command[-1].startswith("--print="):
        raise RuntimeError("Refusing to run: the agy command line does not select exactly one Gemini 4 Neon model.")


def build_command(exe, model, prompt, resume="", print_timeout=None):
    command = [exe, "--model", model, "--output-format", "stream-json", "--dangerously-skip-permissions", "--disable-slash-commands"]
    if resume: command += ["--conversation", resume]
    if print_timeout: command += ["--print-timeout", f"{print_timeout}s"]
    # One token, so a prompt that starts with "-" is never read as a flag or as -p's missing value.
    command.append("--print=" + prompt)
    assert_neon(command)
    return command


def search_path(name):
    """PATH lookup that never falls back to the current directory (shutil.which does on Windows)."""
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if folder and os.path.isabs(folder):
            candidate = os.path.join(folder, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK): return candidate
    return None


def find_agy():
    override = os.environ.get("ORCHESTRA_AGY")
    if override:
        found = override if os.path.isfile(override) else search_path(override)
    else:
        found = search_path("agy.exe" if WINDOWS else "agy")
        if not found and WINDOWS and os.environ.get("LOCALAPPDATA"):
            links = Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links" / "agy.exe"
            found = str(links) if links.is_file() else None
    if not found:
        # The hint goes before the path: output lines are cut at 200 characters, and a long path would hide it.
        where = f" Current ORCHESTRA_AGY: {override}" if override else ""
        hint = "winget install Google.AntigravityCLI" if WINDOWS else "winget install Google.AntigravityCLI on Windows, Google's official installer on macOS/Linux"
        raise RuntimeError(f"Antigravity CLI 'agy' not found; install it with: {hint}, or set ORCHESTRA_AGY to its full path.{where}")
    exe = str(Path(found).resolve())
    if WINDOWS and Path(exe).suffix.lower() != ".exe":
        # cmd.exe would re-parse a batch shim's arguments, so the prompt could run as shell commands.
        raise RuntimeError(f"ORCHESTRA_AGY must point to agy.exe on Windows, not {Path(exe).name}; script shims cannot carry the prompt safely.")
    return exe


class Worker:
    """The agy process tree: a kill-on-close Job Object on Windows, its own session (process group) elsewhere."""

    def __init__(self, command, project):
        self.job = None
        if WINDOWS:
            self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            self.kernel.CreateJobObjectW.restype = ctypes.c_void_p
            # Wrap pointer-sized handles explicitly; ctypes' default return type is a 32-bit int.
            self.job = ctypes.c_void_p(self.kernel.CreateJobObjectW(None, None))
            # JOBOBJECT_EXTENDED_LIMIT_INFORMATION, flags at byte 16 on both architectures.
            limits = ctypes.create_string_buffer(144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 112)
            struct.pack_into("I", limits, 16, 0x2000)  # KILL_ON_JOB_CLOSE
            if not self.job or not self.kernel.SetInformationJobObject(self.job, 9, limits, len(limits)):
                self.close(); raise ctypes.WinError(ctypes.get_last_error())
        try:
            # stdin is redirected to the null device: agy gets no data and an immediate end of input.
            self.process = subprocess.Popen(command, cwd=project, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, start_new_session=not WINDOWS,
                                            creationflags=(subprocess.CREATE_NEW_PROCESS_GROUP | 4) if WINDOWS else 0)
            if WINDOWS:
                # Start suspended: descendants cannot escape assignment by racing the runner.
                if not self.kernel.AssignProcessToJobObject(self.job, ctypes.c_void_p(int(self.process._handle))): raise ctypes.WinError(ctypes.get_last_error())
                if ctypes.WinDLL("ntdll").NtResumeProcess(ctypes.c_void_p(int(self.process._handle))) != 0:
                    raise RuntimeError("Cannot resume worker process.")
        except BaseException:
            if hasattr(self, "process"): self.process.kill(); self.process.wait()
            self.close()
            raise

    def kill(self):
        if WINDOWS:
            try:
                subprocess.run(["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            finally:
                # Parent may already have exited; its lingering descendants remain in the job.
                if not self.kernel.TerminateJobObject(self.job, 124):
                    raise ctypes.WinError(ctypes.get_last_error())
        else:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.process.pid, sig)
                except (ProcessLookupError, PermissionError):
                    # Nothing left alive: Linux reports ESRCH, while macOS reports EPERM
                    # when the group holds only unreaped zombies.
                    pass
                if sig == signal.SIGTERM:
                    time.sleep(0.2)

    def close(self):
        if self.job:
            self.kernel.CloseHandle(self.job); self.job = None
        elif not WINDOWS and hasattr(self, "process"):
            self.kill()  # Clean up even descendants that closed all inherited pipes.


class StopSignals:
    """On POSIX, SIGTERM and SIGHUP stop a run the way Ctrl+C does.

    agy runs in its own session, so if the runner simply died it would leave agy running on its own with no
    timeout. While armed, a signal raises KeyboardInterrupt, so the run's cleanup kills the agy process group and
    the run record is still written. Outside the run (startup, cleanup, reporting) the signal is only remembered.
    """

    def __init__(self):
        self.armed, self.received = False, None

    def install(self):
        for sig in (signal.SIGTERM, signal.SIGHUP): signal.signal(sig, self.handle)

    def handle(self, signum, frame):
        self.received = signal.Signals(signum).name
        if self.armed:
            self.armed = False
            raise KeyboardInterrupt(f"Stopped by {self.received}.")

    def arm(self):
        if self.received: raise KeyboardInterrupt(f"Stopped by {self.received}.")
        self.armed = True


STOP = StopSignals()


def event_parts(event):
    """Return (kind, body) for one agy NDJSON event, or (None, None) when it is not an event object."""
    if not isinstance(event, dict) or not isinstance(event.get("event"), str): return None, None
    kind = event["event"]
    return kind, (event.get(kind) if isinstance(event.get(kind), dict) else {})


def reported_model(body):
    """The model an init event names, or None when it names none."""
    model = body.get("model")
    return None if model is None or model == "" else model


def wrong_model(reported, model):
    return f"Neon-only guard: agy reported model '{reported}' instead of {model}"


class InitWatch:
    """Checks the first init event on agy's stdout while it streams; a non-Neon model sets `wrong`."""

    def __init__(self, model):
        self.model, self.pending, self.checked, self.wrong = model, b"", False, None

    def feed(self, chunk):
        if self.checked: return
        self.pending += chunk
        while not self.checked and b"\n" in self.pending:
            line, self.pending = self.pending.split(b"\n", 1)
            try:
                kind, body = event_parts(json.loads(line.decode("utf-8", errors="replace").lstrip("\ufeff")))
            except (ValueError, RecursionError):
                continue  # agy may print plain text lines between events.
            if kind == "result":
                self.checked = True
            elif kind == "init":
                self.checked = True; reported = reported_model(body)
                if reported is not None and reported != self.model:
                    self.wrong = wrong_model(reported, self.model) + "; killed the agy process tree."
        if len(self.pending) > INIT_WATCH_LIMIT: self.checked = True


def transfer(source, target, errors, watch=None):
    try:
        with source, target:
            for chunk in iter(lambda: source.read1(65536), b""):
                target.write(chunk)
                if watch: watch.feed(chunk)
    except Exception as error:
        errors.append(error)


def count(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def read_events(path):
    """Return (conversation id, result object or None, concatenated agent_response text, models named by init events)."""
    conversation, result, deltas, models = None, None, [], []
    with open(path, encoding="utf-8-sig", errors="replace") as log:
        for line in log:
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue  # agy may print plain text lines between events.
            kind, body = event_parts(event); found = None
            if kind == "init":
                found = event.get("conversation_id") or body.get("conversation_id")
                if reported_model(body) is not None: models.append(reported_model(body))
            elif kind == "step_update" and body.get("step_type") == "agent_response" and isinstance(body.get("text_delta"), str):
                deltas.append(body["text_delta"])
            elif kind == "result":
                result = body; found = body.get("conversation_id")
            if found and isinstance(found, str): conversation = found
    return conversation, result, "".join(deltas), models


def last_line(path):
    with open(path, encoding="utf-8", errors="replace") as log:
        lines = [line.strip() for line in log if line.strip()]
    return lines[-1] if lines else ""


def clip(text):
    """One output line: whitespace runs collapsed to single spaces, at most 200 characters (as in agy-run.ps1)."""
    return " ".join(str(text).split())[:200]


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", default=os.getcwd()); prompts = parser.add_mutually_exclusive_group()
    prompts.add_argument("--prompt"); prompts.add_argument("--prompt-file")
    parser.add_argument("--effort", choices=EFFORTS, default="medium")
    parser.add_argument("--timeout-min", type=float, default=0); parser.add_argument("--resume", default="")
    args = parser.parse_args()
    if not math.isfinite(args.timeout_min) or args.timeout_min < 0:
        parser.error("--timeout-min must be 0 (no timeout) or a positive number of minutes")
    if args.resume and not CONVERSATION_ID.fullmatch(args.resume):
        parser.error("--resume must be an agy conversation id (letters, digits, '.', '_', ':' or '-', not starting with '-')")
    # TimeoutMin 0 (the default) means no timeout; a positive value is an opt-in deadline with no upper cap.
    # A huge value can overflow to infinity here; the backstop then never fires and agy gets the largest duration.
    timeout = args.timeout_min * 60 if args.timeout_min > 0 else None
    print_timeout = None
    if timeout:
        print_timeout = MAX_PRINT_TIMEOUT if timeout >= MAX_PRINT_TIMEOUT else max(1, math.ceil(round(timeout, 3)))
    now = lambda: dt.datetime.now(dt.timezone.utc).isoformat()
    run_id = "agy-" + dt.datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
    # input_tokens includes cached reads, as in codex-run; agy reports cache_read_tokens apart from input_tokens.
    record = dict(id=run_id, worker="agy", status="failed", conversation_id=args.resume or None, resume=args.resume or None,
                  model=None, effort=args.effort, project=None, seconds=0, input_tokens=0, cached_input_tokens=0,
                  output_tokens=0, thinking_tokens=0, prompt_chars=0, exit_code=1, finished_reason=None, error=None,
                  started=now(), finished=None)
    base = worker = started = watch = guard = None; killed = False; failure, threads, errors, cleanup, text = "", [], [], [], ""
    try:
        STOP.arm()
        project = Path(args.project).resolve(strict=True)
        if not project.is_dir(): raise ValueError("Project must be a directory.")
        record["project"] = str(project)
        folder = project / ".orchestra"
        (folder / "runs").mkdir(parents=True, exist_ok=True)
        if not (folder / ".gitignore").exists(): (folder / ".gitignore").write_bytes(b"*\n")
        base = str(folder / "runs" / run_id)
        for suffix in (".last.md", ".jsonl", ".err.log"): Path(base + suffix).write_bytes(b"")
        # Neon only: checked before anything else is read, so a refused model is never recorded or launched.
        model = neon_model(args.effort); record["model"] = model
        prompt = (Path(args.prompt_file).read_bytes().decode("utf-8-sig") if args.prompt_file is not None else
                  args.prompt if args.prompt is not None else sys.stdin.buffer.read().decode("utf-8-sig"))
        if not prompt.strip(): raise ValueError("Prompt is empty.")
        if "\0" in prompt: raise ValueError("Prompt contains a NUL character, which cannot be passed on a command line.")
        record["prompt_chars"] = len(prompt)
        command = build_command(find_agy(), model, full_prompt(prompt), args.resume, print_timeout)
        if WINDOWS:
            length = len(subprocess.list2cmdline(command))
            if length > COMMAND_LINE_LIMIT:
                raise RuntimeError(f"Prompt too long for the Windows command line ({length} characters, limit {COMMAND_LINE_LIMIT}); "
                                   "shorten the prompt or move details into a file the worker reads.")
        watch = InitWatch(model)
        started = time.monotonic(); worker = Worker(command, project); proc = worker.process
        for source, suffix, watcher in ((proc.stdout, ".jsonl", watch), (proc.stderr, ".err.log", None)):
            threads.append(threading.Thread(target=transfer, args=(source, open(base + suffix, "wb"), errors, watcher), daemon=True))
        for thread in threads: thread.start()
        exited = None
        while proc.poll() is None or any(t.is_alive() for t in threads):
            if watch.wrong:
                guard = watch.wrong; worker.kill()  # Neon only: agy said it is running another model.
                break
            if timeout is not None and time.monotonic() - started >= timeout + BACKSTOP_GRACE:
                killed = True; worker.kill()
                break
            if proc.poll() is not None:
                exited = exited or time.monotonic()
                if time.monotonic() - exited >= DRAIN_GRACE:
                    worker.kill()  # agy is done; a descendant still holds its output pipes.
                    break
            time.sleep(0.05)
        proc.wait(timeout=5)
        record["exit_code"] = 124 if killed else proc.returncode
    except (Exception, KeyboardInterrupt) as error:
        STOP.armed = False
        failure = str(error) or "Interrupted."
    finally:
        STOP.armed = False
        if worker:
            # A cleanup error must not skip the run record.
            for step in (worker.close, lambda: worker.process.wait(timeout=5)):
                try:
                    step()
                except Exception as error:
                    cleanup.append(error)
            for thread in threads: thread.join(timeout=5)
        if started is not None: record["seconds"] = round(time.monotonic() - started, 1)
    if guard: failure = guard
    if errors and not failure: failure = str(errors[0])
    if cleanup and not failure: failure = f"Cleanup of the agy process tree failed: {cleanup[0]}"
    status, reason = "failed", failure
    if base:
        conversation, result, deltas, models = read_events(base + ".jsonl")
        result = result if result is not None else {}
        if conversation: record["conversation_id"] = conversation
        wrong = next((reported for reported in models if reported != record["model"]), None)
        if wrong is not None and not failure: failure = wrong_model(wrong, record["model"]) + "."
        usage = result.get("usage") if isinstance(result.get("usage"), dict) else {}
        cached = count(usage.get("cache_read_tokens"))
        record.update(input_tokens=count(usage.get("input_tokens")) + cached, cached_input_tokens=cached,
                      output_tokens=count(usage.get("output_tokens")), thinking_tokens=count(usage.get("thinking_tokens")))
        if isinstance(result.get("finished_reason"), str): record["finished_reason"] = result["finished_reason"]
        response = result.get("response")
        text = response if isinstance(response, str) and response else deltas
        Path(base + ".last.md").write_bytes(text.encode("utf-8", errors="replace"))
        if killed:
            failure = failure or f"Backstop: killed the agy process tree after {record['seconds']:.1f}s (--timeout-min plus {BACKSTOP_GRACE}s)."
        if killed or record["finished_reason"] == "print_timeout":
            status = "timeout"
        elif not failure and record["exit_code"] == 0 and result.get("status") == "SUCCESS":
            status = "done"
        if status != "done":
            error = result.get("error") if isinstance(result.get("error"), str) else ""
            reason = (failure or error.strip() or last_line(base + ".err.log")
                      or f"agy exited with code {record['exit_code']} without a SUCCESS result.")
        if failure:
            with open(base + ".err.log", "a", encoding="utf-8") as log: log.write(failure + "\n")
    record["status"] = status; record["error"] = None if status == "done" or not reason else (reason.strip() or None)
    if base:
        record["finished"] = now(); Path(base + ".json").write_text(json.dumps(record, indent=2), encoding="utf-8")
    cached_pct = round(100 * record["cached_input_tokens"] / record["input_tokens"]) if record["input_tokens"] else 0
    conversation = "".join(str(record["conversation_id"] or "").split()) or "-"
    print(f'[agy-run] {run_id} {status} conv={conversation} {record["seconds"]:.1f}s in={record["input_tokens"] / 1000:.1f}k cached={cached_pct}% out={record["output_tokens"] / 1000:.1f}k')
    if status == "done":
        lines = text.splitlines()
        for line in lines[:13]: print(line[:200])
        if len(lines) > 13 or any(len(line) > 200 for line in lines[:13]):
            print(f"... (full: {base}.last.md)")
        return 0
    if reason: print(clip(reason))
    if base and status == "timeout" and text.strip(): print(f"... (partial: {base}.last.md)")
    return 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not WINDOWS: STOP.install()  # On Windows the kill-on-close Job Object stops agy when the runner dies.
    sys.exit(main())
