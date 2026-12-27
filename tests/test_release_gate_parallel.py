import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
if str(DEPLOY) not in sys.path:
    sys.path.insert(0, str(DEPLOY))

import check_release  # noqa: E402


class FakeProc:
    def __init__(self, pid, returncode=None, ignore_sigterm=False):
        self.pid = pid
        self._returncode = returncode
        self.ignore_sigterm = ignore_sigterm
        self.signals = []
        self.wait_calls = []
        self.terminated = False
        self.killed = False

    @property
    def returncode(self):
        return self._returncode

    def poll(self):
        return self._returncode

    def on_signal(self, sig):
        self.signals.append(sig)
        if sig == signal.SIGKILL or not self.ignore_sigterm:
            if self._returncode is None:
                self._returncode = -int(sig)

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self._returncode is None:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self._returncode

    def terminate(self):
        self.terminated = True
        self.on_signal(signal.SIGTERM)

    def kill(self):
        self.killed = True
        self.on_signal(signal.SIGKILL)


class ReleaseGateParallelTests(unittest.TestCase):
    def make_root(self, specs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        tests_dir = root / "tests"
        tests_dir.mkdir(parents=True)
        for relpath, size in specs:
            path = root / relpath
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"#" * size)
        return root

    def test_discover_and_shard_balanced_with_full_coverage(self):
        specs = [
            ("tests/test_a.py", 1000),
            ("tests/test_b.py", 900),
            ("tests/test_c.py", 800),
            ("tests/test_d.py", 700),
            ("tests/test_e.py", 100),
            ("tests/test_f.py", 50),
            ("tests/test_g.py", 20),
            ("tests/test_h_test.py", 10),
            ("tests/helper.py", 9999),
            ("tests/sub/test_nested.py", 300),
            ("tests/__pycache__/test_cached.py", 9999),
        ]
        root = self.make_root(specs)
        files = check_release.discover_test_files(root)
        expected = sorted(
            relpath
            for relpath, _ in specs
            if relpath.startswith("tests/")
            and "__pycache__" not in relpath
            and Path(relpath).name != "helper.py"
        )
        self.assertEqual(files, expected)

        shards = check_release.shard_test_files(root, files, 4)
        self.assertEqual(len(shards), 4)
        flat = [relpath for shard in shards for relpath in shard]
        self.assertEqual(sorted(flat), files)
        self.assertEqual(len(flat), len(set(flat)))
        self.assertTrue(all(shard for shard in shards))

        sizes = {relpath: (root / relpath).stat().st_size for relpath in files}
        loads = [sum(sizes[relpath] for relpath in shard) for shard in shards]
        self.assertLessEqual(max(loads) - min(loads), max(sizes.values()))

        one_per_shard = check_release.shard_test_files(root, files, len(files))
        self.assertEqual(len(one_per_shard), len(files))
        self.assertTrue(all(len(shard) == 1 for shard in one_per_shard))
        self.assertEqual(len(check_release.shard_test_files(root, files, 999)), len(files))
        self.assertEqual(check_release.shard_test_files(root, [], 4), [])

    def test_gate_workers_parsing(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ODAI_GATE_WORKERS", None)
            with mock.patch.object(check_release.os, "cpu_count", return_value=8):
                self.assertEqual(check_release.default_gate_workers(), 4)
                self.assertEqual(check_release.gate_workers(), 4)
            with mock.patch.object(check_release.os, "cpu_count", return_value=2):
                self.assertEqual(check_release.gate_workers(), 2)
            with mock.patch.object(check_release.os, "cpu_count", return_value=None):
                self.assertEqual(check_release.gate_workers(), 1)

            for raw, expected in (
                ("1", 1),
                ("3", 3),
                (" 2 ", 2),
                ("16", 16),
                ("17", 16),
                ("999", 16),
            ):
                with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": raw}):
                    self.assertEqual(check_release.gate_workers(), expected)

            with mock.patch.object(check_release.os, "cpu_count", return_value=8):
                for raw in ("0", "-2", "abc", "", "1.5"):
                    with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": raw}):
                        self.assertEqual(check_release.gate_workers(), 4)

    def test_workers_one_uses_original_serial_command(self):
        root = self.make_root([("tests/test_a.py", 10)])
        out, err = io.StringIO(), io.StringIO()
        completed = mock.Mock(returncode=0)
        base_env = {"BASE": "1", "SIGNIN_PANEL_DATA_DIR": "/base/data"}
        with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": "1"}):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "run", return_value=completed
                ) as run_mock:
                    with mock.patch.object(
                        check_release.subprocess, "Popen"
                    ) as popen_mock:
                        ok = check_release.run_backend_tests(
                            root, "/gate/python", base_env, 12, out, err
                        )
        self.assertTrue(ok)
        run_mock.assert_called_once()
        args, kwargs = run_mock.call_args
        self.assertEqual(
            args[0], ["/gate/python", "-m", "pytest", "tests", "-q"]
        )
        self.assertEqual(kwargs["env"], base_env)
        self.assertEqual(kwargs["timeout"], 12)
        popen_mock.assert_not_called()
        self.assertIn("backend tests ok", out.getvalue())
        self.assertIn("backend tests total", out.getvalue())

    def test_parallel_success_isolates_shard_envs_and_reports_timings(self):
        root = self.make_root(
            [
                ("tests/test_a.py", 500),
                ("tests/test_b.py", 400),
                ("tests/test_c.py", 300),
                ("tests/test_d.py", 200),
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        calls = []
        procs = []

        def fake_popen(cmd, **kwargs):
            self.assertTrue(Path(kwargs["env"]["SIGNIN_PANEL_DATA_DIR"]).is_dir())
            self.assertTrue(Path(kwargs["env"]["HOME"]).is_dir())
            calls.append((list(cmd), kwargs))
            proc = FakeProc(pid=6000 + len(procs), returncode=0)
            procs.append(proc)
            return proc

        base_env = {
            "BASE": "1",
            "SIGNIN_PANEL_DATA_DIR": "/base/data",
            "HOME": "/base/home",
        }
        with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": "2"}):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "Popen", side_effect=fake_popen
                ):
                    ok = check_release.run_backend_tests(
                        root, "/gate/python", base_env, 30, out, err
                    )

        self.assertTrue(ok, err.getvalue())
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(procs), 2)
        self.assertEqual(err.getvalue(), "")

        files = check_release.discover_test_files(root)
        assigned = []
        envs = []
        for cmd, kwargs in calls:
            self.assertEqual(cmd[:3], ["/gate/python", "-m", "pytest"])
            self.assertIn("-q", cmd)
            self.assertIn("-p", cmd)
            self.assertIn("no:cacheprovider", cmd)
            self.assertTrue(kwargs["start_new_session"])
            self.assertEqual(kwargs["cwd"], root)
            self.assertEqual(kwargs["env"]["BASE"], "1")
            shard_files = [arg for arg in cmd if arg.startswith("tests/")]
            assigned.extend(shard_files)
            envs.append(kwargs["env"])

        self.assertEqual(sorted(assigned), files)
        self.assertEqual(len(assigned), len(set(assigned)))
        self.assertNotEqual(
            envs[0]["SIGNIN_PANEL_DATA_DIR"], envs[1]["SIGNIN_PANEL_DATA_DIR"]
        )
        self.assertNotEqual(envs[0]["HOME"], envs[1]["HOME"])
        for env in envs:
            self.assertNotEqual(env["SIGNIN_PANEL_DATA_DIR"], "/base/data")
            self.assertNotEqual(env["HOME"], "/base/home")

        text = out.getvalue()
        self.assertIn("shard 1/2 ok", text)
        self.assertIn("shard 2/2 ok", text)
        self.assertIn("backend tests total", text)
        self.assertIn("backend tests ok", text)

    def test_parallel_shard_durations_use_individual_completion_times(self):
        root = self.make_root(
            [
                ("tests/test_a.py", 400),
                ("tests/test_b.py", 300),
                ("tests/test_c.py", 200),
                ("tests/test_d.py", 100),
            ]
        )
        out, err = io.StringIO(), io.StringIO()

        class FakeTime:
            def __init__(self):
                self.now = 0.0

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        fake_time = FakeTime()
        finish_offsets = iter([2.0, 5.0])
        procs = []

        class ClockedProc(FakeProc):
            def __init__(self, pid, finish_at):
                super().__init__(pid, returncode=None)
                self.finish_at = finish_at

            def poll(self):
                if self._returncode is None and fake_time.now >= self.finish_at:
                    self._returncode = 0
                return self._returncode

        def fake_popen(cmd, **kwargs):
            proc = ClockedProc(pid=5000 + len(procs), finish_at=fake_time.now + next(finish_offsets))
            procs.append(proc)
            return proc

        with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": "2"}):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "Popen", side_effect=fake_popen
                ):
                    with mock.patch.object(check_release, "time", fake_time):
                        ok = check_release.run_backend_tests(
                            root, "/gate/python", {}, 30, out, err
                        )

        self.assertTrue(ok, err.getvalue())
        self.assertEqual(len(procs), 2)
        text = out.getvalue()
        self.assertIn("shard 1/2 ok in 2.0s", text)
        self.assertIn("shard 2/2 ok in 5.0s", text)
        self.assertIn("backend tests total 5.0s", text)

    def test_nonzero_shard_blocks_and_reports_shard_and_files(self):
        root = self.make_root(
            [
                ("tests/test_a.py", 400),
                ("tests/test_b.py", 300),
                ("tests/test_c.py", 200),
                ("tests/test_d.py", 100),
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        calls = []
        results = iter([0, 1])

        def fake_popen(cmd, **kwargs):
            calls.append(list(cmd))
            return FakeProc(
                pid=7000 + len(calls), returncode=next(results)
            )

        with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": "2"}):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "Popen", side_effect=fake_popen
                ):
                    ok = check_release.run_backend_tests(
                        root, "/gate/python", {}, 30, out, err
                    )

        self.assertFalse(ok)
        error_text = err.getvalue()
        self.assertIn("shard 2/2 exited with 1", error_text)
        failed_files = [arg for arg in calls[1] if arg.startswith("tests/")]
        self.assertTrue(failed_files)
        for relpath in failed_files:
            self.assertIn(relpath, error_text)
        self.assertNotIn("backend tests ok", out.getvalue())
        self.assertIn("backend tests total", out.getvalue())

    def test_startup_failure_blocks_and_cleans_up_started_shards(self):
        root = self.make_root(
            [
                ("tests/test_a.py", 300),
                ("tests/test_b.py", 200),
                ("tests/test_c.py", 100),
            ]
        )
        out, err = io.StringIO(), io.StringIO()
        started = FakeProc(pid=8000)
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append(list(cmd))
            if len(calls) == 1:
                return started
            raise OSError("boom")

        with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": "2"}):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "Popen", side_effect=fake_popen
                ):
                    with mock.patch.object(
                        check_release.os,
                        "killpg",
                        side_effect=ProcessLookupError,
                    ):
                        ok = check_release.run_backend_tests(
                            root, "/gate/python", {}, 30, out, err
                        )

        self.assertFalse(ok)
        self.assertIsNotNone(started.returncode)
        self.assertTrue(started.terminated)
        error_text = err.getvalue()
        self.assertIn("shard 2/2 failed to start", error_text)
        self.assertIn("boom", error_text)
        failed_files = [arg for arg in calls[1] if arg.startswith("tests/")]
        self.assertTrue(failed_files)
        for relpath in failed_files:
            self.assertIn(relpath, error_text)
        self.assertNotIn("backend tests ok", out.getvalue())

    def test_total_timeout_kills_all_shards_including_stubborn(self):
        specs = [("tests/test_%d.py" % i, 100 - i * 10) for i in range(6)]
        root = self.make_root(specs)
        out, err = io.StringIO(), io.StringIO()
        procs = []
        procs_by_pid = {}
        kill_calls = []

        def fake_popen(cmd, **kwargs):
            self.assertTrue(kwargs["start_new_session"])
            proc = FakeProc(
                pid=9000 + len(procs),
                returncode=None,
                ignore_sigterm=(len(procs) == 0),
            )
            procs.append(proc)
            procs_by_pid[proc.pid] = proc
            return proc

        def fake_killpg(pid, sig):
            kill_calls.append((pid, sig))
            procs_by_pid[pid].on_signal(sig)

        started = time.monotonic()
        with mock.patch.dict(os.environ, {"ODAI_GATE_WORKERS": "3"}):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "Popen", side_effect=fake_popen
                ):
                    with mock.patch.object(
                        check_release.os, "killpg", side_effect=fake_killpg
                    ):
                        ok = check_release.run_backend_tests(
                            root, "/gate/python", {}, 0.02, out, err
                        )
        elapsed = time.monotonic() - started

        self.assertFalse(ok)
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(procs), 3)
        for proc in procs:
            self.assertIsNotNone(proc.returncode)
            self.assertIn((proc.pid, signal.SIGTERM), kill_calls)
        self.assertIn((procs[0].pid, signal.SIGKILL), kill_calls)

        error_text = err.getvalue()
        for index in range(1, 4):
            self.assertIn("shard %d/3 timed out" % index, error_text)
        self.assertNotIn("backend tests ok", out.getvalue())
        self.assertIn("backend tests total", out.getvalue())

        files = check_release.discover_test_files(root)
        for relpath in files:
            self.assertIn(relpath, error_text)


if __name__ == "__main__":
    unittest.main()
