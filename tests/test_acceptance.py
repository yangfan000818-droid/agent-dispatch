from __future__ import annotations

import argparse
import hashlib
from contextlib import redirect_stdout
import io
import json
import os
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
    from support import DispatchTestBase
from dispatch_lib import acceptance, board, reporting, state, workspace, worktree


BUSINESS_CHECK_CASES = [("confirmed",), ("failed",), ("confirmed", "failed")]


def save_business_checks(task_id, *results):
    task = state.load_state(task_id)
    if results:
        task["manual_notes"] = [
            dict(id=f"n{number}", anchor_round=len(task["rounds"]), subject="A", source="main_session",
                 result=result, observed_at="2026-12-31T02:10:00Z", created_at="2026-12-31T02:20:00Z",
                 summary="实测", evidence=["现场核对"], refs=[], supersedes=None, idempotency_key_sha256=None)
            for number, result in enumerate(results, 1)
        ]
    else:
        task.pop("manual_notes", None)
    state.save_state(task, touch_updated_at=False)
    return task.get("manual_notes")


class AcceptanceTestBase(DispatchTestBase):
    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="", CODEX_THREAD_ID="", CODEX_SESSION_ID="")
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.tmp_path / "project"
        self.repo.mkdir()
        self._run_init(self.repo)
        self.directory = state.task_dir_for("t1")

    def add_review(self, checks, verdict="PASS", warnings=None):
        payload = {
            "verdict": verdict,
            "summary": "independent review",
            "dod_checks": checks,
            "findings": [],
            "verification": {"commands_run": ["python3 -m unittest"], "notes": "checked"},
        }
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        artifact = self.directory / "review-r2.json"
        state.write_private_bytes(artifact, data)
        task = state.load_state("t1")
        task["rounds"] = [
            dict(round=1, role="verify", status="completed", outcome="PASS", warnings=[], observation={}),
            dict(round=2, role="review", agent="codex", status="completed", outcome=verdict,
                 schema_valid=True, policy={"readonly": True, "permission_mode": "plan", "sandbox": "read-only"},
                 artifacts={"review": str(artifact)}, review_sha256=hashlib.sha256(data).hexdigest(),
                 warnings=list(warnings or []), observation={}),
        ]
        state.save_state(task)
        return task, artifact

    def finalize(self, **overrides):
        values = dict(task_id="t1", decision="accepted", evidence=["tests passed"], resolve=[],
                      session=None, allow_nested=True)
        values.update(overrides)
        args = argparse.Namespace(**values)
        output = io.StringIO()
        with redirect_stdout(output):
            acceptance.cmd_finalize(args)
        return json.loads(output.getvalue())

    def status(self, refresh=False):
        output = io.StringIO()
        with redirect_stdout(output):
            reporting.cmd_status(argparse.Namespace(task_id="t1", refresh=refresh))
        return json.loads(output.getvalue())

    def report(self, refresh=False):
        output = io.StringIO()
        with redirect_stdout(output):
            reporting.cmd_report(argparse.Namespace(task_id="t1", refresh=refresh))
        return output.getvalue()

    def board(self, *, details=True, width=300):
        return board._render(width, details=details)


