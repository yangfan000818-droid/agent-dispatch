from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from unittest import mock

if __package__:
    from .support import DispatchTestBase, _init_git_repo
else:
    from support import DispatchTestBase, _init_git_repo
from dispatch_lib import agents, cli, notes, state, workspace


class NoteTests(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.project = self.tmp_path / "project"
        self.project.mkdir()
        self._run_init(self.project)
        self.parser = cli.build_parser()
        self.path = state.task_dir_for("t1") / "state.json"

    def command(self, *argv, stdin=b""):
        args = self.parser.parse_args(argv)
        stream = io.TextIOWrapper(io.BytesIO(stdin))
        with redirect_stdout(io.StringIO()) as output, mock.patch("sys.stdin", stream):
            args.func(args)
        return output.getvalue()

    def note(self, *args, subject="h5.response", result="confirmed", source="main_session"):
        flags = ["--source", source, "--result", result, "--summary", "收到回执"]
        if subject is not None:
            flags.extend(["--subject", subject])
        if result != "retracted":
            flags.extend(["--evidence", "HTTP 200"])
        return json.loads(self.command("note", "t1", *flags, *args))

    def status(self):
        return json.loads(self.command("status", "t1"))

    def advance(self, status="completed"):
        task = state.load_state("t1")
        task["rounds"].append(dict(round=len(task["rounds"]) + 1, role="work", status=status,
                                   observation={"audit_complete": True}, outcome=None))
        state.save_state(task)

    def test_round_subject_conflicts_and_append_only_corrections(self):
        self.note(subject="h5.block")
        self.note()
        self.note(subject="h5.storage", result="inconclusive")
        self.note(subject="student.response", result="failed")
        self.assertEqual(self.status()["manual_note"]["status"], "mixed")
        self.note(source="human", result="failed")
        summary = self.status()["manual_note"]
        self.assertEqual((summary["status"], summary["source"], summary["anchor_round"]), ("conflicting", "mixed", 0))
        self.assertEqual(summary["counts"], {"confirmed": 2, "failed": 2, "inconclusive": 1})
        before = state.load_state("t1")["manual_notes"]
        self.advance()
        self.assertEqual(self.status()["manual_note"]["currency"], "prior_round")
        for flags in (["--round", "1"], ["--subject", "student.block"]):
            with self.assertRaisesRegex(SystemExit, "keep the original"):
                self.note("--supersedes", "n5", *flags, subject=None)
        self.note("--supersedes", "n5", subject=None)
        self.note("--supersedes", "n6", result="retracted", subject=None)
        for target in ("n5", "n6", "n7", "n99"):
            with self.assertRaises(SystemExit):
                self.note("--supersedes", target, subject=None)
        self.assertEqual(self.status()["manual_note"]["status"], "mixed")
        self.note(result="failed")
        info = self.status()
        self.assertEqual(info["manual_note"]["counts"], {"failed": 1})
        self.assertEqual([n["currency"] for n in info["manual_notes"][4:]],
                         ["superseded", "superseded", "retracted", "current"])
        self.assertEqual(state.load_state("t1")["manual_notes"][:5], before)
        self.assertEqual(info["manual_notes"][6]["subject"], "h5.response")
        self.assertEqual(info["manual_notes"][6]["anchor_round"], 0)
        self.note("--supersedes", "n8", result="retracted", subject=None)
        self.assertEqual(self.status()["manual_note"]["status"], "retracted")

    def test_replay_precedes_target_and_quota_checks(self):
        flags = ("--idempotency-key", "attempt", "--observed-at", "2026-12-31T10:10:00+08:00")
        self.assertFalse(self.note(*flags)["replayed"])
        self.assertEqual(self.status()["manual_notes"][0]["observed_at"], "2026-12-31T02:10:00Z")
        self.advance()
        with self.assertRaisesRegex(SystemExit, "idempotency_conflict"):
            self.note(*flags)
        self.assertTrue(self.note(*flags, "--round", "0")["replayed"])
        for change in (dict(subject="student.response"), dict(result="failed"), dict(source="human")):
            with self.assertRaisesRegex(SystemExit, "idempotency_conflict"):
                self.note(*flags, "--round", "0", **change)
        for _ in range(49):
            self.note()
        with self.assertRaisesRegex(SystemExit, "limit"):
            self.note()
        for index in range(2, 15):
            self.note("--supersedes", f"n{index}", subject=None)
        retract = ("--supersedes", "n1", "--idempotency-key", "undo")
        self.assertEqual(self.note(*retract, result="retracted", subject=None)["id"], "n64")
        with self.assertRaisesRegex(SystemExit, "limit"):
            self.note("--supersedes", "n15", subject=None)
        with mock.patch.object(state, "save_state", side_effect=AssertionError):
            self.assertTrue(self.note(*retract, result="retracted", subject=None)["replayed"])
            self.assertTrue(self.note(*flags, "--round", "0")["replayed"])

    def test_retry_compares_verbatim_evidence_and_reuses_observed_time(self):
        args = ("--idempotency-key", "response", "--round", "0")
        evidence = ("--evidence", "Cookie: a=sample; HTTP 200")
        observed = "2026-12-31T02:10:00Z"
        self.note(*args, *evidence, "--observed-at", observed)
        with mock.patch.object(state, "utc_now", return_value="2027-01-01T00:00:00Z"):
            self.assertTrue(self.note(*args, *evidence)["replayed"])
        self.assertEqual(self.status()["manual_notes"][0]["observed_at"], observed)
        with self.assertRaisesRegex(SystemExit, "idempotency_conflict"):
            self.note(*args, *evidence, "--observed-at", "2026-12-31T02:10:01Z")
        with self.assertRaisesRegex(SystemExit, "idempotency_conflict"):
            self.note(*args, "--evidence", "Cookie: a=other; HTTP 200")

    def test_legacy_note_and_full_length_text_survive_correction(self):
        self.note("--ref", "private=[REDACTED]", "--summary", "[REDACTED]")
        original, = state.load_state("t1")["manual_notes"]
        summary = "sid=x " + "a" * 194
        evidence = "sid=y " + "b" * 394
        self.note("--supersedes", "n1", "--summary", summary, "--evidence", evidence, subject=None)
        info = self.status()
        self.assertNotIn(notes.MALFORMED, info["warnings"])
        prior, current = info["manual_notes"]
        self.assertEqual(prior["currency"], "superseded")
        self.assertEqual(current["summary"], summary)
        self.assertEqual(current["evidence"][-1], evidence)
        self.assertEqual(state.load_state("t1")["manual_notes"][0], original)

    def test_finished_task_owner_locks_and_retention(self):
        task = state.load_state("t1")
        task.update(main_session_id="owner", updated_at="2000-01-01T00:00:00Z", session_finished_round=0,
                    session_finished_plan=[dict(title="done", status="completed")])
        state.save_state(task, touch_updated_at=False)
        prune = ("prune", "--session", "owner", "--dry-run")
        self.assertEqual(json.loads(self.command(*prune))["pruned_count"], 1)
        with self.assertRaisesRegex(SystemExit, "does not belong"):
            self.note("--session", "other")
        with state.task_lock("t1"), self.assertRaises(state.LockContentionError):
            self.note("--session", "owner")
        with mock.patch.dict(os.environ, AGENT_DISPATCH_DEPTH="1"), self.assertRaisesRegex(SystemExit, "nested"):
            self.note("--session", "owner")
        with state.cwd_lock(self.project), mock.patch.object(workspace, "observe_task", side_effect=AssertionError):
            self.note("--session", "owner", "--observed-at", "1999-12-31T00:00:00Z")
        saved = state.load_state("t1")
        saved.pop("manual_notes")
        self.assertEqual(saved, task)
        self.assertEqual(json.loads(self.command(*prune))["skipped_recent"], ["t1"])
        self.advance("running")
        with self.assertRaisesRegex(SystemExit, "running"):
            self.note("--session", "owner")

    def test_json_note_preserves_verbatim_text_in_state_status_and_report(self):
        body = dict(subject="sk-example", summary="  Cookie: sid=demo; name=sample  ",
                    evidence=["https://host/path?a=demo&b=sample", "Authorization: Bearer example; HTTP 403",
                              "X-Api-Key: sample", "ok ```", "检查?HTTP200", "Set-Cookie: client=demo;"],
                    refs=["token=sample", "http=200"], idempotency_key="retry-example")
        output = self.command("note", "t1", "--source", "human", "--result", "confirmed",
                              "--from-json", "-", stdin=json.dumps(body).encode())
        stored, = state.load_state("t1")["manual_notes"]
        info = self.status()
        report = self.command("report", "t1", "--refresh")
        record, = info["manual_notes"]
        for key in ("subject", "summary", "evidence", "refs"):
            self.assertEqual(stored[key], body[key])
            self.assertEqual(record[key], body[key])
        for text in (body["subject"], body["summary"], *body["evidence"], *body["refs"]):
            self.assertIn(text, report)
        self.assertNotIn(body["idempotency_key"], str(stored) + str(info) + report + output)
        self.assertNotIn("idempotency_key", str(info) + report + output)
        self.assertIn("业务核验", report)
        self.assertIn("````", report)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(record["observed_at"], record["created_at"])

    def test_invalid_input_does_not_write(self):
        before = self.path.read_bytes()
        for bad in (b"[]", b"{", b'{"extra":1}', b'{"evidence":true}', b'{"subject":"duplicate"}',
                    b'{"summary":"first","summary":"second","evidence":["observation"]}',
                    b"\xff", b"x" * (notes.MAX_INPUT_BYTES + 1)):
            with self.subTest(payload=bad[:24]), self.assertRaises(SystemExit):
                self.command("note", "t1", "--subject", "check", "--result", "confirmed", "--source", "human",
                             "--from-json", "-", stdin=bad)
        for flags in (["--round", "-1"], ["--round", "1"], ["--observed-at", "2026-12-31"],
                      ["--ref", "bad"], ["--summary", "a\nb"], ["--summary", "x" * 201],
                      ["--evidence", "x" * 401], ["--evidence", "ok"] * 8):
            with self.subTest(flags=flags), self.assertRaises(SystemExit):
                self.note(*flags)
        with self.assertRaises(SystemExit):
            self.note(result="retracted")
        with self.assertRaises(SystemExit):
            self.note(subject=None)
        self.assertEqual(self.path.read_bytes(), before)
        self.path.write_text('{"state_version":1}')
        with self.assertRaisesRegex(SystemExit, "unsupported"):
            self.note()

    def test_damaged_history_preserves_task_visibility_and_reservation(self):
        self.note()
        task = state.load_state("t1")
        good, = task["manual_notes"]
        task.update(main_session_id="owner", manual_note={"summary": "raw-content"})
        for bad in (None, {}, [None], [good, dict(good, id="n2", subject=[], summary="raw-content")],
                    [dict(good, idempotency_key="raw-content")], [dict(good, anchor_round=True)],
                    [dict(good, created_at="raw-content")], [dict(good, supersedes={})]):
            state.save_state(dict(task, manual_notes=bad))
            self.assertIn("task t1", state.workspace_conflict(self.project, "other"))
            row, = json.loads(self.command("board", "--json", "--all"))["tasks"]
            self.assertTrue(row["manual_notes_malformed"])
            info = self.status()
            self.assertIn(notes.MALFORMED, info["warnings"])
            self.assertNotIn("raw-content", str(info) + str(row) + self.command("report", "t1"))
            if isinstance(bad, list) and len(bad) == 2:
                self.assertEqual(len(info["manual_notes"]), 1)
            with self.assertRaisesRegex(SystemExit, notes.MALFORMED):
                self.note("--session", "owner")

    def test_multi_repository_notes_stay_out_of_agent_prompts(self):
        child = self.project / "child"
        child.mkdir()
        _init_git_repo(child)
        self.assertEqual(self._run_init(self.project, task_id="multi")["state_version"], 3)
        self.command("note", "multi", "--subject", "h5", "--source", "human", "--result", "failed",
                     "--summary", "external-only", "--evidence", "external-evidence")
        self.assertEqual(json.loads(self.command("status", "multi"))["manual_note"]["status"], "failed")
        for role in ("work", "review"):
            with mock.patch.object(agents, "invoke_claude", side_effect=RuntimeError("stop at prompt")) as invoke, \
                    mock.patch.object(state, "resolve_bin", return_value="fake"):
                with self.assertRaises(SystemExit):
                    self.command(role, "multi", "--agent", "claude")
                self.assertNotIn("external-", invoke.call_args.kwargs["prompt"])
