"""Offline contract checks for neon-run.py against a fake Antigravity language server."""
import http.server
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

RUNNER = Path(__file__).resolve().parents[2] / 'codex/skills/orchestra/scripts/neon-run.py'
REPLY = {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", "status": "CORTEX_STEP_STATUS_DONE",
         "plannerResponse": {"response": "Files changed: a.txt\nAll checks pass."},
         "metadata": {"modelUsage": {"inputTokens": "100", "cacheReadTokens": "900", "outputTokens": "50"}}}
ASK = {"type": "CORTEX_STEP_TYPE_GENERIC", "status": "CORTEX_STEP_STATUS_WAITING", "requestedInteraction": {
    "permission": {"resource": {"action": "write_file", "target": "/elsewhere/x.txt"}}}}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        method, fake = self.path.rsplit("/", 1)[-1], self.server.fake
        fake.calls.append((method, body, self.headers.get("x-antigravity-csrf-token")))
        code, reply = 200, {}
        if method == "GetCascadeModelConfigData": reply = {"clientModelConfigs": fake.models}
        elif method == "CreateConversation": reply = {"conversation": {"id": "conv-1"}}
        elif method == "GetCascadeTrajectorySteps": reply = {"steps": fake.steps}
        elif method == "GetConversation": reply = {"id": body["conversationId"], "state": {"runState": fake.state}}
        elif method == "ConvertTrajectoryToMarkdown": reply = {"markdown": "# transcript"}
        elif method == "SendAgentMessage": fake.steps = fake.steps + [REPLY]
        elif method not in ("CreateProject", "CancelCascadeInvocation"): code, reply = 404, {"message": "unknown method"}
        data = json.dumps(reply).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


class NeonRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="orchestra neon ")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.project, self.home = root / "my project", root / "gemini"
        self.project.mkdir()
        (self.home / "antigravity/daemon").mkdir(parents=True)
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.fake = self.fake = type("Fake", (), {})()
        self.fake.calls, self.fake.steps, self.fake.state = [], [REPLY], "RUN_STATE_IDLE"
        self.fake.models = [{"modelId": "gemini-4-neon-" + effort, "quotaInfo": {"remainingFraction": 0.5, "resetTime": "soon"}}
                            for effort in ("low", "medium", "high", "xhigh")]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        (self.home / "antigravity/daemon/hub_1.json").write_text(json.dumps(
            {"pid": 1, "httpPort": self.server.server_address[1], "csrfToken": "tok"}), encoding="utf-8")

    def run_neon(self, *args, code=0):
        env = dict(os.environ, ORCHESTRA_GEMINI_HOME=str(self.home), ORCHESTRA_NEON_POLL="0.02", ORCHESTRA_NEON_NO_LAUNCH="1")
        result = subprocess.run([sys.executable, str(RUNNER), "--project", str(self.project), *args],
                                env=env, capture_output=True, timeout=60)
        output = result.stdout.decode("utf-8", errors="replace")
        self.assertEqual(result.returncode, code, output + result.stderr.decode(errors="replace"))
        return output.splitlines()

    def called(self, method):
        return [body for name, body, _ in self.fake.calls if name == method]

    def record(self):
        files = list((self.project / ".orchestra/runs").glob("*.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text(encoding="utf-8")), str(files[0])[:-len(".json")]

    def test_fresh_run_creates_project_and_reports(self):
        lines = self.run_neon("--prompt", "Do the tásk", "--effort", "high")
        self.assertRegex(lines[0], r"^\[neon-run\] \S+ done conv=conv-1 gemini-4-neon-high \d+\.\ds in=1\.0k cached=90% out=0\.1k quota=50%$")
        self.assertEqual(lines[1:], ["Files changed: a.txt", "All checks pass."])
        self.assertEqual({token for _, _, token in self.fake.calls}, {"tok"})
        project = self.called("CreateProject")[0]["project"]
        self.assertEqual(project["projectResources"]["resources"], [{"folderUri": self.project.as_uri()}])
        self.assertTrue(project["id"] and project["name"].startswith("orchestra my project "))
        created = self.called("CreateConversation")[0]
        self.assertEqual((created["projectId"], created["model"], created["tags"]), (project["id"], "gemini-4-neon-high", ["orchestra"]))
        self.assertIn("Do the tásk", created["prompt"][0]["text"])
        self.assertIn("You run headless", created["prompt"][0]["text"])
        record, base = self.record()
        self.assertEqual((record["status"], record["conversation_id"], record["exit_code"]), ("done", "conv-1", 0))
        self.assertEqual((record["input_tokens"], record["cached_input_tokens"], record["output_tokens"]), (1000, 900, 50))
        self.assertEqual(Path(base + ".last.md").read_text(encoding="utf-8"), "Files changed: a.txt\nAll checks pass.")
        self.assertEqual(Path(base + ".md").read_text(encoding="utf-8"), "# transcript")
        self.assertEqual((self.project / ".orchestra/.gitignore").read_bytes(), b"*\n")
        self.assertFalse(self.called("CancelCascadeInvocation"))

    def test_reuses_project_for_same_folder(self):
        projects = self.home / "config/projects"
        projects.mkdir(parents=True)
        (projects / "other.json").write_text(json.dumps({"id": "other", "projectResources": {"resources": [
            {"folderUri": (self.project.parent / "elsewhere").as_uri()}]}}), encoding="utf-8")
        (projects / "p1.json").write_text(json.dumps({"id": "p1", "projectResources": {"resources": [
            {"gitFolder": {"folderUri": self.project.as_uri() + "/"}}]}}), encoding="utf-8")
        self.run_neon("--prompt", "x")
        self.assertFalse(self.called("CreateProject"))
        self.assertEqual(self.called("CreateConversation")[0]["projectId"], "p1")
        self.assertEqual(self.called("CreateConversation")[0]["model"], "gemini-4-neon-medium")

    def test_model_without_effort_variants(self):
        self.fake.models = [{"modelId": "gemini-4-neon"}]
        lines = self.run_neon("--prompt", "x")
        self.assertIn(" gemini-4-neon ", lines[0])
        self.assertNotIn("quota=", lines[0])

    def test_unavailable_neon_never_starts_another_model(self):
        self.fake.models = [{"modelId": "another-model"}]
        lines = self.run_neon("--prompt", "x", code=1)
        self.assertIn("not offered", lines[1])
        self.assertFalse(self.called("CreateConversation"))

    def test_prompt_file_and_stdin(self):
        prompt = self.project.parent / "prompt.txt"
        prompt.write_bytes(b"\xef\xbb\xbfFrom a file")
        self.run_neon("--prompt-file", str(prompt))
        self.assertTrue(self.called("CreateConversation")[0]["prompt"][0]["text"].startswith("From a file\n"))

    def test_approval_prompt_blocks_and_cancels(self):
        self.fake.steps, self.fake.state = [ASK], "RUN_STATE_RUNNING"
        lines = self.run_neon("--prompt", "x", code=1)
        self.assertIn(" blocked conv=conv-1 ", lines[0])
        self.assertEqual(lines[1], "BLOCKED: approval prompt write_file /elsewhere/x.txt")
        self.assertEqual(self.called("CancelCascadeInvocation"), [{"cascadeId": "conv-1"}])
        self.assertEqual(self.record()[0]["status"], "blocked")

    def test_quota_exhausted_fails_before_starting(self):
        for model in self.fake.models: model["quotaInfo"]["remainingFraction"] = 0
        lines = self.run_neon("--prompt", "x", code=1)
        self.assertIn("quota exhausted until soon", lines[1])
        self.assertFalse(self.called("CreateConversation") or self.called("CreateProject"))

    def test_resume_sends_message_and_reads_only_new_reply(self):
        old = dict(REPLY, plannerResponse={"response": "old reply"})
        self.fake.steps = [old]
        lines = self.run_neon("--prompt", "Fix it", "--resume", "conv-9")
        self.assertIn(" done conv=conv-9 ", lines[0])
        self.assertEqual(lines[1], "Files changed: a.txt")
        sent = self.called("SendAgentMessage")[0]
        self.assertEqual(sent["recipient"], "conv-9")
        self.assertTrue(sent["content"].startswith("Fix it\n"))
        self.assertFalse(self.called("CreateConversation") or self.called("CreateProject"))
        self.assertEqual(self.record()[0]["input_tokens"], 1000)

    def test_timeout_cancels(self):
        self.fake.steps, self.fake.state = [], "RUN_STATE_RUNNING"
        lines = self.run_neon("--prompt", "x", "--timeout-min", "0.005", code=1)
        self.assertIn(" timeout conv=conv-1 ", lines[0])
        self.assertEqual(self.called("CancelCascadeInvocation"), [{"cascadeId": "conv-1"}])
        self.assertEqual(self.record()[0]["exit_code"], 124)

    def test_idle_without_reply_fails(self):
        self.fake.steps = []
        lines = self.run_neon("--prompt", "x", code=1)
        self.assertIn(" failed conv=conv-1 ", lines[0])
        self.assertEqual(lines[1], "Idle without a final reply.")

    def test_app_not_running(self):
        (self.home / "antigravity/daemon/hub_1.json").unlink()
        lines = self.run_neon("--prompt", "x", code=1)
        self.assertIn("BLOCKED: Antigravity is not running", lines[1])
        self.assertFalse(self.fake.calls)

    def test_stale_hub_file_is_skipped(self):
        stale = self.home / "antigravity/daemon/hub_2.json"
        stale.write_text(json.dumps({"pid": 2, "httpPort": 1, "csrfToken": "old"}), encoding="utf-8")
        os.utime(stale, (2000000000, 2000000000))  # Newest by mtime, but nothing listens there.
        self.run_neon("--prompt", "x")
        self.assertEqual({token for _, _, token in self.fake.calls}, {"tok"})


if __name__ == "__main__":
    unittest.main()