class TestFinalize(AcceptanceTestBase):
    def test_records_decision_evidence_resolve_history_and_fingerprint(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "PASS", "evidence": "seen"},
            {"criterion": "C", "status": "UNVERIFIED", "evidence": "manual"},
            {"criterion": "D", "status": "UNVERIFIED", "evidence": "checked"},
        ]
        original_task, artifact = self.add_review(
            checks, warnings=["verdict_advisory: verdict=PASS with 3 UNVERIFIED dod_checks item(s)"])
        artifact_bytes = artifact.read_bytes()
        expected_digest = worktree.observation_digest(workspace.observe_workspace(self.repo))

        result = self.finalize(decision="accepted", evidence=["suite green", "manual check"], resolve=[4, 1])

        self.assertEqual(result["task_id"], "t1")
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(result["evidence"], ["suite green", "manual check"])
        self.assertEqual(result["resolved"], [1, 4])
        self.assertEqual(result["round"], 2)
        self.assertEqual([item["index"] for item in result["unverified"]], [1, 3, 4])
        self.assertEqual(result["observation_sha256"], expected_digest)
        self.assertRegex(result["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        saved = state.load_state("t1")
        self.assertEqual(len(saved["finalizations"]), 1)
        record = saved["finalizations"][0]
        for key, value in result.items():
            if key != "task_id":
                self.assertEqual(record[key], value)
        self.assertEqual(saved["rounds"], original_task["rounds"])
        self.assertEqual(saved["rounds"][1]["policy"], original_task["rounds"][1]["policy"])
        self.assertEqual(saved["rounds"][1]["warnings"], original_task["rounds"][1]["warnings"])
        self.assertEqual(artifact.read_bytes(), artifact_bytes)
        self.assertNotIn("session_finished_round", saved)

        info = self.status()
        self.assertEqual(info["finalizations"], saved["finalizations"])
        finalization = info["finalization"]
        self.assertEqual(finalization["decision"], "accepted")
        self.assertEqual(finalization["evidence"], ["suite green", "manual check"])
        self.assertEqual(finalization["resolved"], [1, 4])
        self.assertEqual(finalization["freshness"], "not_checked")
        self.assertEqual(finalization["unresolved_indices"], [3])
        self.assertEqual(finalization["unresolved"][0]["criterion"], "C")
        self.assertEqual(len(finalization["history"]), 1)
        self.assertIn("verdict_advisory: verdict=PASS with 3 UNVERIFIED dod_checks item(s)", info["warnings"])

        text = self.report()
        self.assertIn("**Finalization**: `accepted` (R2, freshness=not_checked)", text)
        self.assertIn("suite green", text)
        self.assertIn("manual check", text)
        self.assertIn("#3 C", text)
        self.assertIn("## Finalization History", text)
        self.assertIn("Fingerprint", text)

        refreshed = self.status(refresh=True)
        self.assertEqual(refreshed["finalization"]["freshness"], "fresh")

    def test_rejects_empty_evidence_invalid_decision_and_updates_history(self):
        checks = [{"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"}]
        self.add_review(checks)
        for evidence in (None, [], [""], ["   "], ["ok", " "], [1]):
            with self.subTest(evidence=evidence), self.assertRaises(SystemExit):
                self.finalize(evidence=evidence)
        for decision in (None, "pass", "ACCEPTED", "changes-requested"):
            with self.subTest(decision=decision), self.assertRaises(SystemExit):
                self.finalize(decision=decision)
        for resolve in ("1", 1, [True], [1.0], ["1"]):
            with self.subTest(resolve=resolve), self.assertRaises(SystemExit):
                self.finalize(resolve=resolve)
        self.assertEqual(state.load_state("t1").get("finalizations"), None)

        args = argparse.Namespace(task_id="t1", decision="blocked", evidence=["waiting"], allow_nested=True)
        output = io.StringIO()
        with redirect_stdout(output):
            acceptance.cmd_finalize(args)
        self.assertEqual(json.loads(output.getvalue())["resolved"], [])
        self.finalize(decision="changes_requested", evidence=["needs work"])
        task = state.load_state("t1")
        self.assertEqual([item["decision"] for item in task["finalizations"]],
                         ["blocked", "changes_requested"])
        info = self.status()
        self.assertEqual(info["finalization"]["decision"], "changes_requested")
        self.assertEqual(len(info["finalization"]["history"]), 2)
        self.assertEqual([item["freshness"] for item in info["finalization"]["history"]],
                         ["superseded", "not_checked"])

    def test_resolve_rejects_wrong_or_corrupted_review_artifact(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "PASS", "evidence": "seen"},
            {"criterion": "C", "status": "FAIL", "evidence": "broken"},
        ]
        _, artifact = self.add_review(checks, verdict="REQUEST_CHANGES")
        original = artifact.read_bytes()
        for resolve in ([0], [-1], [4], [2], [3], [1, 2]):
            with self.subTest(resolve=resolve), self.assertRaises(SystemExit):
                self.finalize(resolve=resolve)
        for data, fragment in ((None, "review_artifact_missing"), (b"{", "review_artifact_invalid"),
                               (original.replace(b"not run", b"forged"), "review_artifact_changed")):
            if data is None:
                artifact.unlink()
            else:
                artifact.write_bytes(data)
            with self.subTest(data=data), self.assertRaises(SystemExit) as raised:
                self.finalize(resolve=[1])
            self.assertIn(fragment, str(raised.exception))
        artifact.write_bytes(original)
        self.assertEqual(state.load_state("t1").get("finalizations"), None)

        for changes in ({"status": "failed"}, {"schema_valid": False}):
            broken = state.load_state("t1")
            broken["rounds"][1].update(changes)
            state.save_state(broken)
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                self.finalize(resolve=[1])
            restored = state.load_state("t1")
            restored["rounds"][1].update(dict(status="completed", schema_valid=True))
            state.save_state(restored)

        rewritten = state.load_state("t1")
        rewritten["rounds"].append(dict(round=3, role="rework", status="completed", outcome=None, observation={}))
        state.save_state(rewritten)
        with self.assertRaises(SystemExit):
            self.finalize(resolve=[1])
        self.finalize(resolve=[])  # no resolve still works without a current review

    def test_ownership_running_round_and_workspace_locks(self):
        self.add_review([{"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"}])
        task = state.load_state("t1")
        task["main_session_id"] = "owner-session"
        state.save_state(task)
        with self.assertRaisesRegex(SystemExit, "belong"):
            self.finalize()
        with self.assertRaisesRegex(SystemExit, "belong"):
            self.finalize(session="other-session")
        result = self.finalize(session="owner-session")
        self.assertEqual(result["decision"], "accepted")
        self.assertEqual(state.load_state("t1")["main_session_id"], "owner-session")

        running = state.load_state("t1")
        running["rounds"].append(dict(round=3, role="verify", status="running", outcome=None, observation={}))
        state.save_state(running)
        before = state.load_state("t1")
        with self.assertRaisesRegex(SystemExit, "running"):
            self.finalize(session="owner-session")
        self.assertEqual(state.load_state("t1"), before)

        running["rounds"][-1].update(status="completed", outcome="PASS")
        state.save_state(running)
        with state.task_lock("t1"):
            with self.assertRaises(state.LockContentionError):
                self.finalize(session="owner-session")
        with state.cwd_lock(self.repo):
            with self.assertRaises(state.LockContentionError):
                self.finalize(session="owner-session")
        self.assertEqual(len(state.load_state("t1")["finalizations"]), 1)

    def test_workspace_refresh_and_new_round_invalidate_old_finalization(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "UNVERIFIED", "evidence": "manual"},
        ]
        self.add_review(checks)
        self.finalize(resolve=[1])
        self.assertEqual(self.status()["finalization"]["unresolved_indices"], [2])
        self.assertEqual(self.status(refresh=True)["finalization"]["freshness"], "fresh")

        marker = self.repo / "change.txt"
        marker.write_text("one")
        stale = self.status(refresh=True)
        self.assertEqual(stale["finalization"]["freshness"], "stale")
        self.assertEqual(stale["finalization"]["unresolved_indices"], [1, 2])
        self.assertIn("freshness=stale", self.report(refresh=True))
        marker.write_text("two")
        self.assertEqual(self.status(refresh=True)["finalization"]["freshness"], "stale")
        marker.unlink()
        self.assertEqual(self.status(refresh=True)["finalization"]["freshness"], "fresh")

        saved = state.load_state("t1")
        saved["rounds"].append(dict(round=3, role="verify", status="completed", outcome="PASS", observation={}))
        state.save_state(saved)
        info = self.status()
        self.assertEqual(info["finalization"]["freshness"], "stale")
        self.assertEqual(info["finalization"]["round"], 2)
        self.assertEqual(info["finalization"]["resolved"], [])
        self.assertEqual(info["finalization"]["unresolved_indices"], [1, 2])
        self.assertEqual(info["finalization"]["history"][0]["resolved"], [1])
        self.assertIn("freshness=stale", self.report())
        self.assertIn("终审失效", self.board(details=True, width=400))
        self.assertIn("失效 补证1", self.board(details=False, width=300))

        second = self.finalize(decision="changes_requested", evidence=["new round check"], resolve=[2])
        self.assertEqual(second["round"], 3)
        self.assertEqual(second["resolved"], [2])
        info = self.status()
        self.assertEqual(info["finalization"]["decision"], "changes_requested")
        self.assertEqual([item["round"] for item in info["finalization"]["history"]], [2, 3])
        self.assertEqual(info["finalization"]["freshness"], "not_checked")
        self.assertEqual(info["finalization"]["resolved"], [2])
        self.assertEqual(info["finalization"]["unresolved_indices"], [1])

        self.repo.rename(self.tmp_path / "moved")
        missing = self.status(refresh=True)
        self.assertTrue(missing["workspace_missing"])
        self.assertEqual(missing["finalization"]["freshness"], "unknown")
        self.assertEqual(missing["finalization"]["resolved"], [])
        self.assertEqual(missing["finalization"]["unresolved_indices"], [1, 2])

    def test_finalize_rejects_missing_workspace_and_incomplete_fingerprint(self):
        self.add_review([{"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"}])
        with mock.patch.object(worktree, "observation_digest", return_value=None):
            with self.assertRaisesRegex(SystemExit, "fingerprint"):
                self.finalize()
        self.assertIsNone(state.load_state("t1").get("finalizations"))
        self.repo.rename(self.tmp_path / "missing")
        with self.assertRaises(SystemExit):
            self.finalize()
        self.assertIsNone(state.load_state("t1").get("finalizations"))

    def test_v2_task_without_finalizations_and_board_supplemental_evidence(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "PASS", "evidence": "seen"},
            {"criterion": "C", "status": "UNVERIFIED", "evidence": "manual"},
        ]
        self.add_review(checks)
        self.assertEqual(self.status()["finalization"]["history"], [])
        self.assertEqual(self.report().count("Finalization"), 0)
        self.assertNotIn("终审", self.board(details=True))
        self.assertIn("-", self.board(details=False, width=300))

        self.finalize(evidence=["ran suite", "manual review"], resolve=[1])
        with mock.patch.object(workspace, "observe_workspace", side_effect=AssertionError), \
                mock.patch.object(reporting, "_read_review", side_effect=AssertionError), \
                mock.patch.object(state, "acquire_lock", side_effect=AssertionError), \
                mock.patch.object(state, "save_state", side_effect=AssertionError):
            details = self.board(details=True, width=400)
            overview = self.board(details=False, width=300)
        for field in ("终审=accepted", "补证=2", "已解决=1", "未解决=1", "freshness=not_checked",
                      "补证内容=", "ran suite | manual review"):
            self.assertIn(field, details)
        self.assertIn("终审", overview)
        self.assertIn("accepted 补证2", overview)
        self.assertIn("not_checked", self.report())

    def test_default_views_are_metadata_only_and_refresh_confirms_review_artifact(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "UNVERIFIED", "evidence": "manual"},
        ]
        _, artifact = self.add_review(checks)
        original = artifact.read_bytes()
        self.finalize(evidence=["checked A"], resolve=[1])
        with mock.patch.object(reporting, "_read_review", side_effect=AssertionError), \
                mock.patch.object(workspace, "observe_workspace", side_effect=AssertionError), \
                mock.patch.object(state, "acquire_lock", side_effect=AssertionError), \
                mock.patch.object(state, "save_state", side_effect=AssertionError):
            info = self.status()
            text = self.report()
            details = self.board(details=True, width=400)
            self.board(details=False, width=300)
        self.assertEqual(info["finalization"]["resolved"], [1])
        self.assertEqual(info["finalization"]["unresolved_indices"], [2])
        self.assertIn("checked A", text)
        self.assertIn("#2 B", text)
        self.assertIn("已解决=1 未解决=1", details)

        forged = original.replace(b"manual", b"forged")
        for data, warning in ((forged, "review_artifact_changed"),
                              (None, "review_artifact_missing"),
                              (b"{", "review_artifact_invalid")):
            if data is None:
                artifact.unlink()
            else:
                artifact.write_bytes(data)
            info = self.status(refresh=True)
            self.assertIn(f"{warning}: review R2", info["warnings"])
            self.assertEqual(info["finalization"]["resolved"], [])
            self.assertEqual(info["finalization"]["unresolved_indices"], [1, 2])
            self.assertIn(warning, self.report(refresh=True))
        artifact.write_bytes(original)
        info = self.status(refresh=True)
        self.assertEqual(info["finalization"]["resolved"], [1])
        self.assertEqual(info["finalization"]["unresolved_indices"], [2])

        self.repo.rename(self.tmp_path / "moved")
        info = self.status(refresh=True)
        self.assertEqual(info["finalization"]["freshness"], "unknown")
        self.assertEqual(info["finalization"]["resolved"], [])
        self.assertEqual(info["finalization"]["unresolved_indices"], [1, 2])

    def test_changed_legacy_check_cannot_reuse_same_index_resolution(self):
        task, artifact = self.add_review([
            {"criterion": "first check", "status": "UNVERIFIED", "evidence": "not run"},
        ])
        del task["rounds"][-1]["review_sha256"]
        state.save_state(task)
        self.finalize(evidence=["checked first"], resolve=[1])
        self.assertEqual(self.status(refresh=True)["finalization"]["resolved"], [1])
        artifact.write_bytes(artifact.read_bytes().replace(b"first check", b"replacement check"))
        current = self.status(refresh=True)["finalization"]
        self.assertEqual(current["resolved"], [])
        self.assertEqual(current["unresolved_indices"], [1])
        self.assertEqual(current["freshness"], "unknown")
        next_record = self.finalize(decision="blocked", evidence=["needs verification"])
        self.assertEqual(next_record["resolved"], [])
        self.assertEqual(next_record["evidence"], ["needs verification"])

    def test_same_scene_finalizations_accumulate_and_changed_scene_resets(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "a"},
            {"criterion": "B", "status": "UNVERIFIED", "evidence": "b"},
            {"criterion": "C", "status": "UNVERIFIED", "evidence": "c"},
        ]
        self.add_review(checks)
        self.finalize(evidence=["first evidence"], resolve=[1])
        second = self.finalize(evidence=["second evidence"], resolve=[2])
        self.assertEqual(second["evidence"], ["first evidence", "second evidence"])
        self.assertEqual(second["resolved"], [1, 2])
        info = self.status()
        self.assertEqual(info["finalization"]["evidence"], ["first evidence", "second evidence"])
        self.assertEqual(info["finalization"]["resolved"], [1, 2])
        self.assertEqual(info["finalization"]["unresolved_indices"], [3])
        self.assertEqual([item["resolved"] for item in info["finalization"]["history"]], [[1], [1, 2]])

        marker = self.repo / "scene.txt"
        marker.write_text("changed")
        third = self.finalize(evidence=["third evidence"], resolve=[3])
        self.assertEqual(third["evidence"], ["third evidence"])
        self.assertEqual(third["resolved"], [3])
        info = self.status()
        self.assertNotIn("first evidence", info["finalization"]["evidence"])
        self.assertEqual(info["finalization"]["resolved"], [3])
        self.assertEqual(info["finalization"]["unresolved_indices"], [1, 2])
        self.assertEqual(len(info["finalization"]["history"]), 3)
        text = self.report()
        for value in ("first evidence", "second evidence", "third evidence"):
            self.assertIn(value, text)
        self.assertIn("补证=1", self.board(details=True, width=400))
        self.assertIn("补证内容=third evidence", self.board(details=True, width=400))

    def test_evidence_is_redacted(self):
        self.add_review([{"criterion": "token=top-secret-value", "status": "UNVERIFIED",
                          "evidence": "password=hunter2"}])
        result = self.finalize(evidence=["token=top-secret-value", "password=hunter2"])
        redacted = [state.redact_secrets("token=top-secret-value"),
                    state.redact_secrets("password=hunter2")]
        self.assertEqual(result["evidence"], redacted)
        self.assertNotIn("top-secret-value", json.dumps(result))
        info = self.status()
        self.assertEqual(info["finalization"]["evidence"], redacted)
        text = self.report()
        details = self.board(details=True, width=400)
        for output in (text, details):
            self.assertNotIn("top-secret-value", output)
            self.assertNotIn("hunter2", output)
            self.assertIn("[REDACTED]", output)

    def test_board_suppresses_only_resolved_unverified_advisory(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "UNVERIFIED", "evidence": "manual"},
        ]
        advisory = "verdict_advisory: verdict=PASS with 2 UNVERIFIED dod_checks item(s)"
        self.add_review(checks, warnings=[advisory])
        self.assertIn("证据不足", self.board(details=False, width=300))
        self.finalize(evidence=["checked A"], resolve=[1])
        self.assertIn("证据不足", self.board(details=False, width=300))
        self.finalize(evidence=["checked B"], resolve=[2])
        overview = self.board(details=False, width=300)
        details = self.board(details=True, width=400)
        self.assertNotIn("证据不足", overview)
        self.assertIn("复核通过", overview)
        self.assertIn("需关注 0", overview)
        self.assertIn("已解决=2", details)
        self.assertIn("未解决=0", details)
        self.assertIn(advisory, self.status()["warnings"])
        self.assertIn(advisory, self.report())

        for decision, label in (("blocked", "终审受阻"), ("changes_requested", "需修改")):
            self.finalize(decision=decision, evidence=["integration pending"])
            self.assertIn(label, self.board(details=False, width=80))

        review_warnings = state.load_state("t1")
        review_warnings["rounds"][1]["warnings"].append("review_evidence_missing: empty summary")
        state.save_state(review_warnings)
        self.assertIn("证据不足", self.board(details=False, width=300))
        self.assertIn("证据不足", self.board(details=True, width=400))

    def test_finalize_without_resolve_allows_corrupt_review_without_claiming_items(self):
        _, artifact = self.add_review(
            [{"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"}])
        artifact.unlink()
        result = self.finalize(evidence=["blocked pending review repair"], resolve=[])
        self.assertIsNone(result["unverified"])
        info = self.status()
        self.assertIsNone(info["finalization"]["unresolved"])
        self.assertIn("Unresolved UNVERIFIED**: unavailable", self.report())
        details = self.board(details=True, width=400)
        self.assertIn("未解决=?", details)

    def test_manual_notes_do_not_affect_finalize_gates_or_unresolved(self):
        checks = [
            {"criterion": "A", "status": "UNVERIFIED", "evidence": "not run"},
            {"criterion": "B", "status": "PASS", "evidence": "seen"},
            {"criterion": "C", "status": "UNVERIFIED", "evidence": "manual"},
        ]
        self.add_review(checks)

        def rejected():
            with mock.patch.object(worktree, "observation_digest", return_value=None), \
                    self.assertRaisesRegex(SystemExit, "fingerprint") as raised:
                self.finalize()
            return str(raised.exception)

        before = rejected()
        self.assertEqual(self.status(refresh=True)["finalization"]["unresolved_indices"], [1, 3])
        baseline = state.load_state("t1")
        for results in BUSINESS_CHECK_CASES:
            with self.subTest(results=results):
                # Repeated finalizations on the same fingerprint inherit earlier evidence.
                state.save_state(baseline, touch_updated_at=False)
                notes = save_business_checks("t1", *results)
                self.assertEqual(rejected(), before)
                decision = self.finalize()
                self.assertEqual(decision["resolved"], [])
                self.assertEqual(decision["evidence"], ["tests passed"])
                saved = self.status(refresh=True)["finalization"]
                self.assertEqual(saved["unresolved_indices"], [1, 3])
                self.assertEqual(saved["evidence"], ["tests passed"])
                self.assertEqual(state.load_state("t1")["manual_notes"], notes)
        result = self.finalize(resolve=[1])
        self.assertEqual(result["resolved"], [1])
        refreshed = self.status(refresh=True)["finalization"]
        self.assertEqual(refreshed["freshness"], "fresh")
        self.assertEqual(refreshed["unresolved_indices"], [3])
