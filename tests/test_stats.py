from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from unittest import mock

if __package__:
    from .support import DispatchTestBase
else:
    from support import DispatchTestBase

from dispatch_lib import acceptance, cli, lifecycle, progress, state, stats, workspace


class TestStats(DispatchTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp_path / "project"
        self.repo.mkdir()
        self.parser = cli.build_parser()

    def local_now(self) -> datetime:
        return datetime.now().astimezone()

    def local_today(self):
        return self.local_now().date()

    def stamp_for_day(self, day, *, hour: int = 12, minute: int = 0) -> str:
        local_tz = self.local_now().tzinfo
        moment = datetime(day.year, day.month, day.day, hour, minute, tzinfo=local_tz)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def make_record(self, number: int, role: str, *, status: str = "completed",
                    outcome=None, agent=None, duration=None, warnings=None) -> dict:
        record = {
            "round": number,
            "role": role,
            "status": status,
            "outcome": outcome,
            "observation": {},
        }
        if agent is not None:
            record["agent"] = agent
        if duration is not None:
            record["duration_sec"] = duration
        if warnings is not None:
            record["warnings"] = list(warnings)
        return record

    def add_task(self, task_id: str, records, *, created_at: str,
                 session=None, finalizations=None) -> dict:
        self._run_init(self.repo, task_id=task_id)
        task = state.load_state(task_id)
        task["rounds"] = list(records)
        task["created_at"] = created_at
        if session is not None:
            task["main_session_id"] = session
        if finalizations is not None:
            task["finalizations"] = finalizations
        state.save_state(task)
        return task

    def run_cli(self, *argv):
        args = self.parser.parse_args(list(argv))
        output = io.StringIO()
        with redirect_stdout(output):
            args.func(args)
        return json.loads(output.getvalue())

    def local_stamp_today(self, *, hour: int = 12, minute: int = 0) -> str:
        return self.stamp_for_day(self.local_today(), hour=hour, minute=minute)

    def test_empty_state_zero_denominators(self):
        result = stats.collect_stats(days=7, now=self.local_now())
        self.assertEqual(result["days"], 7)
        self.assertEqual(result["task_count"], 0)
        self.assertEqual(result["executed_task_count"], 0)
        self.assertEqual(result["legacy_task_count"], 0)
        self.assertEqual(result["round_count"], 0)
        self.assertEqual(result["rounds_by_role"],
                         {"work": 0, "rework": 0, "verify": 0, "review": 0})
        self.assertEqual(result["agent"], {
            "rounds": 0, "completed": 0, "failed": 0, "timeout": 0,
            "interrupted": 0, "running": 0, "completion_rate": None,
        })
        self.assertEqual(result["verify"], {
            "rounds": 0, "PASS": 0, "FAIL": 0, "ERROR": 0, "pass_rate": None,
        })
        self.assertEqual(result["review"], {
            "rounds": 0, "PASS": 0, "REQUEST_CHANGES": 0, "BLOCKED": 0, "ERROR": 0,
        })
        self.assertEqual(result["rework_rounds"], 0)
        self.assertEqual(result["rework_task_count"], 0)
        self.assertEqual(result["duration_sec"], 0.0)
        self.assertEqual(result["duration_rounds"], 0)
        self.assertEqual(result["full_flow"], {
            "task_count": 0, "dual_pass_count": 0, "dual_pass_rate": None,
        })
        self.assertEqual(result["unverified_acceptance_warnings"], {
            "task_count": 0, "warning_count": 0, "task_ids": [], "warnings": [],
        })
        self.assertEqual(result["by_day"], {})
        self.assertEqual(result["by_agent"], {})
        self.assertIsNone(result["cwd"])
        self.assertEqual(result["by_agent_role"], {})
        self.assertEqual(result["failures_by_diagnosis"], {})
        self.assertEqual(result["failures_by_error_kind"], {})
        self.assertEqual(result["cost"], {"total_usd": None, "cost_rounds": 0, "models_used": []})
        self.assertEqual(result["unresolved_unverified_warnings"], {"task_count": 0, "task_ids": []})
        self.assertIn("Agent completion: - | Dual pass: -", stats.format_stats_text(result))
        self.assertIn("Cost: - (0/0 agent rounds)", stats.format_stats_text(result))
        self.assertEqual(result["applied_uncleaned_worktrees"], {"count": 0, "task_ids": []})
        self.assertEqual(result["finalization_decisions"],
                         {"accepted": 0, "changes_requested": 0, "blocked": 0})
        for bad_days in (0, -1, 10 ** 9, 10 ** 18):
            with self.subTest(days=bad_days), self.assertRaisesRegex(ValueError, "--days"):
                stats.collect_stats(days=bad_days, now=self.local_now())

    def test_window_uses_local_creation_date_and_handles_legacy_invalid_data(self):
        now = self.local_now()
        today = now.date()
        for task_id, offset, hour, minute in (
            ("today-task", 0, 0, 5),
            ("six-days", 6, 23, 55),
            ("seven-days", 7, 12, 0),
            ("future", -1, 12, 0),
        ):
            self.add_task(
                task_id,
                [self.make_record(1, "work", agent="claude")],
                created_at=self.stamp_for_day(today - timedelta(days=offset), hour=hour, minute=minute),
            )

        legacy = self.state_home / "legacy"
        legacy.mkdir()
        (legacy / "state.json").write_text(json.dumps({
            "title": "Legacy task",
            "created_at": self.stamp_for_day(today, hour=9),
            "rounds": "broken",
            "finalizations": "broken",
            "worktree": "broken",
        }), encoding="utf-8")

        legacy_no_date = self.state_home / "legacy-no-date"
        legacy_no_date.mkdir()
        (legacy_no_date / "state.json").write_text(json.dumps({"title": "No date"}), encoding="utf-8")

        broken = self.state_home / "broken"
        broken.mkdir()
        (broken / "state.json").write_text("{", encoding="utf-8")

        invalid = self.state_home / "invalid-v2"
        invalid.mkdir()
        (invalid / "state.json").write_text(json.dumps({
            "state_version": 2, "task_id": "something-else", "rounds": [],
        }), encoding="utf-8")

        bad_id = self.state_home / "bad..id"
        bad_id.mkdir()
        template = state.load_state("today-task")
        bad_state = dict(template, task_id="bad..id")
        (bad_id / "state.json").write_text(json.dumps(bad_state), encoding="utf-8")

        result = stats.collect_stats(days=7, now=now)
        self.assertEqual(result["task_count"], 3)
        self.assertEqual(result["executed_task_count"], 2)
        self.assertEqual(result["legacy_task_count"], 1)
        self.assertEqual(result["round_count"], 2)
        self.assertEqual(result["window"], {
            "start": (today - timedelta(days=6)).isoformat(),
            "end": today.isoformat(),
        })
        self.assertEqual(list(result["by_day"]), sorted([
            (today - timedelta(days=6)).isoformat(), today.isoformat(),
        ]))
        today_bucket = result["by_day"][today.isoformat()]
        self.assertEqual(today_bucket["task_count"], 2)
        self.assertEqual(today_bucket["executed_task_count"], 1)
        self.assertEqual(today_bucket["legacy_task_count"], 1)
        self.assertEqual(today_bucket["round_count"], 1)
        six_bucket = result["by_day"][(today - timedelta(days=6)).isoformat()]
        self.assertEqual(six_bucket["task_count"], 1)
        self.assertEqual(six_bucket["executed_task_count"], 1)
        self.assertEqual(six_bucket["round_count"], 1)
        self.assertEqual(stats._local_date(today.isoformat()), today)
        self.assertIsNone(stats._local_date("not-a-timestamp"))

    def test_aggregates_agents_verify_review_rework_duration_and_breakdowns(self):
        today = self.local_today()
        self.add_task("task-a", [
            self.make_record(1, "work", agent="claude", duration=10.5),
            self.make_record(2, "verify", outcome="PASS", duration=2.25),
            self.make_record(3, "review", outcome="PASS", agent="codex", duration=5.0),
            self.make_record(4, "rework", agent="claude", duration=7.5),
            self.make_record(5, "verify", outcome="FAIL", duration=1.0),
            self.make_record(6, "review", outcome="REQUEST_CHANGES", agent="codex", duration=4.0),
        ], created_at=self.stamp_for_day(today))
        self.add_task("task-b", [
            self.make_record(1, "work", status="failed", outcome="ERROR", agent="pi", duration=3.0),
            self.make_record(2, "verify", status="timeout", outcome="ERROR", duration=1.5),
            self.make_record(3, "review", status="interrupted", outcome="ERROR", agent="claude", duration=0.5),
            self.make_record(4, "work", agent="pi", duration=2.0),
            self.make_record(5, "review", status="timeout", outcome="ERROR", agent="codex", duration=0.75),
            self.make_record(6, "work", status="running", agent="agy"),
        ], created_at=self.stamp_for_day(today - timedelta(days=6)))

        result = stats.collect_stats(days=7, now=self.local_now())
        self.assertEqual(result["task_count"], 2)
        self.assertEqual(result["executed_task_count"], 2)
        self.assertEqual(result["round_count"], 12)
        self.assertEqual(result["rounds_by_role"],
                         {"work": 4, "rework": 1, "verify": 3, "review": 4})
        self.assertEqual(result["agent"], {
            "rounds": 9, "completed": 5, "failed": 1, "timeout": 1,
            "interrupted": 1, "running": 1, "completion_rate": 0.625,
        })
        self.assertEqual(result["verify"], {
            "rounds": 3, "PASS": 1, "FAIL": 1, "ERROR": 1, "pass_rate": round(1 / 3, 4),
        })
        self.assertEqual(result["review"], {
            "rounds": 4, "PASS": 1, "REQUEST_CHANGES": 1, "BLOCKED": 0, "ERROR": 2,
        })
        self.assertEqual(result["rework_rounds"], 1)
        self.assertEqual(result["rework_task_count"], 1)
        self.assertEqual(result["duration_sec"], 38.0)
        self.assertEqual(result["duration_rounds"], 11)
        self.assertEqual(result["full_flow"], {
            "task_count": 2, "dual_pass_count": 0, "dual_pass_rate": 0.0,
        })

        today_bucket = result["by_day"][today.isoformat()]
        self.assertEqual(today_bucket["task_count"], 1)
        self.assertEqual(today_bucket["round_count"], 6)
        self.assertEqual(today_bucket["agent"]["completed"], 4)
        self.assertEqual(today_bucket["verify"]["pass_rate"], 0.5)
        six_bucket = result["by_day"][(today - timedelta(days=6)).isoformat()]
        self.assertEqual(six_bucket["task_count"], 1)
        self.assertEqual(six_bucket["agent"]["running"], 1)
        self.assertEqual(six_bucket["agent"]["completion_rate"], 0.25)
        self.assertEqual(six_bucket["verify"]["ERROR"], 1)
        self.assertEqual(six_bucket["review"]["ERROR"], 2)

        self.assertEqual(result["by_agent"], {
            "agy": {
                "task_count": 1, "rounds": 1, "by_role": {"work": 1, "rework": 0, "review": 0},
                "completed": 0, "failed": 0, "timeout": 0, "interrupted": 0, "running": 1,
                "completion_rate": None, "duration_sec": 0.0,
            },
            "claude": {
                "task_count": 2, "rounds": 3, "by_role": {"work": 1, "rework": 1, "review": 1},
                "completed": 2, "failed": 0, "timeout": 0, "interrupted": 1, "running": 0,
                "completion_rate": round(2 / 3, 4), "duration_sec": 18.5,
            },
            "codex": {
                "task_count": 2, "rounds": 3, "by_role": {"work": 0, "rework": 0, "review": 3},
                "completed": 2, "failed": 0, "timeout": 1, "interrupted": 0, "running": 0,
                "completion_rate": round(2 / 3, 4), "duration_sec": 9.75,
            },
            "pi": {
                "task_count": 1, "rounds": 2, "by_role": {"work": 2, "rework": 0, "review": 0},
                "completed": 1, "failed": 1, "timeout": 0, "interrupted": 0, "running": 0,
                "completion_rate": 0.5, "duration_sec": 5.0,
            },
        })

    def test_failures_group_only_non_completed_agent_rounds_by_nonempty_kind(self):
        def failure(number, role, status, diagnosis, error):
            return dict(self.make_record(number, role, status=status),
                        diagnosis={"kind": diagnosis}, error_kind=error)

        self.add_task("failures", [
            failure(1, "work", "timeout", "slow", "timeout"),
            failure(2, "review", "failed", "auth", "api"),
            failure(3, "rework", "interrupted", "slow", "timeout"),
            failure(4, "verify", "timeout", "slow", "timeout"),
            failure(5, "review", "completed", "auth", "api"),
            failure(6, "work", "failed", " ", ""),
            failure(7, "review", "failed", 1, ["api"]),
            dict(self.make_record(8, "work", status="failed"), diagnosis="bad", error_kind="api"),
        ], created_at=self.local_stamp_today())

        result = stats.collect_stats()
        self.assertEqual(list(result["failures_by_diagnosis"].items()), [("auth", 1), ("slow", 2)])
        self.assertEqual(list(result["failures_by_error_kind"].items()), [("api", 2), ("timeout", 2)])
        text = stats.format_stats_text(result)
        self.assertIn("Top diagnoses: slow=2, auth=1", text)
        self.assertIn("Top error_kind: api=2, timeout=2", text)

    def test_role_health_cost_and_models_exclude_verify_and_invalid_metrics(self):
        self.add_task("roles", [
            dict(self.make_record(1, "work", agent="pi", duration=1.111),
                 cost_usd=0.123456, models_used=["z", "a", "z", "", None]),
            dict(self.make_record(2, "rework", agent="pi", status="timeout", duration=2.222),
                 cost_usd=0, models_used=["a"]),
            dict(self.make_record(3, "verify", outcome="PASS", duration=9),
                 cost_usd=12, models_used=["ignored"]),
            dict(self.make_record(4, "review", agent="pi", outcome="PASS"),
                 cost_usd=0.0, models_used=["b"]),
            dict(self.make_record(5, "review", agent="pi", outcome="REQUEST_CHANGES"), cost_usd=-1),
            dict(self.make_record(6, "review", agent="pi", outcome="BLOCKED", duration=-1), cost_usd=True),
            dict(self.make_record(7, "review", agent="pi", status="failed", outcome="ERROR", duration=False),
                 cost_usd=float("inf"), models_used="bad"),
            dict(self.make_record(8, "work", agent="pi", status="running"), cost_usd=float("nan")),
            dict(self.make_record(9, "review", agent="codex", status="interrupted", outcome="ERROR"),
                 cost_usd="1", models_used=["c"]),
        ], created_at=self.local_stamp_today())

        result = stats.collect_stats()
        self.assertEqual(result["cost"], {
            "total_usd": 0.1235, "cost_rounds": 3, "models_used": ["a", "b", "c", "z"],
        })
        roles = result["by_agent_role"]
        self.assertEqual(roles["pi"]["worker"], {
            "rounds": 3, "completed": 1, "failed": 0, "timeout": 1, "interrupted": 0, "running": 1,
            "completion_rate": 0.5, "duration_sec": 3.33, "duration_rounds": 2, "avg_duration_sec": 1.67,
            "cost_usd": 0.1235, "cost_rounds": 2, "models_used": ["a", "z"],
        })
        self.assertEqual(roles["pi"]["review"], {
            "rounds": 4, "completed": 3, "failed": 1, "timeout": 0, "interrupted": 0, "running": 0,
            "completion_rate": 0.75, "duration_sec": 0.0, "duration_rounds": 0, "avg_duration_sec": None,
            "cost_usd": 0.0, "cost_rounds": 1, "models_used": ["b"],
            "PASS": 1, "REQUEST_CHANGES": 1, "BLOCKED": 1, "ERROR": 1,
        })
        self.assertEqual(roles["codex"]["review"]["interrupted"], 1)
        self.assertIsNone(roles["codex"]["review"]["cost_usd"])
        self.assertEqual(roles["codex"]["review"]["cost_rounds"], 0)

    def test_current_checks_full_flow_dual_pass_and_unverified_warnings(self):
        stamp = self.local_stamp_today()
        self.add_task("full-pass", [
            self.make_record(1, "work", agent="claude"),
            self.make_record(2, "verify", outcome="PASS"),
            self.make_record(3, "review", outcome="PASS", agent="codex", warnings=[]),
        ], created_at=stamp)
        self.add_task("full-fail", [
            self.make_record(1, "work", agent="claude"),
            self.make_record(2, "verify", outcome="PASS"),
            self.make_record(3, "review", outcome="REQUEST_CHANGES", agent="codex"),
        ], created_at=stamp)
        self.add_task("stale-pass", [
            self.make_record(1, "work", agent="claude"),
            self.make_record(2, "verify", outcome="PASS"),
            self.make_record(3, "review", outcome="PASS", agent="codex", warnings=[
                "verdict_advisory: verdict=PASS with 2 UNVERIFIED dod_checks item(s)",
            ]),
            self.make_record(4, "rework", agent="claude"),
        ], created_at=stamp)
        self.add_task("unverified-pass", [
            self.make_record(1, "work", agent="claude"),
            self.make_record(2, "verify", outcome="PASS"),
            self.make_record(3, "review", outcome="PASS", agent="codex", warnings=[
                "verdict_advisory: verdict=PASS with 1 UNVERIFIED dod_checks item(s)",
                "other: UNVERIFIED",
                "verdict_advisory: unverified",
                "unrelated warning",
            ]),
        ], created_at=stamp)
        self.add_task("work-only", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp)
        self.add_task("no-worker", [
            self.make_record(1, "verify", outcome="PASS"),
            self.make_record(2, "review", outcome="PASS", agent="codex"),
        ], created_at=stamp)

        result = stats.collect_stats(days=7, now=self.local_now())
        self.assertEqual(result["full_flow"], {
            "task_count": 4, "dual_pass_count": 2, "dual_pass_rate": 0.5,
        })
        self.assertEqual(result["unverified_acceptance_warnings"]["task_count"], 1)
        self.assertEqual(result["unverified_acceptance_warnings"]["warning_count"], 1)
        self.assertEqual(result["unverified_acceptance_warnings"]["task_ids"], ["unverified-pass"])
        warning = result["unverified_acceptance_warnings"]["warnings"][0]
        self.assertIn("unverified-pass", warning)
        self.assertIn("UNVERIFIED", warning)
        self.assertEqual(result["unresolved_unverified_warnings"], {
            "task_count": 1, "task_ids": ["unverified-pass"],
        })

    def test_unresolved_warnings_require_full_current_finalize_resolution(self):
        warning = "verdict_advisory: verdict=PASS with 2 UNVERIFIED dod_checks item(s)"
        review = self.make_record(1, "review", agent="codex", outcome="PASS", warnings=[warning])
        task = self.add_task("resolve", [review], created_at=self.local_stamp_today())
        artifact = state.task_dir_for("resolve") / "review.json"
        state.write_private_text(artifact, json.dumps({
            "verdict": "PASS", "dod_checks": [
                {"criterion": name, "status": "UNVERIFIED", "evidence": "not run"} for name in ("A", "B")
            ],
        }))
        review.update(schema_valid=True, artifacts={"review": str(artifact)})
        state.save_state(task)
        raw = stats.collect_stats()["unverified_acceptance_warnings"]
        self.assertEqual(raw["task_ids"], ["resolve"])
        pending = {"task_count": 1, "task_ids": ["resolve"]}
        for index in (1, 2):
            self.run_cli("finalize", "resolve", "--decision", "accepted", "--resolve", str(index),
                         "--evidence", f"checked {index}")
            with mock.patch.object(workspace, "observe_workspace", side_effect=AssertionError), \
                    mock.patch.object(acceptance.reporting, "_read_review", side_effect=AssertionError):
                result = stats.collect_stats()
            self.assertEqual(result["unverified_acceptance_warnings"], raw)
            self.assertEqual(result["unresolved_unverified_warnings"],
                             pending if index == 1 else {"task_count": 0, "task_ids": []})

        task = state.load_state("resolve")
        task["rounds"].append(self.make_record(2, "verify", outcome="PASS"))
        state.save_state(task)
        self.assertEqual(stats.collect_stats()["unresolved_unverified_warnings"], pending)

    def test_applied_uncleaned_worktree_backlog_is_global_and_independent_of_days(self):
        today = self.local_today()

        def worktree_task(task_id, *, offset, session, applied, apply_state, cleaned):
            self._run_init(self.repo, task_id=task_id)
            task = state.load_state(task_id)
            task["use_worktree"] = True
            task["worktree"] = {
                "path": str(self.state_home / task_id / "worktree"),
                "base_ref": "HEAD",
                "base_commit": "a" * 40,
                "repo_root": str(self.repo),
                "applied": applied,
                "apply_state": apply_state,
                "cleaned": cleaned,
            }
            task["created_at"] = self.stamp_for_day(today - timedelta(days=offset))
            if session is not None:
                task["main_session_id"] = session
            state.save_state(task)

        worktree_task("old-applied", offset=30, session="other", applied=True,
                      apply_state="applied", cleaned=False)
        worktree_task("recent-applied", offset=1, session="s", applied=True,
                      apply_state="applied", cleaned=False)
        worktree_task("applied-wrong-session", offset=1, session="other", applied=True,
                      apply_state="applied", cleaned=False)
        worktree_task("state-only", offset=2, session="s", applied=False,
                      apply_state="applied", cleaned=False)
        worktree_task("cleaned", offset=1, session="s", applied=True,
                      apply_state="applied", cleaned=True)
        worktree_task("pending", offset=1, session="s", applied=False,
                      apply_state="pending", cleaned=False)

        global_backlog = {
            "count": 4,
            "task_ids": ["applied-wrong-session", "old-applied", "recent-applied", "state-only"],
        }
        session_backlog = {"count": 2, "task_ids": ["recent-applied", "state-only"]}
        result = stats.collect_stats(days=7, session_id="s", now=self.local_now())
        self.assertEqual(result["applied_uncleaned_worktrees"], session_backlog)
        self.assertEqual(result["task_count"], 4)

        narrow_session = stats.collect_stats(days=1, session_id="s", now=self.local_now())
        self.assertEqual(narrow_session["applied_uncleaned_worktrees"], session_backlog)
        self.assertEqual(narrow_session["task_count"], 0)

        narrow_global = stats.collect_stats(days=1, session_id=None, now=self.local_now())
        self.assertEqual(narrow_global["applied_uncleaned_worktrees"], global_backlog)
        self.assertEqual(narrow_global["task_count"], 0)
        self.assertEqual(stats.collect_stats(days=1, cwd=self.repo)["applied_uncleaned_worktrees"], global_backlog)
        self.assertEqual(stats.collect_stats(days=1, cwd=self.tmp_path)["applied_uncleaned_worktrees"],
                         {"count": 0, "task_ids": []})

    def test_finalization_decisions_only_count_last_entry_for_current_round(self):
        stamp = self.local_stamp_today()
        self.add_task("accepted", [
            self.make_record(1, "work", agent="claude"),
            self.make_record(2, "review", outcome="PASS", agent="codex"),
        ], created_at=stamp, finalizations=[
            {"round": 1, "decision": "blocked"},
            {"round": 2, "decision": "accepted"},
        ])
        self.add_task("changes", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": 1, "decision": "changes_requested"},
        ])
        self.add_task("blocked", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": 1, "decision": "blocked"},
        ])
        self.add_task("stale", [
            self.make_record(1, "work", agent="claude"),
            self.make_record(2, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": 2, "decision": "accepted"},
            {"round": 1, "decision": "blocked"},
        ])
        self.add_task("unknown", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": 1, "decision": "maybe"},
        ])
        self.add_task("bad-last", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": 1, "decision": "accepted"},
            "not-a-dict",
        ])
        self.add_task("bool-round", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": True, "decision": "accepted"},
        ])
        self.add_task("string-round", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations=[
            {"round": "1", "decision": "accepted"},
        ])
        self.add_task("not-list", [
            self.make_record(1, "work", agent="claude"),
        ], created_at=stamp, finalizations={"round": 1, "decision": "accepted"})

        result = stats.collect_stats(days=7, now=self.local_now())
        expected = {"accepted": 1, "changes_requested": 1, "blocked": 1}
        self.assertEqual(result["finalization_decisions"], expected)
        self.assertEqual(result["by_day"][self.local_today().isoformat()]["finalization_decisions"],
                         expected)

    def test_cwd_filter_matches_canonical_source_or_cwd_exactly(self):
        stamp = self.local_stamp_today()
        repo = self.repo.resolve()
        other = repo / "nested"
        for name, source, cwd in (
            ("source", repo.with_name("PROJECT"), other),
            ("working", other, repo),
            ("nested", other, other),
        ):
            task = self.add_task(name, [self.make_record(1, "work", agent=name)], created_at=stamp)
            task.update(source_cwd=str(source), cwd=str(cwd))
            state.save_state(task)

        # Mimic APFS returning the on-disk spelling for both input and saved paths.
        canonical = repo.with_name("Project")

        def canonical_path(path):
            return canonical if path.name.lower() == "project" else path

        output = io.StringIO()
        with mock.patch.object(state, "canonical_path", side_effect=canonical_path), redirect_stdout(output):
            stats.cmd_stats(argparse.Namespace(cwd=str(repo)))
        result = json.loads(output.getvalue())
        self.assertEqual(result["cwd"], str(canonical))
        self.assertEqual(result["task_count"], 2)
        self.assertEqual(list(result["by_agent"]), ["source", "working"])
        self.assertEqual(stats.collect_stats()["task_count"], 3)

    def test_cmd_stats_rejects_missing_cwd_and_files(self):
        file = self.repo / "file"
        file.touch()
        for cwd in (self.repo / "missing", file):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(SystemExit, "--cwd"):
                stats.cmd_stats(argparse.Namespace(cwd=str(cwd)))

    def test_format_stats_text_and_command(self):
        self.add_task("example", [
            dict(self.make_record(1, "work", agent="pi", status="timeout", duration=3),
                 diagnosis={"kind": "timeout"}, error_kind="slow"),
            dict(self.make_record(2, "rework", agent="pi", duration=1), cost_usd=0.25),
            self.make_record(3, "verify", outcome="PASS"),
            self.make_record(4, "review", agent="pi", outcome="PASS",
                             warnings=["verdict_advisory: UNVERIFIED"]),
        ], created_at=self.local_stamp_today())
        result = stats.collect_stats(cwd=self.repo)
        text = stats.format_stats_text(result)
        self.assertIn(result["window"]["start"], text)
        self.assertIn(result["window"]["end"], text)
        self.assertIn(f"cwd: {result['cwd']}", text)
        self.assertIn("Tasks: 1 | Rounds: 4 | Agent completion: 66.7% | Dual pass: 100.0%", text)
        self.assertRegex(text, r"pi +worker +2 +50.0% +2.00")
        self.assertRegex(text, r"pi +review +1 +100.0%")
        self.assertIn("Top diagnoses: timeout=1", text)
        self.assertIn("Top error_kind: slow=1", text)
        self.assertIn("Cost: $0.2500 (1/3 agent rounds)", text)
        self.assertIn("Unresolved UNVERIFIED: 1", text)
        self.assertIn("worktrees awaiting cleanup (all dates): 0", text)
        output = io.StringIO()
        with redirect_stdout(output):
            stats.cmd_stats(argparse.Namespace(cwd=str(self.repo), text=True))
        self.assertEqual(output.getvalue(), text + "\n")

    def test_cli_stats_sessions_finished_tasks_validation_and_read_only(self):
        stamp = self.local_stamp_today()
        self.add_task("finished", [self.make_record(1, "work", agent="claude")],
                      created_at=stamp, session="s1")
        task = state.load_state("finished")
        task["session_finished_round"] = len(task["rounds"])
        state.save_state(task)
        self.add_task("active", [self.make_record(1, "work", agent="claude")],
                      created_at=stamp, session="s1")
        self.add_task("other", [self.make_record(1, "work", agent="claude")],
                      created_at=stamp, session="s2")

        with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="", CODEX_THREAD_ID="",
                             CODEX_SESSION_ID=""):
            everything = self.run_cli("stats")
            self.assertEqual(everything["days"], 7)
            self.assertEqual(everything["session_id"], None)
            self.assertEqual(everything["task_count"], 3)

            with mock.patch.object(lifecycle, "saved_tasks", wraps=lifecycle.saved_tasks) as saved:
                filtered = self.run_cli("stats", "--session", "s1")
            saved.assert_called_once_with("s1", include_finished=True)
            self.assertEqual(filtered["session_id"], "s1")
            self.assertEqual(filtered["task_count"], 2)
            self.assertEqual(filtered["executed_task_count"], 2)
            self.assertEqual(filtered["by_day"][self.local_today().isoformat()]["task_count"], 2)

            with mock.patch.dict(os.environ, AGENT_DISPATCH_SESSION_ID="s1"):
                current = self.run_cli("stats", "--current-session")
            self.assertEqual(current["session_id"], "s1")
            self.assertEqual(current["task_count"], 2)

            with self.assertRaisesRegex(SystemExit, "--session"):
                self.run_cli("stats", "--current-session")
            for argv in (
                ("stats", "--days", "0"),
                ("stats", "--days", "-2"),
                ("stats", "--days", "abc"),
                ("stats", "--days", "1000000000"),
                ("stats", "--session", "s1", "--current-session"),
            ):
                with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        self.run_cli(*argv)

        state_paths = sorted(self.state_home.rglob("state.json"))
        before = {path: path.read_bytes() for path in state_paths}
        original_read_text = type(state_paths[0]).read_text
        read_paths = []

        def only_state(path, *args, **kwargs):
            read_paths.append(path)
            if path.name != "state.json":
                raise AssertionError(f"unexpected read: {path}")
            return original_read_text(path, *args, **kwargs)

        with mock.patch.object(type(state_paths[0]), "read_text", only_state), \
                mock.patch.object(workspace, "observe_workspace", side_effect=AssertionError), \
                mock.patch.object(workspace, "read_snapshot", side_effect=AssertionError), \
                mock.patch.object(workspace, "run_git", side_effect=AssertionError), \
                mock.patch.object(progress, "read", side_effect=AssertionError), \
                mock.patch.object(state, "save_state", side_effect=AssertionError), \
                mock.patch.object(state, "acquire_lock", side_effect=AssertionError):
            result = self.run_cli("stats", "--session", "s1")
        self.assertEqual(result["task_count"], 2)
        self.assertTrue(read_paths)
        self.assertTrue(all(path.name == "state.json" for path in read_paths))
        self.assertEqual({path: path.read_bytes() for path in state_paths}, before)

    def test_cli_wiring_for_git_isolated_cleanup_dry_run_and_finalize(self):
        default_init = self.parser.parse_args(["init", "--title", "T", "--spec", "s"])
        self.assertIsNone(default_init.cwd)
        self.assertFalse(default_init.git_isolated)
        self.assertIs(default_init.func, lifecycle.cmd_init)

        isolated = self.parser.parse_args([
            "init", "--cwd", str(self.repo), "--git-isolated", "--title", "T", "--spec", "s",
        ])
        self.assertTrue(isolated.git_isolated)
        self.assertEqual(isolated.cwd, str(self.repo))
        missing_cwd = self.parser.parse_args([
            "init", "--git-isolated", "--title", "T", "--spec", "s",
        ])
        self.assertTrue(missing_cwd.git_isolated)
        self.assertIsNone(missing_cwd.cwd)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args([
                "init", "--cwd", str(self.repo), "--git-isolated", "--worktree",
                "--title", "T", "--spec", "s",
            ])

        cleanup = self.parser.parse_args(["cleanup", "t1", "--dry-run"])
        self.assertTrue(cleanup.dry_run)
        self.assertEqual(cleanup.task_id, "t1")
        self.assertFalse(self.parser.parse_args(["cleanup", "t1"]).dry_run)

        finalize = self.parser.parse_args([
            "finalize", "t1", "--decision", "changes_requested",
            "--evidence", "tests pass", "--evidence", "diff reviewed",
            "--resolve", "2", "--resolve", "3", "--session", "s1",
        ])
        self.assertEqual(finalize.task_id, "t1")
        self.assertEqual(finalize.decision, "changes_requested")
        self.assertEqual(finalize.evidence, ["tests pass", "diff reviewed"])
        self.assertEqual(finalize.resolve, [2, 3])
        self.assertEqual(finalize.session, "s1")
        minimal = self.parser.parse_args([
            "finalize", "t1", "--decision", "accepted", "--evidence", "ok",
        ])
        self.assertEqual(minimal.resolve, [])
        self.assertIsNone(minimal.session)
        for argv in (
            ("finalize", "t1", "--evidence", "ok"),
            ("finalize", "t1", "--decision", "accepted"),
            ("finalize", "t1", "--decision", "invalid", "--evidence", "ok"),
            ("finalize", "t1", "--decision", "accepted", "--evidence", "ok", "--resolve", "x"),
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.parser.parse_args(list(argv))
        self.assertIs(finalize.func, acceptance.cmd_finalize)
        help_output = io.StringIO()
        with redirect_stdout(help_output), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.parser.parse_args(["finalize", "--help"])
        self.assertIn("dod_checks UNVERIFIED", help_output.getvalue())

        defaults = self.parser.parse_args(["stats"])
        self.assertEqual(defaults.days, 7)
        self.assertFalse(defaults.current_session)
        self.assertIsNone(defaults.session)
        for bad_days in (0, 10 ** 9):
            with self.subTest(days=bad_days), self.assertRaises(SystemExit):
                cli.cmd_stats(argparse.Namespace(days=bad_days, command="stats"))
