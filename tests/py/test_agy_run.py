"""Offline contract checks for agy-run.py with a fake agy confined to temp directories. The real agy is never run."""
import base64
import contextlib
import datetime
import io
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

RUNNER = Path(__file__).resolve().parents[2] / "skills/orchestra/scripts/agy-run.py"
spec = importlib.util.spec_from_file_location("agy_run", RUNNER)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

# The fake agy. On POSIX it runs directly; on Windows a small native shim records argv and then runs it.
# argv is stored one argument per line as "@" + base64(UTF-8), so newlines and empty arguments survive.
FAKE = r'''import base64, json, os, subprocess, sys, time
from pathlib import Path
if len(sys.argv) > 1 and sys.argv[1] == 'child':
    if os.name != 'nt':
        import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path('child.pid').write_text(str(os.getpid()))
    time.sleep(60)
    sys.exit()
if os.name == 'nt':
    args = [base64.b64decode(line[1:]).decode('utf-8') for line in Path('argv.b64').read_text().split('\n') if line.startswith('@')]
else:
    args = sys.argv[1:]
    Path('argv.b64').write_text(''.join('@' + base64.b64encode(a.encode('utf-8', 'surrogateescape')).decode() + '\n' for a in args))
Path('stdin.bin').write_bytes(sys.stdin.buffer.read() if sys.stdin else b'')
mode = os.environ.get('FAKE_MODE', 'done')
model = args[args.index('--model') + 1]
conv = args[args.index('--conversation') + 1] if '--conversation' in args else 'fake-conv-1'

def emit(kind, body, **extra):
    print(json.dumps(dict({'event': kind, kind: body}, **extra)), flush=True)

def usage(fresh, cached, out):
    return {'input_tokens': fresh, 'output_tokens': out, 'thinking_tokens': 19 if out else 0,
            'cache_read_tokens': cached, 'total_tokens': fresh + out}

def step(text, state='ACTIVE', kind='agent_response'):
    emit('step_update', {'conversation_id': conv, 'step_index': 1, 'state': state, 'step_type': kind, 'text_delta': text})

if mode == 'fail':
    print('error: first problem', file=sys.stderr)
    print('error: invalid model selection', file=sys.stderr)
    emit('result', {'conversation_id': '', 'status': 'ERROR', 'response': '', 'error': 'invalid model selection for fake',
                    'duration_seconds': 0, 'num_turns': 0, 'usage': usage(0, 0, 0), 'finished_reason': 'error'})
    sys.exit(1)
if mode == 'stderr-only':
    sys.stderr.write('warming up\nerror: agy lost its session\n\n')
    sys.exit(1)
if mode.startswith('wrong-model'):
    model = 'gemini-2.5-pro'  # Simulates agy running another model despite --model.
if mode in ('hang', 'wrong-model'):
    Path('agy.pid').write_text(str(os.getpid()))
emit('init', {'model': model, 'cwd': os.getcwd(), 'tools': ['read_file']}, conversation_id=conv)
if mode in ('hang', 'wrong-model'):
    subprocess.Popen([sys.executable, os.path.abspath(__file__), 'child'])
    for _ in range(500):
        if Path('child.pid').exists(): break
        time.sleep(0.01)
    step('working')
    time.sleep(60)
    sys.exit()
if mode == 'timeout':
    step('partial answer')
    print('AGY_ERROR: {"status":"DEADLINE_EXCEEDED"}', file=sys.stderr)
    emit('result', {'conversation_id': conv, 'status': 'ERROR', 'response': 'partial answer',
                    'error': 'print timeout after 2s with the turn still in progress; the response is partial',
                    'duration_seconds': 2, 'num_turns': 1, 'usage': usage(1000, 0, 10), 'finished_reason': 'print_timeout'})
    sys.exit(3)
if mode == 'no-result':
    step('Fallback'); step('IGNORED', kind='tool_call'); step(' text'); step('\n', state='DONE')
    sys.exit(0)
response = 'Files changed: none\nChecks: fake agy passed.\n'
if mode == 'long':
    response = 'x' * 250 + '\n' + ''.join('line %d\n' % i for i in range(20))
step('Files changed')
print('not json at all', flush=True)
step('\n', state='DONE')
emit('result', {'conversation_id': conv, 'status': 'SUCCESS', 'response': response, 'duration_seconds': 1.5,
                'num_turns': 1, 'usage': usage(14000, 6000, 2000)})
'''

