from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import io
import json
import os
from unittest import mock

if __package__:
    from .fixtures_protocol import ERROR, MESSAGE, SAMPLES
    from .support import DispatchTestBase
else:
    from fixtures_protocol import ERROR, MESSAGE, SAMPLES
    from support import DispatchTestBase
from dispatch_lib import agents, diagnostics, process, state


def _line(event) -> bytes:
    if isinstance(event, bytes):
        return event if event.endswith(b"\n") else event + b"\n"
    if isinstance(event, str):
        return (event if event.endswith("\n") else event + "\n").encode("utf-8")
    return (json.dumps(event) + "\n").encode("utf-8")


class TestDiagnostics(DispatchTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.counter = 0

    def diagnose(self, events=None, *, agent="claude", role="work", error_kind="timeout",
                 status=None, stdout=None, stderr=None, timeout=900, **extra):
        self.counter += 1
        stdout_path = self.tmp_path / f"r{self.counter}.stdout"
        stderr_path = self.tmp_path / f"r{self.counter}.stderr"
        if events is not None:
            stdout = b"".join(_line(event) for event in events)
        if stdout is not None:
            stdout_path.write_bytes(stdout if isinstance(stdout, bytes) else stdout.encode())
        if stderr is not None:
            stderr_path.write_bytes(stderr if isinstance(stderr, bytes) else stderr.encode())
        record = {
            "agent": agent,
            "role": role,
            "status": status or ("timeout" if error_kind == "timeout" else "failed"),
            "error_kind": error_kind,
            "artifacts": {"stdout": str(stdout_path), "stderr": str(stderr_path)},
            "result_preview": "",
            "stderr_preview": "",
        }
        record.update(extra)
        return diagnostics.diagnose_failure(record, timeout)

    def test_upstream_429_and_5xx_signals_by_agent(self) -> None:
        cases = [
            ("claude", {"type": "system", "subtype": "api_retry", "error_status": 429}, "upstream_429"),
            ("claude", {"type": "system", "subtype": "api_retry", "status_code": 529}, "upstream_5xx"),
            ("claude", {"type": "result", "subtype": "error_during_execution", "is_error": True,
                        "result": 'API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}'},
             "upstream_5xx"),
            ("claude", {"type": "result", "is_error": True,
                        "result": "API Error: 429 Too Many Requests"}, "upstream_429"),
            ("claude", {"type": "result", "is_error": True,
                        "result": "API Error: QwenWork: Error in upstream response (502: you can retry your request)"},
             "upstream_5xx"),
            ("codex", {"type": "error", "message": "unexpected status 429 Too Many Requests"}, "upstream_429"),
            ("codex", {"type": "turn.failed", "error": {"message": "HTTP 503 Service Unavailable"}},
             "upstream_5xx"),
            ("agy", {"event": "error", "message": "HTTP 429 rate limited"}, "upstream_429"),
            ("codex", {"type": "error", "statusCode": 429}, "upstream_429"),
            ("codex", {"type": "turn.failed", "error": {"data": {"httpStatusCode": "503"}}}, "upstream_5xx"),
            ("opencode", {"type": "retry", "part": {"error": {"data": {"statusCode": 429}}}}, "upstream_429"),
            ("opencode", {"type": "error", "part": {"httpStatusCode": 502}}, "upstream_5xx"),
            ("opencode", {"type": "error", "statusCode": 429, "part": {"statusCode": 502}}, "upstream_429"),
            ("opencode", {"type": "retry", "error": {"status": 429}}, "upstream_429"),
            ("opencode", {"type": "error", "error": {"status": 502}}, "upstream_5xx"),
            ("agy", {"event": "result", "result": {"status": "ERROR", "error": "overloaded_error 529"}},
             "upstream_5xx"),
            ("pi", {"type": "error", "message": "429 Too Many Requests"}, "upstream_429"),
            ("pi", {"type": "auto_retry_end", "success": False, "finalError": "provider overloaded (529)"},
             "upstream_5xx"),
            ("pi", {"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                                       "errorMessage": "rate_limit_error"}}, "upstream_429"),
        ]
        for agent, event, expected in cases:
            with self.subTest(agent=agent, event=event):
                preset = "process" if event.get("type") == "result" or event.get("event") == "result" else "timeout"
                result = self.diagnose([event], agent=agent, error_kind=preset)
                self.assertEqual(result["kind"], expected)
                self.assertIn("backoff", result["advice"])
                self.assertIn("--agent", result["advice"])
                self.assertIn("write operations", result["advice"])

    def test_tool_output_http_numbers_are_ignored(self) -> None:
        claude_events = [
            {"type": "system", "subtype": "init", "session_id": "s"},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "bash", "input": {"command": "echo HTTP 429 API Error: 500"}},
            ]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "content": "HTTP 429 Too Many Requests; API Error: 500"},
            ]}},
        ]
        result = self.diagnose(claude_events, agent="claude", error_kind="timeout")
        self.assertEqual(result["kind"], "timeout_progress")

        claude_error = self.diagnose([
            {"type": "result", "is_error": True,
             "result": "Command output included HTTP 429 and API Error: 500"},
        ], agent="claude", error_kind="process")
        self.assertEqual(claude_error["kind"], "process_failure")

        codex = self.diagnose([
            {"type": "item.completed", "item": {
                "type": "command_execution", "command": "curl", "aggregated_output": "HTTP 429 Too Many Requests"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "API Error: 500"}},
        ], agent="codex", error_kind="process")
        self.assertEqual(codex["kind"], "process_failure")

        agy = self.diagnose([
            {"event": "init", "conversation_id": "s"},
            {"event": "step_update", "step_update": {"tool_info": {"error": {"message": "HTTP 429"}}}},
            {"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": "HTTP 429"}},
        ], agent="agy", error_kind="process")
        self.assertEqual(agy["kind"], "process_failure")

        pi = self.diagnose([
            {"type": "session", "id": "s"},
            {"type": "tool_execution_end", "toolName": "bash", "result": "HTTP 429 Too Many Requests"},
            {"type": "message_end", "message": {"role": "toolResult", "errorMessage": "rate_limit_error 429"}},
        ], agent="pi", error_kind="process")
        self.assertEqual(pi["kind"], "process_failure")

    def test_timeout_progress_and_no_progress_all_agents(self) -> None:
        init_events = {
            "claude": {"type": "system", "subtype": "init", "session_id": "s"},
            "codex": {"type": "thread.started", "thread_id": "s"},
            "agy": {"event": "init", "conversation_id": "s"},
            "pi": {"type": "session", "id": "s"},
            "opencode": {"type": "step_start", "sessionID": "ses_1"},
        }
        noise = [
            {"type": "system", "subtype": "heartbeat"},
            {"type": "heartbeat", "message": "tick"},
            {"type": "turn.started"},
            {"type": "agent_start"},
            {"event": "step_update", "step_update": {"step_type": "heartbeat", "text_delta": "tick"}},
            "plain normal output line",
            "{truncated",
            b"\xff\xfe invalid utf8",
        ]
        for agent in agents.AGENT_NAMES:
            with self.subTest(agent=agent, case="progress"):
                progress = self.diagnose(stdout=SAMPLES[agent]["missing_terminal"], agent=agent)
                self.assertEqual(progress["kind"], "timeout_progress")
                self.assertIn("visible progress", progress["advice"])
                self.assertIn("--timeout", progress["advice"])
                self.assertIn("900s", progress["advice"])

            with self.subTest(agent=agent, case="review_scope"):
                review = self.diagnose(stdout=SAMPLES[agent]["missing_terminal"], agent=agent,
                                       role="review", timeout=120)
                self.assertEqual(review["kind"], "timeout_progress")
                self.assertIn("review scope", review["advice"])
                self.assertIn("120s", review["advice"])

            with self.subTest(agent=agent, case="no_progress"):
                no_progress = self.diagnose([init_events[agent], *noise], agent=agent)
                self.assertEqual(no_progress["kind"], "timeout_no_progress")
                self.assertIn("no visible progress", no_progress["advice"])
                self.assertIn("process is stuck", no_progress["advice"])
                self.assertIn("--fresh", no_progress["advice"])
                self.assertIn("--agent", no_progress["advice"])

    def test_retry_signals_cleared_only_by_later_progress_or_success(self) -> None:
        retry = {"type": "system", "subtype": "api_retry", "error_status": 429}
        progress = {"type": "assistant", "message": {"content": [{"type": "text", "text": "working"}]}}
        recovered = self.diagnose([retry, progress], agent="claude", error_kind="timeout")
        self.assertEqual(recovered["kind"], "timeout_progress")

        after_success = self.diagnose([
            retry, progress,
            {"type": "result", "subtype": "success", "is_error": False, "result": "done"},
        ], agent="claude", error_kind="process")
        self.assertEqual(after_success["kind"], "process_failure")

        late_retry = self.diagnose([progress, retry], agent="claude", error_kind="timeout")
        self.assertEqual(late_retry["kind"], "upstream_429")

        pi_recovered = self.diagnose([
            {"type": "auto_retry_start", "errorMessage": "429 Too Many Requests"},
            SAMPLES["pi"]["missing_terminal"].split(b"\n")[1],
        ], agent="pi", error_kind="timeout")
        self.assertEqual(pi_recovered["kind"], "timeout_progress")

    def test_process_protocol_interrupted_and_preview_fallbacks(self) -> None:
        protocol = self.diagnose(stdout=SAMPLES["claude"]["truncated"], agent="claude", error_kind="protocol")
        self.assertEqual(protocol["kind"], "protocol_failure")
        self.assertIn("stderr", protocol["advice"])
        self.assertIn("--fresh", protocol["advice"])
        self.assertIn("write operations", protocol["advice"])

        review_protocol = self.diagnose(agent="claude", role="review", error_kind="schema")
        self.assertEqual(review_protocol["kind"], "protocol_failure")
        self.assertIn("review scope", review_protocol["advice"])

        process_failure = self.diagnose(agent="codex", error_kind="process")
        self.assertEqual(process_failure["kind"], "process_failure")
        self.assertIn("process error", process_failure["advice"])
        self.assertIn("--agent", process_failure["advice"])

        interrupted = self.diagnose(agent="claude", error_kind="interrupted")
        self.assertEqual(interrupted["kind"], "interrupted")
        self.assertIn("interrupted", interrupted["advice"])

        for error_kind in ("timeout", "process", "protocol"):
            with self.subTest(error_kind=error_kind):
                advice = self.diagnose(agent="claude", role="work", error_kind=error_kind)["advice"]
                self.assertNotIn("resume", advice.lower())
                self.assertIn("rework --fresh", advice)

        stderr_fallback = self.diagnose(
            agent="claude", error_kind="timeout", stderr_preview="API Error: 503 Service Unavailable",
        )
        self.assertEqual(stderr_fallback["kind"], "upstream_5xx")

        result_fallback = self.diagnose(
            agent="claude", error_kind="process",
            result_preview="API Error: 429 Too Many Requests",
        )
        self.assertEqual(result_fallback["kind"], "upstream_429")

        ignored_preview = self.diagnose(
            agent="claude", error_kind="timeout", stdout="",
            result_preview="tool output said HTTP 429",
        )
        self.assertNotIn("upstream", ignored_preview["kind"])
        self.assertEqual(ignored_preview["kind"], "timeout_progress")

    def test_missing_malformed_logs_and_bounded_scanning(self) -> None:
        missing = self.tmp_path / "missing"
        directory = self.tmp_path / "dir"
        directory.mkdir()
        target = self.tmp_path / "target"
        target.write_text("API Error: 429 Too Many Requests\n")
        link = self.tmp_path / "link"
        link.symlink_to(target)
        record = {
            "agent": "claude", "role": "work", "status": "timeout", "error_kind": "timeout",
            "artifacts": {"stdout": str(missing), "stderr": str(directory)},
            "result_preview": "", "stderr_preview": "RAW-SECRET-MARKER",
        }
        before = json.loads(json.dumps(record))
        result = diagnostics.diagnose_failure(record, 45)
        self.assertEqual(record, before)
        self.assertEqual(result["kind"], "timeout_no_progress")
        self.assertIn("45s", result["advice"])
        self.assertNotIn("RAW-SECRET-MARKER", json.dumps(result))

        linked = self.diagnose(agent="claude", error_kind="timeout", stdout=None, artifacts={
            "stdout": str(link), "stderr": str(missing),
        })
        self.assertEqual(linked["kind"], "timeout_no_progress")
        malformed = self.diagnose([
            "RAW-SECRET-MARKER {", b"\xff\xfe", "[]", {"type": "result", "is_error": True,
                                                       "result": "raw RAW-SECRET-MARKER"},
        ], agent="claude", error_kind="timeout")
        self.assertNotIn("RAW-SECRET-MARKER", json.dumps(malformed))

        with mock.patch.object(diagnostics, "MAX_SCAN_BYTES", 512):
            tail_progress = self.diagnose(
                [
                    {"type": "system", "subtype": "init", "session_id": "s"},
                    {"type": "heartbeat"},
                    b"x" * 4096,
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "tail work"}]}},
                ],
                agent="claude", error_kind="timeout",
            )
            self.assertEqual(tail_progress["kind"], "timeout_progress")

            head_progress = self.diagnose(
                [
                    {"type": "assistant", "message": {"content": [{"type": "text", "text": "head work"}]}},
                    *[{"type": "heartbeat"} for _ in range(80)],
                ],
                agent="claude", error_kind="timeout",
            )
            self.assertEqual(head_progress["kind"], "timeout_progress")

    def test_bounded_log_reader_skips_links_and_oversized_lines(self) -> None:
        self.assertEqual(list(process.iter_log_lines(self.tmp_path / "missing")), [])
        directory = self.tmp_path / "dir"
        directory.mkdir()
        self.assertEqual(list(process.iter_log_lines(directory)), [])
        log = self.tmp_path / "log"
        log.write_bytes(b"head\n" + b"y" * 100 + b"\ntail\n")
        link = self.tmp_path / "link"
        link.symlink_to(log)
        self.assertEqual(list(process.iter_log_lines(link)), [])
        self.assertEqual(list(process.iter_log_lines(log, max_bytes=1024, max_line_bytes=64)),
                         [b"head", b"tail"])
        self.assertEqual(list(process.iter_log_lines(None)), [])
        bounded = list(process.iter_log_lines(log, max_bytes=16, max_line_bytes=64))
        self.assertIn(b"head", bounded)
        self.assertIn(b"tail", bounded)

    def test_auto_mode_diagnosis_uses_only_deduped_safe_metadata(self) -> None:
        secret_input = {"command": "private-command /private/path", "path": "/private/path"}
        denials = [
            {"tool_name": "Bash", "tool_use_id": f"wrong-{index}", "tool_input": secret_input,
             "auto_mode_unchecked": marker}
            for index, marker in enumerate((True, 1, "allowed", "NO_VERDICT", " no_verdict", None))
        ]
        denials.extend(
            {"tool_name": "Read", "tool_use_id": f"read-{index}", "tool_input": secret_input}
            for index in range(4)
        )
        for duplicate in range(2):
            denials.extend(
                {"tool_name": "Bash", "tool_use_id": f"bash-{index}", "tool_input": secret_input,
                 "auto_mode_unchecked": "no_verdict"}
                for index in range(4)
            )
        self.assertEqual(len(denials), 18)
        record = {
            "agent": "claude", "role": "work", "status": "failed", "exit_code": 1, "error_kind": "process",
            "diagnosis": {"kind": "process_failure"},
            "permission_denials": denials,
            "artifacts": {"stdout": str(self.tmp_path / "missing"), "stderr": str(self.tmp_path / "missing")},
        }
        before = json.loads(json.dumps(record))
        with mock.patch.object(process, "iter_log_lines", side_effect=AssertionError), \
                mock.patch.object(diagnostics, "_log_lines", side_effect=AssertionError):
            result = diagnostics.auto_mode_diagnosis(record)
        self.assertEqual(result, {"kind": "auto_mode_unchecked", "blocked_tool_count": 4,
                                  "blocked_tools": {"Bash": 4}})
        self.assertNotIn("advice", result)
        self.assertEqual(record, before)
        self.assertNotIn("private", json.dumps(result))

        mixed = dict(record, permission_denials=[
            {"tool_name": "Bash", "tool_use_id": "b1", "tool_input": secret_input,
             "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "Read", "tool_use_id": "r1", "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "/private/secret-tool", "tool_use_id": "x1", "tool_input": secret_input,
             "auto_mode_unchecked": "no_verdict"},
            {"tool_name": "Bash", "tool_use_id": "b1", "auto_mode_unchecked": "no_verdict"},
        ])
        mixed_result = diagnostics.auto_mode_diagnosis(mixed)
        self.assertEqual(mixed_result, {"kind": "auto_mode_unchecked", "blocked_tool_count": 3,
                                        "blocked_tools": {"Bash": 1, "Read": 1, "other": 1}})
        self.assertNotIn("/private", json.dumps(mixed_result))

        self.assertEqual(diagnostics.auto_mode_diagnosis(dict(
            record, permission_denials=[{"tool_name": "Bash", "tool_use_id": "b1",
                                         "auto_mode_unchecked": "no_verdict"},
                                        {"tool_name": "Bash", "tool_use_id": "b1",
                                         "auto_mode_unchecked": "no_verdict"}],
        )), {"kind": "auto_mode_unchecked", "blocked_tool_count": 1, "blocked_tools": {"Bash": 1}})

    def test_auto_mode_diagnosis_ignores_other_failures_and_success(self) -> None:
        marker = [{"tool_name": "Bash", "tool_use_id": "b1", "auto_mode_unchecked": "no_verdict"}]
        base = {"agent": "claude", "role": "work", "status": "failed", "exit_code": 1,
                "error_kind": "process", "diagnosis": {"kind": "process_failure"},
                "permission_denials": marker}
        self.assertEqual(diagnostics.auto_mode_diagnosis(base)["kind"], "auto_mode_unchecked")
        for override in (
            {"agent": "codex"},
            {"status": "completed"},
            {"status": "timeout"},
            {"status": "interrupted"},
            {"error_kind": "timeout"},
            {"error_kind": "interrupted"},
            {"error_kind": "protocol"},
            {"error_kind": "schema"},
            {"timed_out": True},
            {"interrupted": True},
            {"diagnosis": {"kind": "upstream_429"}},
            {"diagnosis": {"kind": "upstream_5xx"}},
            {"diagnosis": {"kind": "timeout_progress"}},
            {"diagnosis": {"kind": "timeout_no_progress"}},
            {"diagnosis": {"kind": "protocol_failure"}},
            {"diagnosis": {"kind": "interrupted"}},
        ):
            with self.subTest(override=override):
                self.assertIsNone(diagnostics.auto_mode_diagnosis(dict(base, **override)))
        ordinary = dict(base, permission_denials=[
            {"tool_name": "Bash", "tool_use_id": "b1", "tool_input": {"command": "exit 1"}},
            {"tool_name": "Read", "tool_use_id": "r1", "auto_mode_unchecked": "denied"},
        ])
        self.assertIsNone(diagnostics.auto_mode_diagnosis(ordinary))
        self.assertIsNone(diagnostics.auto_mode_diagnosis(dict(
            ordinary, result_preview="403 Forbidden missing tool_result bash exited 1 [auto_mode_unchecked]",
            warnings=["auto mode [auto_mode_unchecked]"],
        )))
        self.assertIsNone(diagnostics.auto_mode_diagnosis(dict(
            base, permission_denials=[], status="completed",
        )))

    def test_diagnose_failure_auto_mode_metadata_terminal_code_and_priorities(self) -> None:
        secret = "private-command /private/path"
        denials = [
            {"tool_name": "Bash", "tool_use_id": f"bash-{index}", "tool_input": {"command": secret},
             "auto_mode_unchecked": "no_verdict"}
            for index in range(4)
        ] + [
            {"tool_name": "Read", "tool_use_id": f"read-{index}", "tool_input": {"path": "/private/path"}}
            for index in range(14)
        ]
        metadata = self.diagnose(agent="claude", error_kind="process", permission_denials=denials)
        self.assertEqual(metadata["kind"], "auto_mode_unchecked")
        self.assertEqual(metadata["blocked_tool_count"], 4)
        self.assertEqual(metadata["blocked_tools"], {"Bash": 4})
        self.assertIn("auto mode", metadata["advice"])
        self.assertIn("--fresh", metadata["advice"])
        self.assertNotIn("private", json.dumps(metadata))

        auto_event = {
            "type": "result", "subtype": "success", "is_error": True,
            "errors": [f"Auto mode could not decide for Bash (4 calls): {secret} [auto_mode_unchecked]"],
            "result": "partial body", "permission_denials": denials,
        }
        code_only = self.diagnose([auto_event], agent="claude", error_kind="process")
        self.assertEqual(code_only["kind"], "auto_mode_unchecked")
        self.assertEqual(code_only["blocked_tool_count"], 4)
        self.assertEqual(code_only["blocked_tools"], {"Bash": 4})
        self.assertIn("advice", code_only)
        self.assertNotIn("private", json.dumps(code_only))

        no_metadata_event = {**auto_event, "permission_denials": []}
        no_counts = self.diagnose([no_metadata_event], agent="claude", error_kind="process")
        self.assertEqual(no_counts["kind"], "auto_mode_unchecked")
        self.assertNotIn("blocked_tool_count", no_counts)
        self.assertNotIn("blocked_tools", no_counts)

        # Only the terminal result error code counts, never prose or non-terminal events.
        for events in (
            [{"type": "assistant", "message": {"content": [{"type": "text", "text": "[auto_mode_unchecked]"}]}},
             {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "failed"}],
            [{"type": "result", "subtype": "error_during_execution", "is_error": True,
              "errors": ["missing tool_result [missing_tool_result]"]}],
            [{"type": "result", "subtype": "error_during_execution", "is_error": True,
              "errors": ["HTTP 403 Forbidden"], "result": "bash exited with code 1"}],
            [{"type": "result", "subtype": "success", "is_error": False,
              "errors": ["[auto_mode_unchecked]"], "result": "done"}],
        ):
            with self.subTest(events=events):
                self.assertEqual(self.diagnose(events, agent="claude", error_kind="process")["kind"],
                                 "process_failure")

        # Higher-priority classifications still win over auto-mode metadata.
        self.assertEqual(self.diagnose(
            [{"type": "result", "is_error": True, "result": "API Error: 429 Too Many Requests"}],
            agent="claude", error_kind="process", permission_denials=denials)["kind"], "upstream_429")
        for status, kind in ((429, "upstream_429"), (503, "upstream_5xx")):
            event = dict(auto_event, errors=[f"API Error: {status}", "[auto_mode_unchecked]"])
            self.assertEqual(self.diagnose([event], agent="claude", error_kind="process",
                                           permission_denials=denials)["kind"], kind)
        self.assertEqual(self.diagnose(
            [{"type": "result", "subtype": "error_during_execution", "is_error": True,
              "result": "API Error: 503 Service Unavailable"}],
            agent="claude", error_kind="process", permission_denials=denials)["kind"], "upstream_5xx")
        self.assertEqual(self.diagnose(
            [auto_event], agent="claude", error_kind="timeout", permission_denials=denials)["kind"],
            "timeout_no_progress")
        self.assertEqual(self.diagnose(
            [auto_event], agent="claude", error_kind="interrupted", permission_denials=denials)["kind"],
            "interrupted")
        self.assertEqual(self.diagnose(
            [auto_event], agent="claude", error_kind="protocol", permission_denials=denials)["kind"],
            "protocol_failure")
        self.assertEqual(self.diagnose(
            [auto_event], agent="codex", error_kind="process", permission_denials=denials)["kind"],
            "process_failure")


