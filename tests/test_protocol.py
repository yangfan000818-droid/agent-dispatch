from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

if __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from .support import DispatchTestBase, SKILL_DIR, _init_git_repo, _mock_process
else:
    from support import DispatchTestBase, SKILL_DIR, _init_git_repo, _mock_process

from fixtures_protocol import MESSAGE, MODEL, OPENCODE_USAGE, SAMPLES, SESSION_ID, UNICODE_MESSAGE, USAGE

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from dispatch_lib import agents, state, parsing, process


class ProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.cwd = Path(temp.name)
        self.stdout = self.cwd / "stdout"
        self.stderr = self.cwd / "stderr"
        self.last = self.cwd / "last"

    def invoke(self, agent, data, *, final=None, role="reviewer", options=None, **overrides):
        def run(cmd, *, stdout_path, stderr_path, progress_label, **kwargs):
            self.command = cmd
            self.env = kwargs["env"]
            self.assertIs(kwargs["on_heartbeat"], options.get("on_heartbeat"))
            self.assertEqual((stdout_path, stderr_path, progress_label), (self.stdout, self.stderr, "test"))
            if data is not None:
                stdout_path.write_bytes(data)
            if agent == "codex":
                self.assertFalse(self.last.exists())
                self.assertEqual(cmd[cmd.index("-o") + 1], str(self.last))
                if final is not None:
                    self.last.write_bytes(final)
            values = dict(exit_code=0, timed_out=False, interrupted=False, duration_sec=1,
                          stdout_path=stdout_path, stderr_path=stderr_path, stdout_size=len(data or b""),
                          stderr_size=0, output_complete=True)
            return process.ProcessResult(**{**values, **overrides})

        options = dict(options or {})
        if agent == "codex":
            options["out_last_msg"] = self.last
        with mock.patch.object(state, "resolve_bin", return_value=agent), \
                mock.patch.object(agents, "detect_configured_model", return_value=None), \
                mock.patch.object(process, "run_subprocess_managed", side_effect=run):
            return getattr(agents, f"invoke_{agent}")(
                "prompt", self.cwd, role, "task", stdout_path=self.stdout,
                stderr_path=self.stderr, progress_label="test", **options,
            )

    def test_agent_heartbeat_forwarding(self):
        for agent in agents.AGENT_NAMES:
            with self.subTest(agent=agent):
                self.invoke(agent, SAMPLES[agent]["success"], options={"on_heartbeat": mock.Mock()})

    def test_review_flags_fresh_and_resumed(self):
        policy = agents.policy_settings("claude", self.cwd, review=True, mode=None)
        self.assertEqual(policy["tools"], "Read,Glob,Grep")
        self.assertIs(policy["safe_mode"], True)
        for session in (None, SESSION_ID):
            options = {"resume_session": session, "sandbox": "workspace-write"}
            self.invoke("codex", SAMPLES["codex"]["success"], options=options)
            self.assertEqual(self.command[1:7], ["--no-daemon", "-s", "read-only", "-a", "never", "exec"])
            self.assertEqual("resume" in self.command, bool(session))
            self.assertIn("--json", self.command)
            self.invoke("codex", SAMPLES["codex"]["success"], role="worker", options=options)
            self.assertEqual(self.command[1:4], ["--no-daemon", "-s", "workspace-write"])
            self.invoke("claude", SAMPLES["claude"]["success"], options={"resume_session": session})
            self.assertEqual("--resume" in self.command, bool(session))
            self.assertIn("--safe-mode", self.command)
            self.assertEqual(self.command[self.command.index("--tools") + 1], "Read,Glob,Grep")
            self.assertNotIn("--strict-mcp-config", self.command)
            self.assertEqual(self.command[self.command.index("--permission-mode") + 1], "plan")
            self.assertEqual(self.command[self.command.index("--permission-prompts") + 1], "none")
            self.assertIn("--disallowed-tools=" + ",".join(agents.CLAUDE_READONLY_DISALLOWED_TOOLS), self.command)
            self.assertIn("--verbose", self.command)
            self.assertIn("stream-json", self.command)
            self.invoke("claude", SAMPLES["claude"]["success"], role="worker", options={"resume_session": session})
            self.assertNotIn("--safe-mode", self.command)
            self.assertNotIn("--tools", self.command)
            self.invoke("agy", SAMPLES["agy"]["success"], options={"resume_session": session})
            self.assertEqual("--conversation" in self.command, bool(session))
            self.assertIn("--no-server", self.command)
            self.assertEqual(self.command[self.command.index("--mode") + 1], "plan")
            self.assertIn("--sandbox", self.command)
            self.invoke("agy", SAMPLES["agy"]["success"], role="worker", options={"resume_session": session})
            self.assertIn("--no-server", self.command)

    def test_invalid_session_ids_in_output_and_resume(self):
        for agent in ("claude", "codex", "agy"):
            data = SAMPLES[agent]["success"]
            self.assertTrue(agents.valid_session_id(agent, "0._:-" + "a" * 123))
            for invalid in ("--help", "a" * 129, "a\n", 123, False, [], {}):
                with self.subTest(agent=agent, invalid=invalid):
                    self.assertFalse(agents.valid_session_id(agent, invalid))
                    bad = data.replace(json.dumps(SESSION_ID).encode(), json.dumps(invalid).encode())
                    result = self.invoke(agent, bad)
                    self.assertTrue(result["is_error"])
                    self.assertIsNone(result["session_id"])
                    self.assertIn("protocol error", " ".join(result["errors"]))
                    with self.assertRaises(SystemExit):
                        self.invoke(agent, data, options={"resume_session": invalid})

    def test_pi_and_opencode_session_id_length_limit(self):
        for agent, boundary in (("pi", "p._-" + "a" * 124), ("opencode", "ses_" + "a" * 124)):
            with self.subTest(agent=agent):
                self.assertTrue(agents.valid_session_id(agent, boundary))
                invalid = boundary + "x"
                self.assertFalse(agents.valid_session_id(agent, invalid))
                data = SAMPLES[agent]["success"]
                result = self.invoke(agent, data.replace(SESSION_ID.encode(), invalid.encode()))
                self.assertTrue(result["is_error"])
                self.assertIsNone(result["session_id"])
                with self.assertRaisesRegex(SystemExit, "session ID"):
                    self.invoke(agent, data, options={"resume_session": invalid})

    def test_opencode_resume_accepts_apfs_case_alias_only_for_same_directory(self):
        cwd = self.cwd / "Project"
        alias = self.cwd / "PROJECT"
        info = {"id": SESSION_ID, "title": "agent-dispatch task worker", "location": {"directory": str(alias)}}
        with mock.patch.object(state, "resolve_bin", return_value="opencode"), \
                mock.patch.object(agents, "_opencode_session", return_value=info), \
                mock.patch.object(state, "canonical_path", side_effect=lambda path: path.with_name(path.name.lower())):
            self.assertIsNone(agents.opencode_resume_reason(SESSION_ID, cwd, "worker", "task", None))
            reason = agents.opencode_resume_reason(SESSION_ID, self.cwd / "other", "worker", "task", None)
            self.assertIn("directory", reason)

    def test_agy_rejects_invalid_nested_session_ids(self):
        for kind in ("step_update", "result"):
            event = {"event": kind, kind: {"conversation_id": 123, "response": MESSAGE}}
            data = SAMPLES["agy"]["success"] + json.dumps(event).encode()
            with self.subTest(kind=kind):
                result = self.invoke("agy", data)
                self.assertTrue(result["is_error"])
                self.assertIsNone(result["session_id"])

    def test_fixtures(self):
        for agent, samples in SAMPLES.items():
            for name, data in samples.items():
                with self.subTest(agent=agent, name=name):
                    result = self.invoke(agent, data)
                    self.assertNotIn("raw_stdout", result)
                    self.assertNotIn("raw_stderr", result)
                    self.assertEqual(result["is_error"], name not in ("success", "unicode"))
                    if not result["is_error"]:
                        self.assertEqual(result["session_id"], SESSION_ID)
                        self.assertEqual(result["models_used"], [] if agent == "opencode" else [MODEL])
                        self.assertEqual(result["usage"], OPENCODE_USAGE if agent == "opencode" else USAGE)
                        self.assertEqual(result["result_text"], UNICODE_MESSAGE if name == "unicode" else MESSAGE)

    def test_process_failures_override_success(self):
        for agent, samples in SAMPLES.items():
            for failure in ({"exit_code": 1}, {"timed_out": True}, {"interrupted": True}, {"output_complete": False}):
                with self.subTest(agent=agent, failure=failure):
                    self.assertTrue(self.invoke(agent, samples["success"], **failure)["is_error"])

    def test_frames_and_read_failures(self):
        for agent, samples in SAMPLES.items():
            with self.subTest(agent=agent):
                self.stdout.unlink(missing_ok=True)
                self.assertTrue(self.invoke(agent, None)["is_error"])
                errors = self.invoke(agent, samples["error"] + b"{")["errors"]
                self.assertTrue(any("invalid NDJSON" in error for error in errors))
                valid = samples["success"]
                self.assertFalse(self.invoke(agent, valid.rstrip(b"\n"))["is_error"])
                for corrupt in (b"{", b"[]", b'{"type":"\xff","event":"init"}', b"garbage", b'{"type":NaN}'):
                    self.assertTrue(self.invoke(agent, valid + corrupt)["is_error"])
                    self.assertTrue(self.invoke(agent, corrupt + b"\n" + valid)["is_error"])
                frame = b'{"type":"init","event":"init"}'.ljust(parsing.MAX_NDJSON_FRAME_BYTES)
                self.assertFalse(self.invoke(agent, frame + b"\n" + valid)["is_error"])
                self.assertTrue(self.invoke(agent, frame + b" \n" + valid)["is_error"])

    def test_terminal_payload_requirements(self):
        claude = {"session_id": SESSION_ID, "type": "result", "result": MESSAGE}
        agy = {"event": "result", "response": MESSAGE}
        for agent, cases in (
            ("claude", [{"session_id": " "}, {"is_error": True}, {"subtype": "error_max_turns"}, {"result": " "}]),
            ("agy", [{"status": "FAIL"}, {"error": "failure"}, {"response": " "}]),
        ):
            terminal = claude if agent == "claude" else agy
            for override in cases:
                with self.subTest(agent=agent, override=override):
                    self.assertTrue(self.invoke(agent, json.dumps({**terminal, **override}).encode())["is_error"])
            envelope = {"session_id": SESSION_ID, "result": MESSAGE, "response": MESSAGE}
            self.assertTrue(self.invoke(agent, json.dumps(envelope).encode())["is_error"])
            structured = {"structured_output": {"status": "PASS"}, "session_id": SESSION_ID,
                          "type" if agent == "claude" else "event": "result"}
            self.assertFalse(self.invoke(agent, json.dumps(structured).encode())["is_error"])
            structured["structured_output"] = {}
            self.assertTrue(self.invoke(agent, json.dumps(structured).encode())["is_error"])
        self.assertFalse(self.invoke("agy", b'{"event":"result","status":"success","response":"ok"}')["is_error"])

    def test_claude_auto_mode_result_keeps_failure_and_sanitizes_metadata(self):
        secret = "private-command /private/path"
        denials = [
            {"tool_name": "Bash", "tool_use_id": "bash-1", "tool_input": {"command": secret},
             "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "Bash", "tool_use_id": "bash-1", "tool_input": {"command": secret},
             "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "/private/secret-tool", "tool_use_id": "x-1", "tool_input": {"path": secret},
             "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "Read", "tool_use_id": "read-1", "tool_input": {"path": secret}},
            {"tool_name": "Bash", "tool_use_id": "bash-2", "auto_mode_unchecked": "allowed"},
        ]
        result_event = {
            "type": "result", "subtype": "success", "is_error": True, "session_id": SESSION_ID,
            "errors": [f"Auto mode could not decide Bash (4 calls): {secret} [auto_mode_unchecked]"],
            "result": "partial body", "permission_denials": denials,
        }
        data = (
            json.dumps({"type": "system", "subtype": "init", "session_id": SESSION_ID}) + "\n" +
            json.dumps(result_event) + "\n"
        ).encode()
        result = self.invoke("claude", data, exit_code=1)
        self.assertTrue(result["is_error"])
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["result_text"], "partial body")
        self.assertIn("Claude reported an error result", result["errors"])
        self.assertIn("auto_mode_unchecked", result["errors"])
        serialized = json.dumps(result)
        for secret_part in ("private", "secret-tool", "tool_input"):
            self.assertNotIn(secret_part, serialized)
        self.assertEqual(result["permission_denials"], [
            {"tool_name": "Bash", "tool_use_id": "bash-1", "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "Bash", "tool_use_id": "bash-1", "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "other", "tool_use_id": "x-1", "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "Read", "tool_use_id": "read-1"},
            {"tool_name": "Bash", "tool_use_id": "bash-2"},
        ])
        self.assertTrue(self.invoke("claude", data, output_complete=False)["is_error"])
        assistant = {"type": "assistant", "message": {"content": [{"type": "text", "text": "partial"}]}}
        empty = dict(result_event, result="")
        partial = self.invoke("claude", (json.dumps(assistant) + "\n" + json.dumps(empty)).encode())
        self.assertEqual(partial["result_text"], "partial")
        self.assertTrue(partial["is_error"])

        success = self.invoke("claude", json.dumps({
            "type": "result", "subtype": "success", "is_error": False, "session_id": SESSION_ID,
            "result": MESSAGE, "errors": ["[auto_mode_unchecked]"],
        }).encode())
        self.assertFalse(success["is_error"])
        self.assertNotIn("auto_mode_unchecked", success["errors"])

        prose = self.invoke("claude", json.dumps({
            "type": "result", "subtype": "error_during_execution", "is_error": True,
            "session_id": SESSION_ID, "result": f"Auto mode {secret} [auto_mode_unchecked]",
        }).encode(), exit_code=1)
        self.assertTrue(prose["is_error"])
        self.assertNotIn("auto_mode_unchecked", prose["errors"])
        missing = self.invoke("claude", json.dumps({
            "type": "result", "subtype": "error_during_execution", "is_error": True,
            "session_id": SESSION_ID, "result": "failed",
            "errors": ["missing tool_result [missing_tool_result]"],
        }).encode(), exit_code=1)
        self.assertNotIn("auto_mode_unchecked", missing["errors"])

    def test_codex_terminal_and_warnings(self):
        samples = SAMPLES["codex"]
        commentary = samples["missing_terminal"] + b'{"type":"turn.completed"}'
        self.assertTrue(self.invoke("codex", commentary)["is_error"])
        self.assertFalse(self.invoke("codex", commentary, final=b"done")["is_error"])
        self.assertTrue(self.invoke("codex", samples["missing_terminal"], final=b"done")["is_error"])
        self.assertTrue(self.invoke("codex", samples["error"] + samples["success"])["is_error"])
        recovered = self.invoke("codex", b'{"type":"error"}\n' + samples["success"])
        self.assertFalse(recovered["is_error"])
        self.assertTrue(recovered["warnings"])

    def test_codex_empty_last_turn_never_reuses_previous_output(self):
        start = b'{"type":"turn.started"}\n'
        first = start + SAMPLES["codex"]["success"]
        second = first + start
        for final in (None, b"", b"stale"):
            with self.subTest(final=final):
                result = self.invoke("codex", second + b'{"type":"turn.completed"}', final=final)
                self.assertTrue(result["is_error"])
                self.assertEqual(result["result_text"], "")
        message = b'{"type":"item.completed","item":{"type":"agent_message","text":"new"}}\n'
        incomplete = self.invoke("codex", second + message)
        self.assertTrue(incomplete["is_error"])
        self.assertIsNone(incomplete["usage"])
        complete = second + message + message.replace(b'"new"', b'" "') + b'{"type":"turn.completed"}'
        self.assertEqual(self.invoke("codex", complete)["result_text"], "new")
        self.assertEqual(self.invoke("codex", complete, final=b"file")["result_text"], "file")
        single = self.invoke("codex", start + b'{"type":"turn.completed"}', final=b"file")
        self.assertFalse(single["is_error"])
        self.assertEqual(single["result_text"], "file")

    def test_codex_file_precedence_and_bounds(self):
        data = SAMPLES["codex"]["success"]
        self.last.write_bytes(b"stale")
        self.assertEqual(self.invoke("codex", data)["result_text"], MESSAGE)
        for final in (b"", b" \n", b"\xff", b"a" * (agents.MAX_FINAL_MESSAGE_BYTES + 1)):
            result = self.invoke("codex", data, final=final)
            self.assertFalse(result["is_error"])
            self.assertEqual(result["result_text"], MESSAGE)
        boundary = b"a" * agents.MAX_FINAL_MESSAGE_BYTES
        self.assertEqual(self.invoke("codex", data, final=boundary)["result_text"], boundary.decode())

    def test_agy_null_response_uses_result(self):
        data = b'{"event":"result","result":{"response":null,"result":"fallback"}}\n'
        self.assertEqual(self.invoke("agy", data)["result_text"], "fallback")

    def test_opencode_final_step_and_session(self):
        success = SAMPLES["opencode"]["success"]
        tool_step = success.replace(b'"stop"', b'"tool-calls"').replace(MESSAGE.encode(), b"Working")
        last = success.replace(b'msg_1', b'msg_2')
        result = self.invoke("opencode", tool_step + last)
        self.assertFalse(result["is_error"])
        self.assertEqual(result["result_text"], MESSAGE)
        self.assertEqual(result["usage"]["input"], 34)
        self.assertEqual(result["usage"]["cache"]["read"], 4)
        self.assertEqual(result["cost_usd"], 0.02)
        for invalid in (
            tool_step, success.replace(b'"stop"', b'"length"'), success.replace(MESSAGE.encode(), b' '),
            tool_step + last.replace(MESSAGE.encode(), b''), success + last.splitlines()[0],
            success.replace(b'msg_1', b'msg_bad', 1), success.replace(SESSION_ID.encode(), b'bad'),
            tool_step + last.replace(SESSION_ID.encode(), b'ses_other'),
            success + b'{"type":"error","error":{"message":"failed"}}',
        ):
            with self.subTest(invalid=invalid):
                self.assertTrue(self.invoke("opencode", invalid)["is_error"])
        mismatch = self.invoke("opencode", success, options={"resume_session": "ses_other"})
        self.assertTrue(mismatch["is_error"])

    def test_opencode_retry_without_message_id(self):
        start, text, finish = SAMPLES["opencode"]["success"].splitlines()
        retry = json.dumps({"type": "retry", "sessionID": SESSION_ID}).encode()
        data = b"\n".join((start, text, retry, text, finish))
        result = self.invoke("opencode", data)
        self.assertFalse(result["is_error"])
        self.assertEqual(result["result_text"], MESSAGE)
        missing = retry.replace(b'"retry"', b'"step_start"')
        self.assertTrue(self.invoke("opencode", data.replace(retry, missing))["is_error"])

    def test_opencode_review_config_agents(self):
        config = json.loads(agents._opencode_review_config('{"agents":null}'))
        self.assertIn(agents.OPENCODE_REVIEW_AGENT, config["agents"])
        for invalid in ([], "", False, 1):
            with self.subTest(invalid=invalid), self.assertRaises(SystemExit):
                agents._opencode_review_config(json.dumps({"agents": invalid}))

    def test_opencode_review_permissions_and_model(self):
        inline = '{"model":"local/group/model#low","agents":{"title":{"model":"local/other"}}}'
        options = {"resume_session": SESSION_ID, "model": "local/group/model#low", "effort": "high"}
        with mock.patch.dict(os.environ, OPENCODE_CONFIG_CONTENT=inline):
            for role in ("worker", "reviewer"):
                result = self.invoke("opencode", SAMPLES["opencode"]["success"], role=role, options=options)
                self.assertEqual(self.command[1:5], ["run", "--standalone", "--format", "json"])
                self.assertNotIn("--auto", self.command)
                self.assertEqual(self.command[self.command.index("--session") + 1], SESSION_ID)
                self.assertEqual(self.command[self.command.index("--model") + 1], "local/group/model#high")
                self.assertEqual(result["models_used"], ["local/group/model#high"])
                if role == "worker":
                    self.assertNotIn("--agent", self.command)
                    self.assertEqual(self.env["OPENCODE_CONFIG_CONTENT"], inline)
                    continue
                selected = self.command[self.command.index("--agent") + 1]
                config = json.loads(self.env["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(config["agents"]["title"], {"model": "local/other"})
                rules = config["agents"][selected]["permissions"]
                self.assertEqual(rules[0], {"action": "*", "resource": "*", "effect": "deny"})
                self.assertEqual({r["action"] for r in rules if r["effect"] == "allow"}, {"read", "grep", "glob"})
        with self.assertRaises(SystemExit):
            self.invoke("opencode", b"", options={"resume_session": "--auto"})

    def test_pi_terminal_response_and_retries(self):
        samples = SAMPLES["pi"]
        _, progress, final, settled = samples["success"].split(b"\n")[:4]
        for data in (
            final + b"\n" + settled,
            samples["missing_terminal"] + settled,
            samples["success"].replace(b'"aborted": false', b'"aborted": true'),
            samples["success"].replace(MESSAGE.encode(), b" "),
            samples["success"].removesuffix(settled + b"\n"),
            samples["success"] + b'{"type":"auto_retry_end","success":false}',
            samples["success"] + b'{"type":"agent_start"}',
        ):
            with self.subTest(data=data):
                self.assertTrue(self.invoke("pi", data)["is_error"])
        for reason in ("error", "aborted", "length", "pending", "toolUse"):
            with self.subTest(reason=reason):
                result = self.invoke("pi", samples["success"].replace(b'"stop"', json.dumps(reason).encode()))
                self.assertEqual(result["exit_code"], 0)
                self.assertTrue(result["is_error"])
                self.assertIn(reason, " ".join(result["errors"]))
        retried = samples["error"] + b'{"type":"agent_start"}\n' + b"\n".join((progress, final, settled))
        self.assertFalse(self.invoke("pi", retried)["is_error"])
        mismatch = self.invoke("pi", samples["success"], options={"resume_session": "another-id"})
        self.assertTrue(mismatch["is_error"])

    def test_pi_role_tools_and_sessions(self):
        for role in ("worker", "reviewer"):
            for session in (None, SESSION_ID):
                options = {"model": "provider/model", "effort": "minimal", "resume_session": session}
                self.invoke("pi", SAMPLES["pi"]["success"], role=role, options=options)
                cmd = self.command
                self.assertIn("--print", cmd)
                self.assertEqual(cmd[cmd.index("--mode") + 1], "json")
                self.assertEqual(cmd[cmd.index("--model") + 1], "provider/model")
                self.assertEqual(cmd[cmd.index("--thinking") + 1], "minimal")
                self.assertEqual(cmd[cmd.index("--session-dir") + 1], str(self.cwd / f"pi-{role}"))
                self.assertEqual("--session" in cmd, bool(session))
                if session:
                    self.assertEqual(cmd[cmd.index("--session") + 1], session)
                if role == "reviewer":
                    self.assertEqual(cmd[cmd.index("--tools") + 1], "read,grep,find,ls")
                    self.assertIn("--no-extensions", cmd)
                    self.assertIn("--no-mcp", cmd)
                    self.assertIn("--no-approve", cmd)
        with self.assertRaises(SystemExit):
            self.invoke("pi", SAMPLES["pi"]["success"], options={"resume_session": "../other.jsonl"})


class TestEffort(DispatchTestBase):
    def test_effort_and_claude_model_fallback(self):
        self.assertEqual(agents.validate_effort("none", "agy"), "none")
        self.assertEqual(agents.validate_effort("custom", "codex"), "custom")
        self.assertEqual(agents.validate_effort("off", "pi"), "off")
        for agent, effort in (("agy", "custom"), ("claude", "none"), ("pi", "none")):
            with self.assertRaises(SystemExit):
                agents.validate_effort(effort, agent)
        settings = self.tmp_path / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text('{"env":{"ANTHROPIC_MODEL":"fallback"}}')
        with mock.patch.object(Path, "home", return_value=self.tmp_path):
            self.assertEqual(agents.detect_configured_model("claude"), "fallback")

class TestStrictPayloadFields(unittest.TestCase):
    def setUp(self) -> None:
        self.review = {
            "verdict": "REQUEST_CHANGES",
            "summary": "bug",
            "dod_checks": [{"criterion": "works", "status": "FAIL", "evidence": "error"}],
            "findings": [{"severity": "high", "file": "a.py", "line": "1", "issue": "bug", "suggestion": "fix"}],
            "verification": {"commands_run": [], "notes": ""},
        }

    def test_missing_line_is_not_normalized_to_empty_string(self) -> None:
        del self.review["findings"][0]["line"]
        normalized = parsing.normalize_review_payload(self.review)
        self.assertNotIn("line", normalized["findings"][0])
        valid, errors = parsing.validate_review_payload(normalized)
        self.assertFalse(valid)
        self.assertIn("findings[0].line", " ".join(errors))

    def test_unknown_review_fields(self) -> None:
        payload = self.review
        self.assertEqual(parsing.validate_review_payload(payload), (True, []))
        for path, target in (
            ("", payload),
            ("dod_checks[0].", payload["dod_checks"][0]),
            ("findings[0].", payload["findings"][0]),
            ("verification.", payload["verification"]),
        ):
            with self.subTest(path=path):
                target["extra"] = None
                valid, errors = parsing.validate_review_payload(payload)
                del target["extra"]
                self.assertFalse(valid)
                self.assertIn(path + "extra", " ".join(errors))

class TestParsingAndConsistency(unittest.TestCase):
    def test_parse_json_robust_prefers_fenced_block_and_required_keys(self) -> None:
        raw = (
            'Here is review:\n```json\n'
            '{"verdict":"PASS","summary":"ok","dod_checks":[],"findings":[],"verification":{"commands_run":[],"notes":"ok"}}\n'
            '```\nTrailing debug snippet: {"debug": true}'
        )
        parsed = parsing.parse_json_robust(
            raw,
            required_keys=("verdict", "summary", "dod_checks", "findings", "verification"),
        )
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed["verdict"], "PASS")

        # Even without required_keys, fenced block must beat trailing inline JSON
        parsed_no_req = parsing.parse_json_robust(raw)
        self.assertEqual(parsed_no_req["verdict"], "PASS")

    def test_normalize_review_line(self) -> None:
        payload = {
            "verdict": "REQUEST_CHANGES",
            "summary": "bug",
            "dod_checks": [],
            "findings": [
                {"severity": "high", "file": "a.py", "line": 42, "issue": "bad", "suggestion": "fix"},
                {"severity": "low", "file": "b.py", "line": None, "issue": "note", "suggestion": "fix"},
            ],
            "verification": {"commands_run": [], "notes": ""},
        }
        norm = parsing.normalize_review_payload(payload)
        ok, errs = parsing.validate_review_payload(norm)
        self.assertTrue(ok, errs)
        self.assertEqual(norm["findings"][0]["line"], "42")
        self.assertEqual(norm["findings"][1]["line"], "")

    def test_consistency_checks_flag_false_green(self) -> None:
        rev_warn = parsing.check_review_consistency(
            {
                "verdict": "PASS",
                "findings": [{"severity": "high"}],
                "dod_checks": [{"status": "FAIL"}, {"status": "UNVERIFIED"}],
            }
        )
        self.assertEqual(len(rev_warn), 3)

        rev_empty_req = parsing.check_review_consistency(
            {"verdict": "REQUEST_CHANGES", "findings": [], "dod_checks": [{"status": "PASS"}]}
        )
        self.assertEqual(len(rev_empty_req), 1)

    def test_consistency_advisories_and_fenced_backticks_in_json_string(self) -> None:
        raw = (
            "Review:\n```json\n"
            '{"verdict":"PASS","summary":"example ```py\\ncode\\n``` end","dod_checks":[],"findings":[{"severity":"medium","file":"a.py","line":"1","issue":"m","suggestion":"s"}],"verification":{"commands_run":[],"notes":"ok"}}\n'
            "\n```\n"
        )
        parsed = parsing.parse_json_robust(
            raw,
            required_keys=("verdict", "summary", "dod_checks", "findings", "verification"),
        )
        self.assertIsInstance(parsed, dict)
        self.assertEqual(parsed["verdict"], "PASS")
        self.assertIn("```py", parsed["summary"])

        adv_pass = parsing.check_review_consistency(parsed)
        self.assertTrue(any("medium finding" in w for w in adv_pass))

        adv_req = parsing.check_review_consistency(
            {
                "verdict": "REQUEST_CHANGES",
                "dod_checks": [{"status": "PASS"}],
                "findings": [{"severity": "low", "file": "a.py", "line": "1", "issue": "nit", "suggestion": "x"}],
            }
        )
        self.assertTrue(any("low-severity finding" in w for w in adv_req))

class TestAgentConfiguration(DispatchTestBase):
    def test_opencode_configured_model(self):
        with mock.patch.dict(os.environ, OPENCODE_CONFIG_DIR=str(self.tmp_path), OPENCODE_CONFIG="",
                             OPENCODE_CONFIG_CONTENT=""):
            (self.tmp_path / "opencode.json").write_text('{"model":"local/group/model#high"}')
            self.assertEqual(agents.detect_configured_model("opencode"), "local/group/model#high")
            (self.tmp_path / "opencode.jsonc").write_text(
                '{/* model */ "model":{"providerID":"local","model":"other","variant":"max",},}'
            )
            self.assertEqual(agents.detect_configured_model("opencode"), "local/other#max")
            os.environ["OPENCODE_CONFIG_CONTENT"] = '{"model":"local/inline"}'
            self.assertEqual(agents.detect_configured_model("opencode"), "local/inline")

    def test_pi_configured_model(self):
        settings = self.tmp_path / "settings.json"
        with mock.patch.dict(os.environ, PI_CODING_AGENT_DIR=str(self.tmp_path)):
            settings.write_text('{"defaultProvider":"local","defaultModel":"group/model"}')
            self.assertEqual(agents.detect_configured_model("pi"), "local/group/model")
            settings.write_text('{"defaultModel":"standalone"}')
            self.assertEqual(agents.detect_configured_model("pi"), "standalone")
            settings.write_text('{"defaultProvider":"local"}')
            self.assertIsNone(agents.detect_configured_model("pi"))

    def test_invoke_agy_uses_stdin_stream_json_and_sandbox(self) -> None:
        captured = {}

        def fake_run(cmd, *, input_text, cwd, env, timeout, on_heartbeat):
            self.assertIsNone(on_heartbeat)
            captured["cmd"] = cmd
            captured["input_text"] = input_text
            ndjson = "\n".join(
                [
                    json.dumps({"event": "init", "conversation_id": "c-99", "init": {"model": "gemini-test"}}),
                    json.dumps({"event": "result", "result": {"conversation_id": "c-99", "status": "SUCCESS", "response": "done"}}),
                ]
            )
            return 0, ndjson, "", False

        with mock.patch.object(state, "resolve_bin", return_value="/usr/local/bin/agy"):
            with _mock_process(fake_run):
                out = agents.invoke_agy(
                    prompt="BIG_PROMPT_PAYLOAD",
                    stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err", progress_label="agy",
                    cwd=self.tmp_path,
                    role="reviewer",
                    task_id="t1",
                    mode="plan",
                    sandbox=True,
                    resume_session="prev-conv",
                )
        self.assertNotIn("BIG_PROMPT_PAYLOAD", " ".join(captured["cmd"]))
        self.assertIn("--input-format", captured["cmd"])
        self.assertIn("--disable-slash-commands", captured["cmd"])
        self.assertIn("--sandbox", captured["cmd"])
        self.assertIn("--conversation", captured["cmd"])
        self.assertEqual(
            json.loads(captured["input_text"]),
            {"event": "user", "message": {"content": "BIG_PROMPT_PAYLOAD"}},
        )
        self.assertEqual(out["models_used"], ["gemini-test"])
        self.assertFalse(out["is_error"])

    def test_claude_settings_precedence(self) -> None:
        repo = self.tmp_path / "repo_perm"
        repo.mkdir()
        _init_git_repo(repo)
        fake_home = self.tmp_path / "fake_home"
        (fake_home / ".claude").mkdir(parents=True)
        (fake_home / ".claude" / "settings.json").write_text(
            json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}), encoding="utf-8"
        )
        (repo / ".claude").mkdir()
        (repo / ".claude" / "settings.json").write_text(
            json.dumps({"permissions": {"defaultMode": "dontAsk"}}), encoding="utf-8"
        )
        (repo / "app" / ".claude").mkdir()
        (repo / "app" / ".claude" / "settings.local.json").write_text(
            json.dumps({"permissions": {"defaultMode": "auto"}}), encoding="utf-8"
        )

        with mock.patch("pathlib.Path.home", return_value=fake_home):
            self.assertEqual(agents.detect_claude_default_permission_mode(repo / "app"), "auto")
            (repo / "app" / ".claude" / "settings.local.json").unlink()
            self.assertEqual(agents.detect_claude_default_permission_mode(repo / "app"), "dontAsk")
            (repo / ".claude" / "settings.json").unlink()
            self.assertEqual(agents.detect_claude_default_permission_mode(repo / "app"), "bypassPermissions")

    def test_strict_required_keys_and_deep_json(self):
        required = ("verdict", "summary")
        partial = '{"verdict":"PASS"}'
        for text in (partial, f"noise {partial}", f"```json\n{partial}\n```"):
            self.assertEqual(parsing.parse_json_robust(text, required), {"verdict": "PASS"})
            self.assertIsNone(parsing.parse_json_robust(text, required, strict_required=True))
        deep = "[" * 1500 + "]" * 1500
        self.assertIsNone(parsing.parse_json_robust(deep, required, strict_required=True))
        complete = {"verdict": "PASS", "summary": "ok"}
        text = f"```json\n{deep}\n```\n{json.dumps(complete)}"
        self.assertEqual(parsing.parse_json_robust(text, required, strict_required=True), complete)

    def test_configured_model_priority(self):
        settings = self.tmp_path / ".claude/settings.json"
        settings.parent.mkdir()
        env = {f"ANTHROPIC_DEFAULT_{family}_MODEL": family for family in ("SONNET", "OPUS", "HAIKU")}
        with mock.patch.object(Path, "home", return_value=self.tmp_path):
            for family in ("SONNET", "OPUS", "HAIKU"):
                settings.write_text(json.dumps({"model": "  ", "env": env}))
                self.assertEqual(agents.detect_configured_model("claude"), family)
                del env[f"ANTHROPIC_DEFAULT_{family}_MODEL"]
        config = self.tmp_path / "config.toml"
        with mock.patch.dict(os.environ, CODEX_HOME=str(self.tmp_path)):
            config.write_text("model = 'top' # comment\n[profiles.dev]\nmodel = 'nested'\n")
            self.assertEqual(agents.detect_configured_model("codex"), "top")
            config.write_text("[profiles.dev]\nmodel = 'nested'\n")
            self.assertIsNone(agents.detect_configured_model("codex"))