SHIM = r'''
using System;
using System.Diagnostics;
using System.IO;
using System.Text;
public static class FakeAgy {
    public static int Main(string[] args) {
        var utf8 = new UTF8Encoding(false); var lines = new StringBuilder();
        foreach (var arg in args) lines.Append('@').Append(Convert.ToBase64String(utf8.GetBytes(arg))).Append('\n');
        File.WriteAllText("argv.b64", lines.ToString(), utf8);
        var info = new ProcessStartInfo(Environment.GetEnvironmentVariable("FAKE_PYTHON"), "\"" + Environment.GetEnvironmentVariable("FAKE_SCRIPT") + "\"");
        info.UseShellExecute = false;
        using (var child = Process.Start(info)) { child.WaitForExit(); return child.ExitCode; }
    }
}
'''

NEON = {effort: "gemini-4-neon-" + effort for effort in ("low", "medium", "high", "xhigh")}
QUOTING = ('-p --model gemini-2.5-pro "double" \'single\' C:\\dir with space\\ back\\\\slash \\"escaped\\" '
           'tab\there\nnew line\r\ncafé 中文 🐍 & | < > ^ %PATH% !x! $HOME `tick` trailing\\')


class AgyRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture = tempfile.TemporaryDirectory(prefix="agy-run-tests-")
        root = Path(cls.fixture.name)
        cls.script = root / "fake agy.py"
        cls.script.write_text("#!/usr/bin/env python3\n" + FAKE, encoding="utf-8")
        cls.exe = cls.script
        if os.name == "nt":
            cls.exe = root / "fake agy.exe"
            cs = root / "shim.cs"
            cs.write_text(SHIM, encoding="utf-8")
            build = root / "build.ps1"
            build.write_text("$ErrorActionPreference = 'Stop'\nAdd-Type -TypeDefinition ([IO.File]::ReadAllText($env:FAKE_CS)) -OutputAssembly $env:FAKE_EXE -OutputType ConsoleApplication\n", encoding="utf-8")
            env = dict(os.environ, FAKE_CS=str(cs), FAKE_EXE=str(cls.exe))
            subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(build)],
                           env=env, check=True, capture_output=True, timeout=60)
        else:
            cls.script.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls.fixture.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="agy project ")
        self.addCleanup(self.temp.cleanup)
        self.project = Path(self.temp.name).resolve()

    def fake_env(self, mode="done", **extra):
        env = dict(os.environ, ORCHESTRA_AGY=str(self.exe), FAKE_MODE=mode, FAKE_PYTHON=sys.executable, FAKE_SCRIPT=str(self.script))
        env.update(extra)
        return env

    def run_case(self, mode="done", extra=(), stdin=None, env=None, prompt="two words"):
        command = [sys.executable, str(RUNNER), "--project", str(self.project)]
        if stdin is None and "--prompt-file" not in extra and "--prompt" not in extra:
            command += ["--prompt", prompt]
        result = subprocess.run(command + list(extra), input=b"" if stdin is None else stdin, env=env or self.fake_env(mode),
                                cwd=str(self.project), capture_output=True, timeout=30)
        self.assertEqual(result.stderr, b"")
        lines = result.stdout.decode("utf-8").splitlines()
        self.assertLessEqual(len(lines), 15)
        records = list((self.project / ".orchestra/runs").glob("*.json"))
        self.assertEqual(len(records), 1)
        return result, lines, json.loads(records[0].read_text(encoding="utf-8"))

    def usage_error(self, *extra):
        # In process: argparse exits with code 2 before anything is created or launched.
        argv = [str(RUNNER), "--project", str(self.project)] + list(extra)
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, self.fake_env()), \
                contextlib.redirect_stderr(stderr), mock.patch("builtins.print") as output, self.assertRaises(SystemExit) as caught:
            runner.main()
        self.assertEqual(caught.exception.code, 2)
        output.assert_not_called()
        self.assertFalse((self.project / ".orchestra").exists())
        self.assertFalse((self.project / "argv.b64").exists())
        return stderr.getvalue()

    def arguments(self):
        text = (self.project / "argv.b64").read_text(encoding="utf-8")
        return [base64.b64decode(line[1:]).decode("utf-8") for line in text.split("\n") if line.startswith("@")]

    def head(self, effort="medium"):
        return ["--model", NEON[effort], "--output-format", "stream-json", "--dangerously-skip-permissions", "--disable-slash-commands"]

    def test_done_run_files_and_first_line(self):
        result, lines, record = self.run_case()
        self.assertEqual(result.returncode, 0)
        self.assertEqual(set(record), {"id", "worker", "status", "conversation_id", "resume", "model", "effort", "project", "seconds",
                                       "input_tokens", "cached_input_tokens", "output_tokens", "thinking_tokens", "prompt_chars",
                                       "exit_code", "finished_reason", "error", "started", "finished"})
        self.assertEqual({k: record[k] for k in ("worker", "status", "conversation_id", "resume", "model", "effort", "project",
                                                 "input_tokens", "cached_input_tokens", "output_tokens", "thinking_tokens",
                                                 "prompt_chars", "exit_code", "finished_reason", "error")},
                         dict(worker="agy", status="done", conversation_id="fake-conv-1", resume=None, model="gemini-4-neon-medium",
                              effort="medium", project=str(self.project), input_tokens=20000, cached_input_tokens=6000,
                              output_tokens=2000, thinking_tokens=19, prompt_chars=9, exit_code=0, finished_reason=None, error=None))
        self.assertGreaterEqual(datetime.datetime.fromisoformat(record["finished"]), datetime.datetime.fromisoformat(record["started"]))
        self.assertRegex(lines[0], r"^\[agy-run\] agy-\d{8}-\d{6}-[a-f0-9]{4} done conv=fake-conv-1 \d+\.\d+s in=20\.0k cached=30% out=2\.0k$")
        self.assertEqual(lines[0].split()[1], record["id"])
        self.assertEqual(lines[1:], ["Files changed: none", "Checks: fake agy passed."])
        self.assertEqual(self.arguments(), self.head() + ["--print=" + runner.full_prompt("two words")])
        self.assertEqual((self.project / "stdin.bin").read_bytes(), b"")
        base = self.project / ".orchestra/runs" / record["id"]
        self.assertEqual({p.name for p in base.parent.iterdir()}, {record["id"] + s for s in (".json", ".jsonl", ".err.log", ".last.md")})
        self.assertEqual((self.project / ".orchestra/.gitignore").read_bytes(), b"*\n")
        self.assertEqual(Path(str(base) + ".last.md").read_bytes(), b"Files changed: none\nChecks: fake agy passed.\n")
        raw = Path(str(base) + ".jsonl").read_text(encoding="utf-8")
        self.assertIn("not json at all", raw)
        self.assertEqual(json.loads(raw.splitlines()[0])["init"]["model"], "gemini-4-neon-medium")

    def test_guidance_rules(self):
        full = runner.full_prompt("Task.")
        self.assertTrue(full.startswith("Task.\n\n"))
        for rule in ("output small", "commit, push, reset, rebase", "stash", "Co-Authored-By", '"Generated with"',
                     "browser tools only when", "If blocked", "under 300 words"):
            self.assertIn(rule, full)
        self.assertEqual("Windows PowerShell 5.1: no `&&` or `||`" in full, os.name == "nt")
        for word in ("service tier", "service_tier", "codex", "Codex"):
            self.assertNotIn(word, full)

    def test_every_effort_maps_to_neon_slug(self):
        for effort, slug in NEON.items():
            with self.subTest(effort=effort):
                self.project = Path(tempfile.mkdtemp(dir=self.temp.name))
                result, lines, record = self.run_case(extra=("--effort", effort))
                self.assertEqual((result.returncode, record["model"], record["effort"]), (0, slug, effort))
                self.assertEqual(self.arguments()[:2], ["--model", slug])
                self.assertEqual(runner.neon_model(effort), slug)

    def test_invalid_effort_rejected(self):
        for effort in ("ultra", "HIGH", "pro", ""):
            with self.subTest(effort=effort):
                self.assertIn("invalid choice", self.usage_error("--prompt", "x", "--effort", effort))

    def test_no_model_option_or_environment_override(self):
        for extra in (("--model", "gemini-2.5-pro"), ("--model=gemini-4-neon-high",), ("--mod", "gemini-2.5-pro"), ("-m", "x")):
            with self.subTest(extra=extra):
                self.assertIn("unrecognized arguments", self.usage_error("--prompt", "x", *extra))
        env = self.fake_env(ORCHESTRA_MODEL="gemini-2.5-pro", ORCHESTRA_AGY_MODEL="gemini-2.5-pro", AGY_MODEL="gemini-2.5-pro",
                            GEMINI_MODEL="gemini-2.5-pro", MODEL="gemini-2.5-pro")
        result, _, record = self.run_case(env=env)
        self.assertEqual((result.returncode, record["model"]), (0, "gemini-4-neon-medium"))
        self.assertEqual(self.arguments()[:2], ["--model", "gemini-4-neon-medium"])

    def test_neon_only_assertion(self):
        for bad in ("ultra", "", "high\n", "pro", "low --model gemini-2.5-pro", "medium "):
            with self.subTest(effort=bad), self.assertRaisesRegex(RuntimeError, "Refusing to run"):
                runner.neon_model(bad)
        good = runner.build_command("agy", "gemini-4-neon-low", "-p hi", "abc-1", 5)
        self.assertEqual(good[-1], "--print=-p hi")
        runner.assert_neon(good)
        tampered = [good[:2] + ["gemini-2.5-pro"] + good[3:],
                    good[:-1] + ["--model", "gemini-2.5-pro", good[-1]],
                    good[:-1] + ["--model=gemini-2.5-pro", good[-1]],
                    good[:-1] + ["-m", "gemini-2.5-pro", good[-1]],
                    good[:-1] + ["-p", "x", good[-1]],
                    good[:-1] + ["--print", "x"],
                    [arg for arg in good if arg not in ("--model", "gemini-4-neon-low")]]
        for command in tampered:
            with self.subTest(command=command), self.assertRaisesRegex(RuntimeError, "Refusing to run"):
                runner.assert_neon(command)
        with self.assertRaisesRegex(RuntimeError, "Refusing to run"):
            runner.build_command("agy", "gemini-4-neon-ultra", "hi")
        # A changed prefix must stop the run before agy starts.
        argv = [str(RUNNER), "--project", str(self.project), "--prompt", "test"]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, self.fake_env()), \
                mock.patch.object(runner, "MODEL_PREFIX", "gemini-2.5-pro-"), mock.patch("builtins.print") as output:
            self.assertEqual(runner.main(), 1)
        lines = [str(call.args[0]) for call in output.call_args_list]
        self.assertIn(" failed conv=- ", lines[0])
        self.assertTrue(lines[1].startswith("Refusing to run: agy-run only runs Gemini 4 Neon"))
        self.assertFalse((self.project / "argv.b64").exists())
        record = json.loads(next((self.project / ".orchestra/runs").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual((record["status"], record["model"]), ("failed", None))

    def test_resume_passes_conversation(self):
        conversation = "11111111-2222-3333-4444-555555555555"
        result, lines, record = self.run_case(extra=("--resume", conversation, "--effort", "high"))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.arguments(), self.head("high") + ["--conversation", conversation, "--print=" + runner.full_prompt("two words")])
        self.assertEqual((record["resume"], record["conversation_id"]), (conversation, conversation))
        self.assertIn(f" done conv={conversation} ", lines[0])

    def test_resume_id_cannot_be_a_flag(self):
        for bad in ("--model=gemini-2.5-pro", "-x", "has space", "a\nb"):
            with self.subTest(resume=bad):
                self.assertIn("--resume must be an agy conversation id", self.usage_error("--prompt", "x", "--resume=" + bad))

    def test_prompt_round_trip_through_argv(self):
        result, _, record = self.run_case(extra=("--prompt", QUOTING))
        self.assertEqual((result.returncode, record["status"]), (0, "done"))
        args = self.arguments()
        self.assertEqual(args, self.head() + ["--print=" + runner.full_prompt(QUOTING)])
        self.assertEqual([arg for arg in args if arg.startswith(("--print", "-p"))], [args[-1]])
        self.assertEqual(record["prompt_chars"], len(QUOTING))

    def test_prompt_file_with_bom(self):
        path = self.project / "prompt file.txt"
        prompt = "café 中文 🐍\n\"quoted\" line\n"
        path.write_bytes(b"\xef\xbb\xbf" + prompt.encode("utf-8"))
        result, _, _ = self.run_case(extra=("--prompt-file", str(path)))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.arguments()[-1], "--print=" + runner.full_prompt(prompt))

    def test_stdin_prompt(self):
        prompt = "-from stdin café 🐍\nsecond line"
        result, _, _ = self.run_case(stdin=prompt.encode("utf-8"))
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.arguments()[-1], "--print=" + runner.full_prompt(prompt))
        self.assertEqual((self.project / "stdin.bin").read_bytes(), b"")

    def test_prompt_sources_mutually_exclusive(self):
        self.assertIn("not allowed with argument", self.usage_error("--prompt", "x", "--prompt-file", "y.txt"))

    def test_empty_prompt_fails(self):
        result, lines, record = self.run_case(stdin=b" \n")
        self.assertEqual((result.returncode, record["status"], lines[1:]), (1, "failed", ["Prompt is empty."]))
        self.assertFalse((self.project / "argv.b64").exists())

    def test_failed_result(self):
        result, lines, record = self.run_case("fail")
        self.assertEqual((result.returncode, record["status"], record["exit_code"], record["finished_reason"]), (1, "failed", 1, "error"))
        self.assertRegex(lines[0], r"^\[agy-run\] agy-\S+ failed conv=- \d+\.\d+s in=0\.0k cached=0% out=0\.0k$")
        self.assertEqual(lines[1:], ["invalid model selection for fake"])
        self.assertEqual(record["error"], "invalid model selection for fake")

    def test_failed_stderr_tail(self):
        result, lines, record = self.run_case("stderr-only")
        self.assertEqual((result.returncode, record["status"], record["exit_code"]), (1, "failed", 1))
        self.assertEqual(lines[1:], ["error: agy lost its session"])

    def test_missing_result_uses_text_fallback(self):
        result, lines, record = self.run_case("no-result")
        self.assertEqual((result.returncode, record["status"], record["exit_code"], record["conversation_id"]), (1, "failed", 0, "fake-conv-1"))
        self.assertEqual(lines[1:], ["agy exited with code 0 without a SUCCESS result."])
        self.assertEqual((self.project / ".orchestra/runs" / (record["id"] + ".last.md")).read_text(encoding="utf-8"), "Fallback text\n")

    def test_print_timeout_maps_to_timeout(self):
        result, lines, record = self.run_case("timeout", extra=("--timeout-min", "2"))
        self.assertEqual((result.returncode, record["status"], record["exit_code"], record["finished_reason"]), (1, "timeout", 3, "print_timeout"))
        self.assertEqual(self.arguments(), self.head() + ["--print-timeout", "120s", "--print=" + runner.full_prompt("two words")])
        self.assertIn(" timeout conv=fake-conv-1 ", lines[0])
        self.assertEqual(lines[1], "print timeout after 2s with the turn still in progress; the response is partial")
        self.assertTrue(lines[2].startswith("... (partial: ") and lines[2].endswith(".last.md)"))
        self.assertEqual((self.project / ".orchestra/runs" / (record["id"] + ".last.md")).read_text(encoding="utf-8"), "partial answer")

    def test_print_timeout_only_when_timeout_set(self):
        # 1e307 and 1e308 minutes overflow to infinite seconds: still no upper cap and no crash.
        for minutes, expected in (("0", None), ("0.05", "3s"), ("0.001", "1s"), ("1e12", "9000000000s"),
                                  ("1e307", "9000000000s"), ("1e308", "9000000000s")):
            with self.subTest(minutes=minutes):
                self.project = Path(tempfile.mkdtemp(dir=self.temp.name))
                result, _, _ = self.run_case(extra=("--timeout-min", minutes))
                self.assertEqual(result.returncode, 0)
                args = self.arguments()
                if expected is None:
                    self.assertFalse(any(arg.startswith("--print-timeout") for arg in args))
                else:
                    self.assertEqual(args[args.index("--print-timeout") + 1], expected)
        for bad in ("-1", "nan", "inf"):
            with self.subTest(minutes=bad):
                self.project = Path(tempfile.mkdtemp(dir=self.temp.name))
                self.assertIn("--timeout-min must be 0", self.usage_error("--prompt", "x", "--timeout-min=" + bad))

    def child_alive(self, pid):
        if os.name == "nt":
            import ctypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.restype = ctypes.c_void_p
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            code = ctypes.c_ulong()
            kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            kernel.CloseHandle(ctypes.c_void_p(handle))
            return code.value == 259
        # A terminated child may briefly remain a zombie until init reaps it.
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True).stdout.decode().strip()
        return bool(state) and not state.startswith("Z")

    def test_backstop_kills_hanging_tree(self):
        argv = [str(RUNNER), "--project", str(self.project), "--prompt", "hang", "--timeout-min", "0.05"]
        started = time.monotonic()
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, self.fake_env("hang")), \
                mock.patch.object(runner, "BACKSTOP_GRACE", 0), mock.patch("builtins.print") as output:
            code = runner.main()
        self.assertLess(time.monotonic() - started, 15)
        lines = [str(call.args[0]) for call in output.call_args_list]
        record = json.loads(next((self.project / ".orchestra/runs").glob("*.json")).read_text(encoding="utf-8"))
        self.assertEqual((code, record["status"], record["exit_code"]), (1, "timeout", 124))
        self.assertIn(" timeout conv=fake-conv-1 ", lines[0])
        self.assertTrue(lines[1].startswith("Backstop: killed the agy process tree"))
        self.assertEqual(self.arguments()[self.arguments().index("--print-timeout") + 1], "3s")
        self.assert_dead("child.pid", "Backstop left a living child")

    def assert_dead(self, pid_file, message):
        pid = int((self.project / pid_file).read_text())
        deadline = time.monotonic() + 3
        while self.child_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        alive = self.child_alive(pid)
        if alive:  # Test failure still cleans up its fixture process.
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
            else:
                os.kill(pid, 9)
        self.assertFalse(alive, message)

    def test_live_guard_kills_non_neon_model(self):
        started = time.monotonic()
        result, lines, record = self.run_case("wrong-model")
        self.assertLess(time.monotonic() - started, 15)  # The fake would otherwise run for 60 seconds.
        guard = "Neon-only guard: agy reported model 'gemini-2.5-pro' instead of gemini-4-neon-medium; killed the agy process tree."
        self.assertEqual((result.returncode, record["status"], record["model"], record["error"]), (1, "failed", "gemini-4-neon-medium", guard))
        self.assertIn(" failed conv=fake-conv-1 ", lines[0])
        self.assertEqual(lines[1:], [guard])
        self.assertIn(guard, (self.project / ".orchestra/runs" / (record["id"] + ".err.log")).read_text(encoding="utf-8"))
        self.assert_dead("agy.pid", "Neon-only guard left agy running")
        if (self.project / "child.pid").exists():
            self.assert_dead("child.pid", "Neon-only guard left a descendant running")

    def test_non_neon_model_never_ends_done(self):
        # Whether the live guard or the check after the run catches it, the run fails.
        result, lines, record = self.run_case("wrong-model-done")
        self.assertEqual((result.returncode, record["status"]), (1, "failed"))
        self.assertTrue(lines[1].startswith("Neon-only guard: agy reported model 'gemini-2.5-pro' instead of gemini-4-neon-medium"))
        # With the live guard off, the check after the run must still refuse the SUCCESS result.
        self.project = Path(tempfile.mkdtemp(dir=self.temp.name))
        argv = [str(RUNNER), "--project", str(self.project), "--prompt", "test"]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, self.fake_env("wrong-model-done")), \
                mock.patch.object(runner.InitWatch, "feed", lambda watch, chunk: None), mock.patch("builtins.print") as output:
            self.assertEqual(runner.main(), 1)
        lines = [str(call.args[0]) for call in output.call_args_list]
        record = json.loads(next((self.project / ".orchestra/runs").glob("*.json")).read_text(encoding="utf-8"))
        message = "Neon-only guard: agy reported model 'gemini-2.5-pro' instead of gemini-4-neon-medium."
        self.assertEqual((record["status"], record["exit_code"], record["model"], record["error"]), ("failed", 0, "gemini-4-neon-medium", message))
        self.assertEqual(lines[1:], [message])

    def test_init_watch_and_read_events(self):
        events = [b"plain text\n", b'{"event":"step_update","step_update":{}}\n',
                  b'{"event":"init","conversation_id":"c1","init":{"model":"gemini-2.5-pro"}}\n']
        for size in (1, 7, 4096):  # Events may arrive split across reads.
            with self.subTest(size=size):
                watch = runner.InitWatch("gemini-4-neon-low"); data = b"".join(events)
                for i in range(0, len(data), size): watch.feed(data[i:i + size])
                self.assertTrue(watch.checked)
                self.assertTrue(watch.wrong.startswith("Neon-only guard: agy reported model 'gemini-2.5-pro' instead of gemini-4-neon-low"))
        for line, wrong in ((b'{"event":"init","init":{"model":"gemini-4-neon-low"}}\n', None),
                            (b'{"event":"init","init":{}}\n', None),
                            (b'\xef\xbb\xbf{"event":"init","init":{"model":"gemini-4-neon-high"}}\n', "gemini-4-neon-high"),
                            (b'{"event":"init","init":{"model":7}}\n', "7"),
                            (b'{"event":"result","result":{}}\n{"event":"init","init":{"model":"x"}}\n', None)):
            with self.subTest(line=line):
                watch = runner.InitWatch("gemini-4-neon-low"); watch.feed(line)
                self.assertEqual(watch.wrong and watch.wrong.split("'")[1], wrong)
        path = self.project / "events.jsonl"
        path.write_bytes(b"".join(events) + b'{"event":"init","init":{"model":"gemini-4-neon-low","conversation_id":"c2"}}\n'
                         b'{"event":"result","result":{"status":"SUCCESS","conversation_id":"c3","response":"ok"}}\n')
        conversation, result, deltas, models = runner.read_events(str(path))
        self.assertEqual((conversation, result["response"], deltas, models), ("c3", "ok", "", ["gemini-2.5-pro", "gemini-4-neon-low"]))

    @unittest.skipIf(os.name == "nt", "On Windows the kill-on-close Job Object stops agy when the runner dies")
    def test_stop_signal_kills_tree_and_writes_record(self):
        import signal
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig.name):
                self.project = Path(tempfile.mkdtemp(dir=self.temp.name))
                command = [sys.executable, str(RUNNER), "--project", str(self.project), "--prompt", "hang"]
                proc = subprocess.Popen(command, env=self.fake_env("hang"), cwd=str(self.project),
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 10
                while not (self.project / "child.pid").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                proc.send_signal(sig)
                stdout, stderr = proc.communicate(timeout=15)
                self.assertEqual((proc.returncode, stderr), (1, b""))
                lines = stdout.decode("utf-8").splitlines()
                record = json.loads(next((self.project / ".orchestra/runs").glob("*.json")).read_text(encoding="utf-8"))
                self.assertEqual((record["status"], record["error"]), ("failed", f"Stopped by {sig.name}."))
                self.assertIn(" failed conv=fake-conv-1 ", lines[0])
                self.assertEqual(lines[1:], [f"Stopped by {sig.name}."])
                self.assert_dead("agy.pid", f"{sig.name} left agy running")
                self.assert_dead("child.pid", f"{sig.name} left a descendant running")

    def test_kill_tolerates_zombie_only_group(self):
        # macOS killpg returns EPERM, not ESRCH, when the group holds only unreaped zombies.
        worker = object.__new__(runner.Worker)
        worker.job, worker.process = None, mock.Mock(pid=4242)
        with mock.patch.object(runner, "WINDOWS", False), mock.patch.object(runner.time, "sleep"), \
                mock.patch.object(runner.signal, "SIGKILL", 9, create=True), \
                mock.patch.object(runner.os, "killpg", side_effect=PermissionError(1, "Operation not permitted"), create=True) as killpg:
            worker.kill()
            worker.close()
        self.assertEqual(killpg.call_count, 4)

    def test_cleanup_error_still_writes_record(self):
        original = runner.Worker.close

        def broken(worker):
            original(worker)
            raise OSError("cleanup boom")
        argv = [str(RUNNER), "--project", str(self.project), "--prompt", "test"]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, self.fake_env()), \
                mock.patch.object(runner.Worker, "close", broken), mock.patch("builtins.print") as output:
            self.assertEqual(runner.main(), 1)
        lines = [str(call.args[0]) for call in output.call_args_list]
        record = json.loads(next((self.project / ".orchestra/runs").glob("*.json")).read_text(encoding="utf-8"))
        message = "Cleanup of the agy process tree failed: cleanup boom"
        self.assertEqual((record["status"], record["exit_code"], record["error"]), ("failed", 0, message))
        self.assertIn(" failed conv=fake-conv-1 ", lines[0])
        self.assertEqual(lines[1:], [message])

    def test_output_cap(self):
        result, lines, _ = self.run_case("long")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(len(lines), 15)
        self.assertEqual(lines[1], "x" * 200)
        self.assertTrue(lines[-1].startswith("... (full: ") and lines[-1].endswith(".last.md)"))
        self.assertTrue(all(len(line) <= 200 for line in lines[1:-1]))

    def test_missing_binary_message(self):
        empty = self.project / "empty"
        empty.mkdir()
        env = {k: v for k, v in self.fake_env().items() if k != "ORCHESTRA_AGY"}
        env.update(PATH=str(empty), LOCALAPPDATA=str(empty))
        for case_env in (env, dict(env, ORCHESTRA_AGY=str(empty / "missing-agy.exe"))):
            with self.subTest(override="ORCHESTRA_AGY" in case_env):
                for old in (self.project / ".orchestra").glob("runs/*"):
                    old.unlink()
                result, lines, record = self.run_case(env=case_env)
                self.assertEqual((result.returncode, record["status"]), (1, "failed"))
                self.assertIn("Antigravity CLI 'agy' not found", lines[1])
                self.assertIn("winget install Google.AntigravityCLI", lines[1])
                self.assertFalse((self.project / "argv.b64").exists())

    @unittest.skipUnless(os.name == "nt", "Windows refuses script shims")
    def test_windows_refuses_script_shim(self):
        shim = self.project / "agy.cmd"
        shim.write_text("@echo off\r\necho should not run > ran.txt\r\n", encoding="ascii")
        result, lines, record = self.run_case(env=self.fake_env(ORCHESTRA_AGY=str(shim)))
        self.assertEqual((result.returncode, record["status"]), (1, "failed"))
        self.assertIn("must point to agy.exe", lines[1])
        self.assertFalse((self.project / "ran.txt").exists())

    def test_command_line_limit(self):
        path = self.project / "long prompt.txt"
        path.write_text("a" * 33000, encoding="utf-8")
        result, lines, record = self.run_case(extra=("--prompt-file", str(path)))
        if os.name == "nt":
            self.assertEqual((result.returncode, record["status"]), (1, "failed"))
            self.assertIn("limit 32000", lines[1])
            self.assertIn("shorten the prompt", lines[1])
            self.assertFalse((self.project / "argv.b64").exists())
        else:
            self.assertEqual(result.returncode, 0)
            self.assertEqual(self.arguments()[-1], "--print=" + runner.full_prompt("a" * 33000))

    def test_long_prompt_under_limit_round_trips(self):
        prompt = "a" * 28000 + QUOTING  # Near the Windows limit; plain text keeps antivirus command-line scans fast.
        path = self.project / "prompt.txt"
        path.write_bytes(prompt.encode("utf-8"))
        result, _, record = self.run_case(extra=("--prompt-file", str(path)))
        self.assertEqual((result.returncode, record["status"]), (0, "done"))
        self.assertEqual(self.arguments()[-1], "--print=" + runner.full_prompt(prompt))


if __name__ == "__main__":
    unittest.main()
