import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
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

        many_shards = check_release.shard_test_files(root, files, 40)
        self.assertEqual(len(many_shards), len(files))
        self.assertTrue(all(len(shard) == 1 for shard in many_shards))
        self.assertEqual(len(check_release.shard_test_files(root, files, 999)), len(files))
        self.assertEqual(check_release.shard_test_files(root, [], 4), [])

    def test_gate_workers_and_shards_per_worker_parsing(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ODAI_GATE_WORKERS", None)
            os.environ.pop("ODAI_GATE_SHARDS_PER_WORKER", None)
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

            self.assertEqual(check_release.gate_shards_per_worker(), 4)
            for raw, expected in (
                ("1", 1),
                ("3", 3),
                (" 2 ", 2),
                ("16", 16),
                ("17", 16),
                ("999", 16),
            ):
                with mock.patch.dict(
                    os.environ, {"ODAI_GATE_SHARDS_PER_WORKER": raw}
                ):
                    self.assertEqual(
                        check_release.gate_shards_per_worker(), expected
                    )
            for raw in ("0", "-2", "abc", "", "1.5"):
                with mock.patch.dict(
                    os.environ, {"ODAI_GATE_SHARDS_PER_WORKER": raw}
                ):
                    self.assertEqual(check_release.gate_shards_per_worker(), 4)

    def test_workers_one_uses_original_serial_command(self):
        root = self.make_root([("tests/test_a.py", 10)])
        out, err = io.StringIO(), io.StringIO()
        completed = mock.Mock(returncode=0)
        base_env = {"BASE": "1", "SIGNIN_PANEL_DATA_DIR": "/base/data"}
        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "1", "ODAI_GATE_SHARDS_PER_WORKER": "4"},
        ):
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
        self.assertIn("workers=1, serial", out.getvalue())

    def test_dynamic_queue_steals_work_and_covers_every_file_once(self):
        specs = [("tests/test_%d.py" % i, 700 - i * 40) for i in range(8)]
        root = self.make_root(specs)
        files = check_release.discover_test_files(root)
        out, err = io.StringIO(), io.StringIO()

        class FakeTime:
            def __init__(self):
                self.now = 0.0

            def monotonic(self):
                return self.now

            def sleep(self, seconds):
                self.now += seconds

        fake_time = FakeTime()
        durations = [0.2, 1.0, 0.1, 0.1]
        starts = []
        finishes = []
        calls = []

        class TimedProc(FakeProc):
            def __init__(self, pid, finish_at):
                super().__init__(pid, returncode=None)
                self.finish_at = finish_at

            def poll(self):
                if self._returncode is None and fake_time.now >= self.finish_at:
                    self._returncode = 0
                return self._returncode

        envs = []

        def fake_popen(cmd, **kwargs):
            index = len(calls)
            self.assertTrue(Path(kwargs["env"]["SIGNIN_PANEL_DATA_DIR"]).is_dir())
            self.assertTrue(Path(kwargs["env"]["HOME"]).is_dir())
            self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(kwargs["env"]["BASE"], "1")
            calls.append(list(cmd))
            envs.append(kwargs["env"])
            starts.append(fake_time.now)
            finish_at = fake_time.now + durations[index]
            finishes.append(finish_at)
            return TimedProc(pid=6000 + index, finish_at=finish_at)

        base_env = {
            "BASE": "1",
            "SIGNIN_PANEL_DATA_DIR": "/base/data",
            "HOME": "/base/home",
        }
        with mock.patch.dict(
            os.environ,
            {
                "ODAI_GATE_WORKERS": "2",
                "ODAI_GATE_SHARDS_PER_WORKER": "2",
            },
        ):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.subprocess, "Popen", side_effect=fake_popen
                ):
                    with mock.patch.object(check_release, "time", fake_time):
                        ok = check_release.run_backend_tests(
                            root, "/gate/python", base_env, 30, out, err
                        )

        self.assertTrue(ok, err.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(calls), 4)
        assigned = []
        for cmd in calls:
            self.assertEqual(cmd[:3], ["/gate/python", "-m", "pytest"])
            self.assertIn("-q", cmd)
            self.assertIn("-p", cmd)
            self.assertIn("no:cacheprovider", cmd)
            assigned.extend([arg for arg in cmd if arg.startswith("tests/")])
        self.assertEqual(sorted(assigned), files)
        self.assertEqual(len(assigned), len(set(assigned)))

        # Shard 1 finishes first while shard 2 is still running; its slot
        # immediately steals the next pending shards.
        self.assertGreaterEqual(starts[2], finishes[0])
        self.assertLess(starts[2], finishes[1])
        self.assertLess(starts[3], finishes[1])

        data_dirs = [env["SIGNIN_PANEL_DATA_DIR"] for env in envs]
        homes = [env["HOME"] for env in envs]
        self.assertEqual(len(data_dirs), len(set(data_dirs)))
        self.assertEqual(len(homes), len(set(homes)))
        self.assertNotIn("/base/data", data_dirs)
        self.assertNotIn("/base/home", homes)

        text = out.getvalue()
        self.assertIn("[gate] shard 1/4 ok in 0.2s", text)
        self.assertIn("[gate] shard 2/4 ok in 1.0s", text)
        self.assertIn("[gate] shard 3/4 ok in 0.1s", text)
        self.assertIn("[gate] shard 4/4 ok in 0.1s", text)
        self.assertIn("workers=2", text)
        self.assertIn("shards=4", text)
        self.assertIn("files=8", text)
        self.assertIn("backend tests total 1.0s", text)
        self.assertIn("backend tests ok", text)

    def test_parallel_shard_count_is_workers_times_four_and_capped_by_files(self):
        for file_count, workers, expected_shards in ((20, 2, 8), (3, 4, 3)):
            with self.subTest(files=file_count, workers=workers):
                root = self.make_root(
                    [("tests/test_%02d.py" % i, 100 + i) for i in range(file_count)]
                )
                out, err = io.StringIO(), io.StringIO()
                calls = []

                def fake_popen(cmd, **kwargs):
                    calls.append(list(cmd))
                    return FakeProc(pid=6500 + len(calls), returncode=0)

                with mock.patch.dict(
                    os.environ,
                    {
                        "ODAI_GATE_WORKERS": str(workers),
                        "ODAI_GATE_SHARDS_PER_WORKER": "4",
                    },
                ):
                    with mock.patch.object(
                        check_release,
                        "check_pytest_available",
                        return_value=(True, ""),
                    ):
                        with mock.patch.object(
                            check_release.subprocess,
                            "Popen",
                            side_effect=fake_popen,
                        ):
                            ok = check_release.run_backend_tests(
                                root, "/gate/python", {}, 30, out, err
                            )
                self.assertTrue(ok, err.getvalue())
                self.assertEqual(len(calls), expected_shards)
                assigned = [
                    arg for cmd in calls for arg in cmd if arg.startswith("tests/")
                ]
                self.assertEqual(sorted(assigned), check_release.discover_test_files(root))
                self.assertEqual(len(assigned), len(set(assigned)))
                self.assertIn("shards=%d" % expected_shards, out.getvalue())
                self.assertIn("files=%d" % file_count, out.getvalue())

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
        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "1"},
        ):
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
            self.assertEqual(kwargs["env"]["PYTHONDONTWRITEBYTECODE"], "1")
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
            proc = ClockedProc(
                pid=5000 + len(procs),
                finish_at=fake_time.now + next(finish_offsets),
            )
            procs.append(proc)
            return proc

        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "1"},
        ):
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
            return FakeProc(pid=7000 + len(calls), returncode=next(results))

        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "1"},
        ):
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

    def test_failed_shard_blocks_kills_other_active_shards_and_reports_files(self):
        specs = [("tests/test_%d.py" % i, 600 - i * 50) for i in range(6)]
        root = self.make_root(specs)
        out, err = io.StringIO(), io.StringIO()
        calls = []
        procs = []

        def fake_popen(cmd, **kwargs):
            calls.append(list(cmd))
            proc = FakeProc(
                pid=7500 + len(procs),
                returncode=1 if not procs else None,
            )
            procs.append(proc)
            return proc

        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "2"},
        ):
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
        self.assertEqual(len(calls), 2)
        self.assertTrue(procs[1].terminated)
        self.assertIsNotNone(procs[1].returncode)
        error_text = err.getvalue()
        self.assertIn("shard 1/4 exited with 1", error_text)
        failed_files = [arg for arg in calls[0] if arg.startswith("tests/")]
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

        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "1"},
        ):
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
        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "3", "ODAI_GATE_SHARDS_PER_WORKER": "1"},
        ):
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

    def test_precompile_bytecode_writes_cache_for_app_deploy_tests(self):
        root = self.make_root([("tests/test_a.py", 10), ("tests/helper.py", 5)])
        (root / "app").mkdir()
        (root / "app" / "__init__.py").write_text("", encoding="utf-8")
        (root / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
        (root / "deploy").mkdir()
        (root / "deploy" / "tool.py").write_text("TOOL = 1\n", encoding="utf-8")
        (root / "README.txt").write_text("not python\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        ok = check_release.precompile_bytecode(root, out, err)
        self.assertTrue(ok)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("precompile ok: 5 files", out.getvalue())
        self.assertTrue(list((root / "app" / "__pycache__").glob("*.pyc")))
        self.assertTrue(list((root / "deploy" / "__pycache__").glob("*.pyc")))
        self.assertTrue(list((root / "tests" / "__pycache__").glob("*.pyc")))

    def test_precompile_readonly_warning_does_not_block_tests(self):
        specs = [("tests/test_%d.py" % i, 100 + i) for i in range(4)]
        root = self.make_root(specs)
        (root / "app").mkdir()
        (root / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(
            check_release.py_compile,
            "compile",
            side_effect=PermissionError("read-only release"),
        ):
            result = check_release.precompile_bytecode(root, out, err)
        self.assertFalse(result)
        warning_text = err.getvalue()
        self.assertIn("warning", warning_text)
        self.assertIn("read-only release", warning_text)
        self.assertIn("continuing", warning_text)
        self.assertIn("5/5 files", warning_text)

        out2, err2 = io.StringIO(), io.StringIO()
        calls = []

        def fake_popen(cmd, **kwargs):
            calls.append(list(cmd))
            return FakeProc(pid=9200 + len(calls), returncode=0)

        with mock.patch.dict(
            os.environ,
            {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "4"},
        ):
            with mock.patch.object(
                check_release, "check_pytest_available", return_value=(True, "")
            ):
                with mock.patch.object(
                    check_release.py_compile,
                    "compile",
                    side_effect=PermissionError("read-only release"),
                ):
                    with mock.patch.object(
                        check_release.subprocess, "Popen", side_effect=fake_popen
                    ):
                        ok = check_release.run_backend_tests(
                            root, "/gate/python", {}, 30, out2, err2
                        )
        self.assertTrue(ok, err2.getvalue())
        self.assertEqual(len(calls), 4)
        self.assertIn("warning", err2.getvalue())
        self.assertIn("precompile", err2.getvalue())
        self.assertIn("backend tests ok", out2.getvalue())

    def test_precompile_syntax_error_warns_and_keeps_going(self):
        root = self.make_root([("tests/test_bad.py", 1)])
        (root / "tests" / "test_bad.py").write_text("def broken(:\n", encoding="utf-8")
        (root / "app").mkdir()
        (root / "app" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        ok = check_release.precompile_bytecode(root, out, err)
        self.assertFalse(ok)
        warning_text = err.getvalue()
        self.assertIn("warning", warning_text)
        self.assertIn("tests/test_bad.py", warning_text)
        self.assertIn("1/2 files", warning_text)
        self.assertTrue(list((root / "app" / "__pycache__").glob("*.pyc")))


class ReleaseGateOrchestrationTests(unittest.TestCase):
    def test_run_gate_runs_import_in_parallel_with_independent_envs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out, err = io.StringIO(), io.StringIO()
            barrier = threading.Barrier(2, timeout=3)
            calls = []
            seen = {}
            lock = threading.Lock()

            def fake_tests(gate_root, python, env, timeout, gate_out, gate_err):
                with lock:
                    seen["tests_data"] = env["SIGNIN_PANEL_DATA_DIR"]
                    seen["tests_home"] = env["HOME"]
                    seen["tests_dirs"] = (
                        Path(env["SIGNIN_PANEL_DATA_DIR"]).is_dir(),
                        Path(env["HOME"]).is_dir(),
                    )
                    seen["tests_no_bytecode"] = env.get("PYTHONDONTWRITEBYTECODE")
                barrier.wait()
                with lock:
                    calls.append("tests")
                print("[gate] backend tests ok", file=gate_out, flush=True)
                return True

            def fake_import(gate_root, python, env, gate_out, gate_err):
                with lock:
                    seen["import_data"] = env["SIGNIN_PANEL_DATA_DIR"]
                    seen["import_home"] = env["HOME"]
                    seen["import_dirs"] = (
                        Path(env["SIGNIN_PANEL_DATA_DIR"]).is_dir(),
                        Path(env["HOME"]).is_dir(),
                    )
                    seen["import_no_bytecode"] = env.get("PYTHONDONTWRITEBYTECODE")
                barrier.wait()
                with lock:
                    calls.append("import")
                print("import app.main ok", file=gate_out, flush=True)
                return True

            with mock.patch.dict(
                os.environ,
                {"ODAI_GATE_WORKERS": "2", "ODAI_GATE_SHARDS_PER_WORKER": "4"},
            ):
                with mock.patch.object(
                    check_release, "verify_frontend", return_value=True
                ):
                    with mock.patch.object(
                        check_release, "gate_python", return_value="/gate/python"
                    ):
                        with mock.patch.object(
                            check_release, "gate_timeout", return_value=30
                        ):
                            with mock.patch.object(
                                check_release,
                                "run_backend_tests",
                                side_effect=fake_tests,
                            ):
                                with mock.patch.object(
                                    check_release,
                                    "run_import_check",
                                    side_effect=fake_import,
                                ):
                                    rc = check_release.run_gate(
                                        root, out=out, err=err
                                    )

        self.assertEqual(rc, 0, out.getvalue() + err.getvalue())
        self.assertEqual(sorted(calls), ["import", "tests"])
        self.assertTrue(all(seen["tests_dirs"]))
        self.assertTrue(all(seen["import_dirs"]))
        self.assertNotEqual(seen["tests_data"], seen["import_data"])
        self.assertNotEqual(seen["tests_home"], seen["import_home"])
        self.assertEqual(seen["tests_no_bytecode"], "1")
        self.assertEqual(seen["import_no_bytecode"], "1")
        text = out.getvalue()
        self.assertIn("backend tests ok", text)
        self.assertIn("import app.main ok", text)
        self.assertIn("[gate] PASS", text)
        self.assertEqual(err.getvalue(), "")

    def test_run_gate_parallel_requires_both_tests_and_import_to_pass(self):
        for tests_ok, import_ok in ((True, False), (False, True), (False, False)):
            with self.subTest(tests_ok=tests_ok, import_ok=import_ok):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    out, err = io.StringIO(), io.StringIO()
                    calls = []

                    def fake_tests(*args, **kwargs):
                        calls.append("tests")
                        return tests_ok

                    def fake_import(gate_root, python, env, gate_out, gate_err):
                        calls.append("import")
                        if not import_ok:
                            print("import gate failed: boom", file=gate_err)
                        return import_ok

                    with mock.patch.dict(
                        os.environ,
                        {
                            "ODAI_GATE_WORKERS": "2",
                            "ODAI_GATE_SHARDS_PER_WORKER": "4",
                        },
                    ):
                        with mock.patch.object(
                            check_release, "verify_frontend", return_value=True
                        ):
                            with mock.patch.object(
                                check_release,
                                "gate_python",
                                return_value="/gate/python",
                            ):
                                with mock.patch.object(
                                    check_release, "gate_timeout", return_value=30
                                ):
                                    with mock.patch.object(
                                        check_release,
                                        "run_backend_tests",
                                        side_effect=fake_tests,
                                    ):
                                        with mock.patch.object(
                                            check_release,
                                            "run_import_check",
                                            side_effect=fake_import,
                                        ):
                                            rc = check_release.run_gate(
                                                root, out=out, err=err
                                            )
                self.assertEqual(rc, 1)
                self.assertEqual(sorted(calls), ["import", "tests"])
                self.assertNotIn("[gate] PASS", out.getvalue())
                if not import_ok:
                    self.assertIn("import gate failed: boom", err.getvalue())

    def test_run_gate_serial_keeps_sequential_order_and_short_circuit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calls = []
            out, err = io.StringIO(), io.StringIO()

            def fake_tests(gate_root, python, env, timeout, gate_out, gate_err):
                calls.append("tests")
                print("backend tests ok", file=gate_out, flush=True)
                return True

            def fake_import(gate_root, python, env, gate_out, gate_err):
                calls.append("import")
                print("import app.main ok", file=gate_out, flush=True)
                return True

            with mock.patch.dict(
                os.environ,
                {"ODAI_GATE_WORKERS": "1", "ODAI_GATE_SHARDS_PER_WORKER": "4"},
            ):
                with mock.patch.object(
                    check_release, "verify_frontend", return_value=True
                ):
                    with mock.patch.object(
                        check_release, "gate_python", return_value="/gate/python"
                    ):
                        with mock.patch.object(
                            check_release, "gate_timeout", return_value=30
                        ):
                            with mock.patch.object(
                                check_release,
                                "run_backend_tests",
                                side_effect=fake_tests,
                            ):
                                with mock.patch.object(
                                    check_release,
                                    "run_import_check",
                                    side_effect=fake_import,
                                ):
                                    rc = check_release.run_gate(
                                        root, out=out, err=err
                                    )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["tests", "import"])
            self.assertIn("[gate] PASS", out.getvalue())

            calls.clear()
            out2, err2 = io.StringIO(), io.StringIO()

            def failing_tests(gate_root, python, env, timeout, gate_out, gate_err):
                calls.append("tests")
                return False

            with mock.patch.dict(
                os.environ,
                {"ODAI_GATE_WORKERS": "1", "ODAI_GATE_SHARDS_PER_WORKER": "4"},
            ):
                with mock.patch.object(
                    check_release, "verify_frontend", return_value=True
                ):
                    with mock.patch.object(
                        check_release, "gate_python", return_value="/gate/python"
                    ):
                        with mock.patch.object(
                            check_release, "gate_timeout", return_value=30
                        ):
                            with mock.patch.object(
                                check_release,
                                "run_backend_tests",
                                side_effect=failing_tests,
                            ):
                                with mock.patch.object(
                                    check_release,
                                    "run_import_check",
                                    side_effect=fake_import,
                                ):
                                    rc = check_release.run_gate(
                                        root, out=out2, err=err2
                                    )
            self.assertEqual(rc, 1)
            self.assertEqual(calls, ["tests"])
            self.assertNotIn("[gate] PASS", out2.getvalue())


if __name__ == "__main__":
    unittest.main()