class TestRoundLogs(DispatchTestBase):
    def test_activity_and_errors_across_agent_protocols(self):
        log = self.tmp_path / "work-r1.stdout"
        for agent, samples in SAMPLES.items():
            with self.subTest(agent=agent):
                record = dict(round=1, role="work", agent=agent)
                log.write_bytes(samples["success"] + b"{incomplete")
                result = diagnostics.summarize_round_log(self.tmp_path, record, tail=2)
                self.assertEqual(result["mode"], "events")
                text, done = result["lines"]
                self.assertEqual(text, f"[text] {MESSAGE}")
                self.assertTrue(done.startswith("[done] "), done)
                log.write_bytes(samples["error"])
                result = diagnostics.summarize_round_log(self.tmp_path, record)
                self.assertEqual(result["lines"], [f"[error] {ERROR}"])

    def test_activity_tail_filters_noise_and_redacts_before_truncation(self):
        record = dict(round=2, role="review", agent="claude")
        events = [
            {"type": "system", "subtype": "api_retry", "error_status": 429},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Read", "input": {"path": "private"}},
                {"type": "text", "text": "checking\n  files\t token=" + "x" * 200},
                {"type": "text", "text": "y" * 200},
            ]}},
            {"type": "user", "message": {"content": "private"}},
        ]
        (self.tmp_path / "review-r2.stdout").write_bytes(b"".join(map(_line, events)))
        result = diagnostics.summarize_round_log(self.tmp_path, record)
        self.assertEqual(result["lines"], ["[retry] 429", "[tool] Read", "[text] checking files token=[REDACTED]",
                                           "[text] " + "y" * 153])
        self.assertEqual(diagnostics.summarize_round_log(self.tmp_path, record, tail=2)["lines"],
                         result["lines"][-2:])

    def test_raw_verify_and_unrecognized_activity_use_nonempty_text_tail(self):
        event = _line({"type": "error", "message": "failure"}).decode().strip()
        for role, name, raw, last in (
            ("verify", "verify-r1-c2.stderr", False, event),
            ("work", "work-r1.stdout", True, event),
            ("rework", "rework-r1.stderr", False, "not json"),
            ("review", "review-r1.stdout", False, '{"type":"heartbeat"}'),
        ):
            with self.subTest(role=role):
                record = dict(role=role, round=1, agent="claude")
                log = self.tmp_path / name
                log.write_text("ignored\n" + "x" * 200 + "\n\ntoken=private\n  \n" + last + "\n\n")
                result = diagnostics.summarize_round_log(self.tmp_path, record, tail=3, raw=raw)
                self.assertEqual(result, dict(path=str(log), mode="raw",
                                              lines=["x" * 160, "token=[REDACTED]", last]))

    def test_latest_verify_log_skips_links_and_unrelated_files(self):
        record = dict(round=1, role="verify")
        target = self.tmp_path / "verify-r10-c1.stdout"
        target.write_text("unrelated round")
        (self.tmp_path / "verify-r1-c3.stdout").symlink_to(target)
        (self.tmp_path / "verify-r1-c3.stderr").mkdir()
        with mock.patch.object(process, "read_log_tail", side_effect=AssertionError):
            self.assertEqual(diagnostics.summarize_round_log(self.tmp_path, record),
                             dict(path=None, mode="empty", lines=[]))
        old = self.tmp_path / "verify-r1-c1.stdout"
        old.write_text("old")
        os.utime(old, (1, 1))
        latest = self.tmp_path / "verify-r1-c2.stderr"
        latest.write_text("recent")
        self.assertEqual(diagnostics.summarize_round_log(self.tmp_path, record),
                         dict(path=str(latest), mode="raw", lines=["recent"]))

    def test_large_log_reads_only_a_bounded_suffix(self):
        log = self.tmp_path / "work-r1.stdout"
        with log.open("wb") as stream:
            stream.write(_line({"type": "error", "message": "old"}))
            stream.seek(50 * 1024 * 1024)
            stream.write(b"\n" + _line({"type": "error", "message": "recent"}))
        with mock.patch.object(os, "pread", wraps=os.pread) as read:
            result = diagnostics.summarize_round_log(self.tmp_path, dict(round=1, role="work", agent="codex"))
        self.assertEqual(result["lines"], ["[error] recent"])
        self.assertTrue(read.called)
        self.assertLessEqual(sum(call.args[1] for call in read.call_args_list), 256 * 1024)
        for call in read.call_args_list:
            self.assertGreaterEqual(call.args[2], log.stat().st_size - 256 * 1024)

    def test_auto_mode_error_line_is_precise_without_leaking(self):
        record = dict(round=1, role="work", agent="claude")
        secret = "private-command /private/path token=secret-value"
        event = {
            "type": "result", "subtype": "success", "is_error": True,
            "errors": [f"Auto mode could not decide Bash (4 calls): {secret} [auto_mode_unchecked]"],
            "result": secret,
            "permission_denials": [{"tool_name": "Bash", "tool_use_id": "b1",
                                    "tool_input": {"command": secret},
                                    "auto_mode_unchecked": "no_verdict"}],
        }
        log = self.tmp_path / "work-r1.stdout"
        log.write_bytes(_line(event))
        result = diagnostics.summarize_round_log(self.tmp_path, record)
        self.assertEqual(result["lines"], ["[error] auto_mode_unchecked"])
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("secret-value", json.dumps(result))

        repo = self.tmp_path / "project"
        repo.mkdir()
        self._run_init(repo)
        task = state.load_state("t1")
        task["rounds"] = [dict(round=1, role="work", agent="claude", status="failed", outcome="ERROR",
                               observation={})]
        state.save_state(task)
        folder = state.task_dir_for("t1")
        (folder / "work-r1.stdout").write_bytes(_line(event))
        with redirect_stdout(io.StringIO()) as output:
            diagnostics.cmd_logs(argparse.Namespace(task_id="t1", tail=5))
        lines = output.getvalue().splitlines()
        self.assertIn("agent=claude", lines[0])
        self.assertEqual(lines[1], "[error] auto_mode_unchecked")
        self.assertNotIn("private", output.getvalue())
        self.assertNotIn("secret-value", output.getvalue())

    def test_cmd_logs_selects_round_and_never_locks_or_writes(self):
        repo = self.tmp_path / "project"
        repo.mkdir()
        self._run_init(repo)
        task = state.load_state("t1")
        task["rounds"] = [
            dict(round=1, role="work", agent="claude", status="completed", outcome=None, observation={}),
            dict(round=2, role="verify", status="completed", outcome="PASS", observation={}),
            dict(round=3, role="review", agent="codex", status="running", outcome=None, observation={}),
        ]
        state.save_state(task)
        folder = state.task_dir_for("t1")
        (folder / "work-r1.stdout").write_bytes(SAMPLES["claude"]["success"])
        (folder / "review-r3.stdout").write_bytes(SAMPLES["codex"]["error"])

        def snapshot():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir() if p.is_file()}

        def query(**options):
            with redirect_stdout(io.StringIO()) as output:
                diagnostics.cmd_logs(argparse.Namespace(task_id="t1", **options))
            return output.getvalue().splitlines()

        before = snapshot()
        with mock.patch.object(state, "acquire_lock", side_effect=AssertionError), \
                mock.patch.object(state, "save_state", side_effect=AssertionError):
            header, line = query()
            for field in ("task_id=t1", "round=3", "role=review", "agent=codex", "mode=events",
                          "source=review-r3.stdout"):
                self.assertIn(field, header)
            self.assertEqual(line, f"[error] {ERROR}")
            header, line = query(round=1, tail=1, raw=True)
            self.assertIn("mode=raw", header)
            self.assertIn('"type": "result"', line)
            self.assertEqual(query(round=2)[-1], "No logs found.")
            with self.assertRaisesRegex(SystemExit, "Round 4"):
                query(round=4)
            with self.assertRaisesRegex(SystemExit, "--tail"):
                query(tail=0)
            with self.assertRaisesRegex(SystemExit, "Invalid task_id"):
                diagnostics.cmd_logs(argparse.Namespace(task_id="../t1"))
        self.assertEqual(snapshot(), before)