@unittest.skipUnless(
    os.environ.get("AGENT_DISPATCH_LIVE_TESTS") == "1",
    "Set AGENT_DISPATCH_LIVE_TESTS=1 to run live CLI smoke checks",
)
class TestLiveCliSmoke(unittest.TestCase):
    def test_doctor_and_cli_help_flags(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            from dispatch_lib import lifecycle
            lifecycle.cmd_doctor(argparse.Namespace(cwd=str(SKILL_DIR)))
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["claude_default_permission_mode"], agents.detect_claude_default_permission_mode(SKILL_DIR))
        for agent in agents.AGENT_NAMES:
            self.assertEqual(doc["configured_models"][agent], agents.detect_configured_model(agent))
            self.assertEqual(doc["tools"][agent]["path"], state.resolve_bin(agent))
        stream_flags = ("--output-format", "--json-schema", "--disable-slash-commands", "--effort", "--model", "stream-json")
        codex_exec = ["--no-daemon", "-s", "read-only", "-a", "never", "exec"]
        exec_flags = ("--json", "--output-last-message", "--model", "--config")
        schema_flags = (*exec_flags, "--output-schema", "--skip-git-repo-check")
        for cli_name, check_args, flags in (
            ("claude", [], (*stream_flags, "--print", "--verbose", "--permission-prompts", "--permission-mode",
                            "--disallowed-tools", "--resume", "--safe-mode", "--tools")),
            ("codex", [], ("--no-daemon", "--sandbox", "--ask-for-approval")),
            ("codex", codex_exec, schema_flags),
            ("codex", [*codex_exec, "resume"], schema_flags),
            ("codex", [*codex_exec, "review"], (*exec_flags, "--uncommitted")),
            ("agy", [], (*stream_flags, "--no-server", "--input-format", "--mode", "--sandbox", "--conversation")),
            ("opencode", ["run"], ("--standalone", "--format", "--agent", "--session", "--model", "--archived", "--title")),
            ("opencode", ["api"], ("--standalone", "--param")),
            ("pi", ["--no-approve", "--no-extensions", "--no-mcp"],
             ("--print", "--mode", "--model", "--thinking", "--session-dir", "--session", "--tools")),
        ):
            bin_path = state.resolve_bin(cli_name)
            with self.subTest(cli=cli_name, args=check_args):
                if not bin_path:
                    self.skipTest(f"{cli_name} not installed")
                res = subprocess.run([bin_path, *check_args, "--help"], capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0, f"{cli_name} {check_args} failed: {res.stderr}")
                for flag in flags:
                    self.assertIn(flag, res.stdout + res.stderr)

