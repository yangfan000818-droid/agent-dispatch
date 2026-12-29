from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import signal
import subprocess
import sys
import time
from unittest import mock

if __package__:
    from .support import DispatchTestBase, SCRIPTS_DIR
else:
    from support import DispatchTestBase, SCRIPTS_DIR
from dispatch_lib import delivery, process, progress, state


class TestProcessGroupTimeout(DispatchTestBase):
    def test_reconcile_checks_child_seq_before_termination_or_auto_verification(self):
        root = self.tmp_path / "project"
        root.mkdir()
        self._run_init(root)
        task = state.load_state("t1")
        record = dict(task_id="t1", round=1, role="work", agent="codex", status="running",
                      outcome=None, started_at=state.utc_now(), observation={})
        task["rounds"] = [record]
        pgid = next(pid for pid in (1234, 1235, 1236) if pid not in (os.getpid(), os.getpgrp()))
        progress.write(record, "agent_running", 30, child_pgid=pgid, child_seq=1, child_lstart="saved")
        args = argparse.Namespace(task_id="t1", terminate_child=True, confirm_stopped=False)
        for seq in (True, 1.0, 0, None, 2):
            record["child_seq"] = seq
            state.save_state(task)
            for status, reason in (("alive", "child_seq_mismatch"), ("gone", "child_status_unknown")):
                with self.subTest(seq=seq, status=status), redirect_stdout(io.StringIO()) as output, \
                        mock.patch.object(delivery, "_pgid_status", return_value=status) as probe, \
                        mock.patch.object(delivery, "_terminate_pgid") as terminate, \
                        mock.patch.object(os, "killpg") as killpg:
                    with self.assertRaises(SystemExit) as raised:
                        delivery.cmd_reconcile(args)
                    self.assertEqual(raised.exception.code, 1)
                    self.assertEqual(json.loads(output.getvalue())["reason"], reason)
                    probe.assert_called_once_with(pgid)
                    terminate.assert_not_called()
                    killpg.assert_not_called()
                    self.assertEqual(state.load_state("t1")["rounds"][0]["status"], "running")

    def test_cleanup_wait_timeout_preserves_original_exception(self):
        proc = mock.Mock(stdin=None, stdout=None, stderr=None)
        proc.poll.side_effect = KeyboardInterrupt
        proc.wait.side_effect = subprocess.TimeoutExpired("child", 2)
        with mock.patch.object(subprocess, "Popen", return_value=proc), \
                mock.patch.object(process, "_signal_group") as send, self.assertRaises(KeyboardInterrupt):
            process.run_subprocess_managed(
                ["child"], cwd=self.tmp_path, env={}, timeout=3, input_text=None,
                stdout_path=self.tmp_path / "stdout", stderr_path=self.tmp_path / "stderr", progress_label="test",
            )
        send.assert_called_once_with(proc.pid, signal.SIGKILL)
        proc.wait.assert_called_once_with(timeout=2)

    def test_timeout_kills_grandchild_process(self) -> None:
        pid_file = self.tmp_path / "grandchild.pid"
        script = (
            "import pathlib, subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "time.sleep(60)\n"
        )
        result = process.run_subprocess_managed(
            [sys.executable, "-c", script],
            input_text=None,
            cwd=self.tmp_path,
            env=os.environ.copy(),
            timeout=2,
            stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err", progress_label="test",
        )
        self.assertTrue(result.timed_out)
        self.assertEqual(result.exit_code, 124)
        self.assertTrue(pid_file.is_file(), "grandchild pid file was not written before timeout")
        gpid = int(pid_file.read_text().strip())
        alive = True
        for _ in range(30):
            try:
                os.kill(gpid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        self.assertFalse(alive, f"Grandchild process {gpid} survived process-group kill")


    def test_signal_with_blocked_stdin(self):
        child = (
            "import os,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            "time.sleep(.2); os.kill(os.getppid(),signal.SIGTERM); time.sleep(8)"
        )
        runner = (
            "from dispatch_lib import process; import sys,os,pathlib; "
            f"result = process.run_subprocess_managed([sys.executable,'-c',{child!r}], "
            f"stdout_path=pathlib.Path({str(self.tmp_path / 'out')!r}), "
            f"stderr_path=pathlib.Path({str(self.tmp_path / 'err')!r}), progress_label='blocked', "
            "input_text='x'*4000000,cwd=pathlib.Path.cwd(),env=os.environ.copy(),timeout=15); "
            "sys.exit(result.exit_code)"
        )
        result = subprocess.run([sys.executable, "-B", "-c", runner], cwd=SCRIPTS_DIR, timeout=6)
        self.assertEqual(result.returncode, 128 + signal.SIGTERM)

    def test_detached_grandchild_timeout(self) -> None:
        pid_file = self.tmp_path / "detached_grandchild.pid"
        script = (
            "import os, pathlib, signal, subprocess, sys, time\n"
            "child_code = (\n"
            "  'import os, signal, time\\n'\n"
            "  'signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'\n"
            "  'time.sleep(60)\\n'\n"
            ")\n"
            "p = subprocess.Popen(\n"
            "  [sys.executable, '-c', child_code],\n"
            "  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
            ")\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))\n"
            "def on_term(_s, _f):\n"
            "  os._exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "time.sleep(60)\n"
        )
        result = process.run_subprocess_managed(
            [sys.executable, "-c", script],
            input_text=None,
            cwd=self.tmp_path,
            env=os.environ.copy(),
            timeout=1,
            stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err", progress_label="test",
        )
        self.assertTrue(result.timed_out)
        self.assertEqual(result.exit_code, 124)
        gpid = int(pid_file.read_text().strip())
        alive = True
        for _ in range(30):
            try:
                os.kill(gpid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        self.assertFalse(alive, f"Detached grandchild {gpid} survived timeout")

class TestStreamingAndProgress(DispatchTestBase):
    def test_exact_limit_is_complete(self):
        with mock.patch.object(process, "MAX_LOG_BYTES_PER_STREAM", 3):
            result = process.run_subprocess_managed(
                ["sh", "-c", "printf abc; printf xyz >&2"], cwd=self.tmp_path, env={}, timeout=3,
                stdout_path=self.tmp_path / "stdout", stderr_path=self.tmp_path / "stderr",
                input_text=None, progress_label="boundary")
        self.assertTrue(result.output_complete)
        self.assertEqual((result.stdout_size, result.stderr_size), (3, 3))

    def test_log_failure_prevents_launch(self):
        target = self.tmp_path / "target"
        target.write_text("untouched")
        link = self.tmp_path / "link"
        link.symlink_to(target)
        with mock.patch.object(subprocess, "Popen") as launch:
            for bad_path in (link, self.tmp_path, self.tmp_path / "missing" / "err"):
                with self.subTest(path=bad_path), self.assertRaises(OSError):
                    process.run_subprocess_managed(
                        ["true"], cwd=self.tmp_path, env={}, timeout=2, input_text=None,
                        stdout_path=self.tmp_path / "out", stderr_path=bad_path, progress_label="test",
                    )
            launch.assert_not_called()
        self.assertEqual(target.read_text(), "untouched")

    def test_both_pipes_drain_past_limit(self):
        with mock.patch.object(process, "MAX_LOG_BYTES_PER_STREAM", 1024):
            result = process.run_subprocess_managed(
                [sys.executable, "-c", "import sys; print('A'*2000000); sys.stderr.write('B'*2000000)"],
                cwd=self.tmp_path, env=os.environ.copy(), timeout=5, input_text="x" * 500000,
                stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err", progress_label="test",
            )
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.output_complete)
        self.assertEqual((result.stdout_size, result.stderr_size), (1024, 1024))
        for path, byte in ((result.stdout_path, b"A"), (result.stderr_path, b"B")):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.read_bytes(), byte * 1024)

    def test_drain_after_direct_child_exit(self):
        child = "import time; time.sleep(.2); print('late')"
        result = process.run_subprocess_managed(
            [sys.executable, "-c", f"import subprocess,sys; subprocess.Popen([sys.executable,'-c',{child!r}])"],
            cwd=self.tmp_path, env=os.environ.copy(), timeout=5, input_text=None,
            stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err", progress_label="test",
        )
        self.assertTrue(result.output_complete)
        self.assertEqual(result.stdout_path.read_bytes(), b"late\n")

    def test_sigint_forwarded_before_termination(self):
        script = (
            "import os, signal, time\n"
            "signal.signal(signal.SIGINT, lambda *_: print('received', flush=True))\n"
            "signal.signal(signal.SIGTERM, lambda *_: print('terminated', flush=True))\n"
            "os.kill(os.getppid(), signal.SIGINT)\n"
            "time.sleep(10)"
        )
        result = process.run_subprocess_managed(
            [sys.executable, "-c", script], cwd=self.tmp_path, env=os.environ.copy(), timeout=5,
            input_text=None, stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err",
            progress_label="test",
        )
        self.assertEqual(result.exit_code, 130)
        self.assertTrue(result.interrupted)
        self.assertEqual(result.stdout_path.read_bytes(), b"received\nterminated\n")

    def test_tail_redaction_precedes_truncation(self):
        path = self.tmp_path / "out"
        path.write_text("password=" + "s" * 200 + " end")
        self.assertEqual(process.read_tail_preview(path, 14), "[REDACTED] end")

    def test_realtime_streaming_before_exit_and_partial_logs_on_timeout_and_sigterm(self) -> None:
        out_log = self.tmp_path / "logs" / "live.stdout"
        out_log.parent.mkdir()
        err_log = self.tmp_path / "logs" / "live.stderr"
        ready_flag = self.tmp_path / "ready.flag"

        script_timeout = (
            "import pathlib, sys, time\n"
            "sys.stdout.write('stream-line-1\\n'); sys.stdout.flush()\n"
            "sys.stderr.write('err-line-1\\n'); sys.stderr.flush()\n"
            f"pathlib.Path({str(ready_flag)!r}).write_text('1', encoding='utf-8')\n"
            "time.sleep(10)\n"
        )

        observed_mid_run: list[str] = []

        def _watcher() -> None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if ready_flag.is_file() and out_log.is_file():
                    txt = out_log.read_text(encoding="utf-8")
                    if "stream-line-1" in txt:
                        observed_mid_run.append(txt)
                        return
                time.sleep(0.02)

        import threading
        wt = threading.Thread(target=_watcher, daemon=True)
        wt.start()
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            result = process.run_subprocess_managed(
                [sys.executable, "-c", script_timeout],
                input_text=None,
                cwd=self.tmp_path,
                env=os.environ.copy(),
                timeout=1,
                stdout_path=out_log,
                stderr_path=err_log,
                progress_label="work R1 (claude)",
                heartbeat_sec=0.0,
            )
        wt.join(timeout=2.0)

        self.assertTrue(result.timed_out)
        self.assertEqual(result.exit_code, 124)
        self.assertTrue(observed_mid_run, "stdout_file did not receive streamed output before process exited")
        self.assertIn("stream-line-1", out_log.read_text(encoding="utf-8"))
        self.assertIn("err-line-1", err_log.read_text(encoding="utf-8"))
        self.assertIn("timed_out=True", err_buf.getvalue())

        # Partial logs also survive SIGTERM interruption
        sig_out = self.tmp_path / "logs" / "sig.stdout"
        sig_err = self.tmp_path / "logs" / "sig.stderr"
        sig_flag = self.tmp_path / "sig.flag"
        script_sig = (
            "import pathlib, sys, time\n"
            "sys.stdout.write('before-sigterm\\n'); sys.stdout.flush()\n"
            "sys.stderr.write('err-before-sigterm\\n'); sys.stderr.flush()\n"
            f"pathlib.Path({str(sig_flag)!r}).write_text('1', encoding='utf-8')\n"
            "time.sleep(10)\n"
        )

        def _send_sigterm() -> None:
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not sig_flag.is_file():
                time.sleep(0.02)
            time.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)

        st = threading.Thread(target=_send_sigterm, daemon=True)
        st.start()
        with redirect_stderr(io.StringIO()):
            result = process.run_subprocess_managed(
                [sys.executable, "-c", script_sig],
                input_text=None,
                cwd=self.tmp_path,
                env=os.environ.copy(),
                timeout=10,
                stdout_path=sig_out,
                stderr_path=sig_err,
                progress_label="work R2 (claude)",
                heartbeat_sec=0.0,
            )
        st.join(timeout=2.0)
        self.assertTrue(result.interrupted)
        self.assertEqual(result.exit_code, 128 + signal.SIGTERM)
        self.assertIn("before-sigterm", sig_out.read_text(encoding="utf-8"))
        self.assertIn("err-before-sigterm", sig_err.read_text(encoding="utf-8"))

    def test_large_stdin_and_simultaneous_stdout_no_deadlock(self) -> None:
        payload = ("A" * 1024 + "\n") * 200  # 200 KiB > OS pipe buffer
        script = (
            "import sys\n"
            "sys.stdout.write('START\\n'); sys.stdout.flush()\n"
            "data = sys.stdin.read()\n"
            "sys.stdout.write(f'LEN={len(data)}\\n'); sys.stdout.flush()\n"
        )
        result = process.run_subprocess_managed(
            [sys.executable, "-c", script],
            input_text=payload,
            cwd=self.tmp_path,
            env=os.environ.copy(),
            timeout=10,
            stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err", progress_label="test",
        )
        self.assertFalse(result.timed_out)
        self.assertEqual(result.exit_code, 0)
        self.assertIn(f"LEN={len(payload)}", result.stdout_path.read_text())

    def test_telemetry_is_independent_of_zero_argument_heartbeat(self):
        heartbeat = mock.Mock(side_effect=OSError("unavailable"))
        telemetry = mock.Mock(side_effect=SystemExit(2))
        with mock.patch.dict(os.environ, AGENT_DISPATCH_PROGRESS="0"):
            run = process.run_subprocess_managed(
                ["/bin/sh", "-c", "printf abc; printf error >&2; sleep 0.25"], input_text=None,
                cwd=self.tmp_path, env=os.environ.copy(), timeout=5, progress_label="telemetry",
                stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err",
                heartbeat_sec=0.05, on_heartbeat=heartbeat, on_telemetry=telemetry,
            )
        self.assertEqual(run.exit_code, 0)
        self.assertGreater(telemetry.call_count, 0)
        self.assertEqual(heartbeat.call_args_list, [mock.call()] * telemetry.call_count)
        elapsed, stdout, stderr, idle = telemetry.call_args.args
        self.assertIsInstance(elapsed, float)
        self.assertIsInstance(idle, float)
        self.assertGreaterEqual(elapsed, 0.05)
        self.assertLessEqual(elapsed, run.duration_sec + 0.01)
        self.assertGreater(idle, 0)
        self.assertLessEqual(idle, elapsed)
        self.assertEqual((stdout, stderr), (3, 5))

    def test_heartbeat_and_progress_disable_env(self) -> None:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_PROGRESS": "1"}, clear=False):
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                result = process.run_subprocess_managed(
                    [sys.executable, "-c", "import time; time.sleep(0.45)"],
                    input_text=None,
                    cwd=self.tmp_path,
                    env=os.environ.copy(),
                    timeout=5,
                    progress_label="work R1 (claude)",
                    stdout_path=self.tmp_path / "out", stderr_path=self.tmp_path / "err",
                    heartbeat_sec=0.15,
                )
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.timed_out)
        self.assertEqual(out_buf.getvalue(), "")
        stderr_txt = err_buf.getvalue()
        self.assertIn("start work R1 (claude)", stderr_txt)
        self.assertIn("heartbeat work R1 (claude)", stderr_txt)
        self.assertIn("idle_sec=", stderr_txt)
        self.assertIn("done work R1 (claude)", stderr_txt)

        # AGENT_DISPATCH_PROGRESS=0 silences stderr while stdout_file still streams
        quiet_log = self.tmp_path / "quiet.raw"
        quiet_err = io.StringIO()
        heartbeat = mock.Mock(side_effect=OSError("progress unavailable"))
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_PROGRESS": "0"}, clear=False):
            with redirect_stderr(quiet_err):
                result = process.run_subprocess_managed(
                    [sys.executable, "-c", "import time; time.sleep(0.2); print('quiet-ok')"],
                    input_text=None,
                    cwd=self.tmp_path,
                    env=os.environ.copy(),
                    timeout=5,
                    stdout_path=quiet_log,
                    stderr_path=self.tmp_path / "quiet.err",
                    progress_label="work R1 (claude)",
                    heartbeat_sec=0.05,
                    on_heartbeat=heartbeat,
                )
        self.assertGreater(heartbeat.call_count, 0)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(quiet_err.getvalue(), "")
        self.assertIn("quiet-ok", quiet_log.read_text(encoding="utf-8"))

