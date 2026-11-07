import csv
import hashlib
import json
import pathlib
import secrets
import subprocess
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SOURCE = ROOT / "source-overlays/openmw/apps/openmw"


class RuntimeSocketTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = tempfile.TemporaryDirectory(prefix="ps5benchmark-build-")
        cls.binary = pathlib.Path(cls.build.name) / "runtime-fixture"
        subprocess.run([
            "c++", "-std=c++17", "-pthread", "-I", str(SOURCE),
            str(SOURCE / "ps5benchmark.cpp"),
            str(SOURCE / "ps5cpusampler.cpp"),
            str(ROOT / "tests/runtime/ps5benchmark-runtime-fixture.cpp"),
            "-ldl", "-lyaml-cpp", "-o", str(cls.binary),
        ], check=True)
        import sys
        sys.path.insert(0, str(ROOT / "tools"))
        from benchmark_client import BenchmarkClient, BenchmarkError
        cls.BenchmarkClient = BenchmarkClient
        cls.BenchmarkError = BenchmarkError

    @classmethod
    def tearDownClass(cls):
        cls.build.cleanup()

    def test_ui_actions_run_on_game_thread_and_ack_rejections(self):
        with tempfile.TemporaryDirectory(prefix="ps5benchmark-ui-") as directory:
            root = pathlib.Path(directory)
            token = secrets.token_hex(32)
            port = 19471
            (root / "benchmark.json").write_text(json.dumps({
                "version": 1, "enabled": True,
                "control": {"enabled": True, "bind": "127.0.0.1", "port": port, "token": token},
                "capture": {"enabled": True, "max_frames": 1000},
            }))
            process = subprocess.Popen([str(self.binary), str(root), "ui_action_success"],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            client = None
            try:
                deadline = time.monotonic() + 10
                while True:
                    if process.poll() is not None:
                        self.fail("runtime exited before listening")
                    try:
                        client = self.BenchmarkClient("127.0.0.1", port, token, timeout=2)
                        client.connect()
                        break
                    except OSError:
                        if client is not None:
                            client.close()
                        client = None
                        if time.monotonic() >= deadline:
                            self.fail("runtime control socket did not become ready")
                        time.sleep(0.05)
                initial = client.status()
                action = client.command("ui_action", action="menu")
                status = client.wait_for(
                    lambda value: value["last_command_id"] == action["id"],
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(status["last_command_error"], "")
                self.assertEqual((status["ready"], status["loaded_save"], status["capture_state"]),
                                 (initial["ready"], initial["loaded_save"], "idle"))
                invalid = client.command("ui_action", action="arbitrary")
                rejected = client.wait_for(
                    lambda value: value["last_command_id"] == invalid["id"],
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(rejected["last_command_error"], "invalid_action")
                self.assertEqual(rejected["capture_state"], "idle")
                failed = client.command("ui_action", action="settings_scripts")
                failed_status = client.wait_for(
                    lambda value: value["last_command_id"] == failed["id"],
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(failed_status["last_command_error"], "ui_action_failed")
                self.assertEqual(failed_status["loaded_save"], status["loaded_save"])
                screenshot = client.command("screenshot")
                screenshot_status = client.wait_for(
                    lambda value: value["last_command_id"] == screenshot["id"],
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(screenshot_status["last_command_error"], "")
                with self.assertRaises(self.BenchmarkError):
                    client.command("ui_action", action="settings")
                (root / "screenshot-encoding-done").touch()
                time.sleep(0.05)
                capture = client.command("new_game", run_id="ui-guard", duration_seconds=3600)
                active = client.wait_for(
                    lambda value: value["last_command_id"] == capture["id"]
                    and value["capture_state"] in ("waiting_world", "warming", "capturing"),
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertIn(active["capture_state"], ("waiting_world", "warming", "capturing"))
                with self.assertRaises(self.BenchmarkError):
                    client.command("ui_action", action="close_settings")

                client.command("quit")
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
            finally:
                if client is not None:
                    client.close()
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)

    def test_authenticated_capture_and_lifecycle_regressions(self):
        cases = [
            ("complete", 1000, "complete", "", 0.06, 0.15),
            ("overflow", 1, "incomplete", "", 0.06, 0.15),
            ("warmup_checkpoint", 1000, "complete", "warmup_checkpoint", 0.8, 0.15),
            ("manual_lease", 1000, "complete", "manual_lease", 0.06, 0.4),
            ("startup_lifecycle", 1000, "complete", "startup_lifecycle", 0.06, 0.15),
        ]
        for index, (name, capacity, expected, mode, warmup, duration) in enumerate(cases):
            with self.subTest(run=name), tempfile.TemporaryDirectory(prefix="ps5benchmark-run-") as directory:
                root = pathlib.Path(directory)
                (root / "saves").mkdir()
                (root / "scenarios").mkdir()
                (root / "saves/fixture.omwsave").write_bytes(b"fixture save")
                outside_save = root.with_name(root.name + "-outside.omwsave")
                outside_save.write_bytes(b"outside save")
                (root / "saves/escape.omwsave").symlink_to(outside_save)
                token = secrets.token_hex(32)
                port = 19137 + index
                startup = "idle.json" if name == "startup_lifecycle" else ""
                config = {
                    "version": 1, "enabled": True,
                    "control": {"enabled": True, "bind": "127.0.0.1", "port": port, "token": token},
                    "capture": {"enabled": True, "max_frames": capacity},
                    "startup_scenario": startup,
                }
                (root / "benchmark.json").write_text(json.dumps(config))
                events = [{"time": 0, "input": {"forward": 1 if name == "manual_lease" else 0}}]
                checkpoints = ([{"time": 0, "x": 11, "y": 22, "z": 33, "tolerance": 0.1}]
                               if name == "warmup_checkpoint" else [])
                scenario = {
                    "version": 1, "save": "fixture.omwsave", "warmup_seconds": warmup,
                    "duration_seconds": duration, "events": events, "checkpoints": checkpoints,
                }
                (root / "scenarios/idle.json").write_text(json.dumps(scenario))
                command = [str(self.binary), str(root)]
                if mode:
                    command.append(mode)
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                client = None
                try:
                    deadline = time.monotonic() + 10
                    while True:
                        if process.poll() is not None:
                            self.fail("runtime exited before listening")
                        bad = self.BenchmarkClient("127.0.0.1", port, "f" * 64, timeout=1)
                        try:
                            bad.connect()
                            with self.assertRaises(self.BenchmarkError):
                                bad.status()
                            break
                        except OSError:
                            time.sleep(0.05)
                        finally:
                            bad.close()
                        if time.monotonic() >= deadline:
                            self.fail("runtime control socket did not become ready")
                    client = self.BenchmarkClient("127.0.0.1", port, token, timeout=2)
                    client.connect()
                    if name == "complete":
                        before_escape_attempt = client.status()
                        escape_request = client.command("load_save", save="escape.omwsave")
                        rejected_escape = client.wait_for(
                            lambda value: value["last_command_id"] == escape_request["id"],
                            deadline=time.monotonic() + 5, poll_interval=0.02,
                        )
                        self.assertEqual(rejected_escape["last_command_error"], "save_not_found")
                        self.assertEqual(rejected_escape["loaded_save"], before_escape_attempt["loaded_save"])
                        self.assertEqual(rejected_escape["ready"], before_escape_attempt["ready"])

                    if name == "startup_lifecycle":
                        status = client.wait_for(
                            lambda value: value["capture_state"] in ("complete", "incomplete", "error"),
                            deadline=time.monotonic() + 10, poll_interval=0.02,
                        )
                        self.assertEqual(status["capture_state"], "complete", status)
                        startup_run = status["run_id"]
                        client.command("load_save", save="fixture.omwsave")
                        loaded = client.wait_for(
                            lambda value: value["ready"] and value["capture_state"] == "idle",
                            deadline=time.monotonic() + 5, poll_interval=0.02,
                        )
                        self.assertEqual(loaded["loaded_save"], "fixture.omwsave")
                        run_id = startup_run
                    else:
                        self.assertFalse(client.status()["ready"])
                        client.command("load_save", save="fixture.omwsave")
                        client.wait_for(lambda status: status["ready"], deadline=time.monotonic() + 5,
                                        poll_interval=0.02)
                        if name == "manual_lease":
                            client.command("input_state", input={"forward": -1}, lease_ms=80)
                        client.command("run_scenario", scenario="idle.json", run_id="test-" + name)
                        if name == "warmup_checkpoint":
                            (root / "checkpoint-run-start").touch()
                        if name == "manual_lease":
                            (root / "manual-run-start").touch()
                        status = client.wait_for(
                            lambda value: value["capture_state"] in ("complete", "incomplete", "error"),
                            deadline=time.monotonic() + 10, poll_interval=0.02,
                        )
                        self.assertEqual(status["capture_state"], expected, status)
                        run_id = "test-" + name

                    run = root / "runs" / run_id
                    manifest = json.loads((run / "manifest.json").read_text())
                    csv_path = run / "frames.csv"
                    with csv_path.open(newline="") as capture:
                        rows = list(csv.DictReader(capture))
                    self.assertEqual(len(rows), manifest["frame_count"])
                    self.assertEqual(manifest["frame_capacity"], capacity)
                    self.assertEqual(manifest["frames_file"], "frames.csv")
                    self.assertEqual(hashlib.sha256(csv_path.read_bytes()).hexdigest(), manifest["frames_sha256"])
                    self.assertTrue(rows)
                    for row in rows:
                        self.assertGreater(int(row["outer_interval_ns"]), 0)
                        self.assertGreater(int(row["limiter_ns"]), 0)
                        expected_x = 99.0 if name == "warmup_checkpoint" else 11.0
                        self.assertEqual((float(row["player_x"]), float(row["player_y"]), float(row["player_z"])),
                                         (expected_x, 22.0, 33.0))
                    if expected == "complete":
                        self.assertGreaterEqual(len(rows), 5)
                    else:
                        self.assertEqual(len(rows), 1)
                        self.assertIn("overflow", status["error"])
                    client.command("quit")
                    stdout, stderr = process.communicate(timeout=10)
                    self.assertEqual(process.returncode, 0, (stdout, stderr))
                finally:
                    if client is not None:
                        client.close()
                    if process.poll() is None:
                        process.terminate()
                        process.communicate(timeout=5)
                    if outside_save.exists():
                        outside_save.unlink()


    def test_new_game_completion_and_presentation_evidence(self):
        with tempfile.TemporaryDirectory(prefix="ps5benchmark-newgame-") as directory:
            root = pathlib.Path(directory)
            (root / "saves").mkdir()
            (root / "scenarios").mkdir()
            token = secrets.token_hex(32)
            port = 19371
            (root / "benchmark.json").write_text(json.dumps({
                "version": 1, "enabled": True,
                "control": {"enabled": True, "bind": "127.0.0.1", "port": port, "token": token},
                "capture": {"enabled": True, "max_frames": 1000},
            }))
            process = subprocess.Popen([str(self.binary), str(root), "new_game_present"],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            client = None
            try:
                deadline = time.monotonic() + 10
                while True:
                    if process.poll() is not None:
                        self.fail("runtime exited before listening")
                    try:
                        client = self.BenchmarkClient("127.0.0.1", port, token, timeout=2)
                        client.connect()
                        break
                    except OSError:
                        if client is not None:
                            client.close()
                        client = None
                        if time.monotonic() >= deadline:
                            self.fail("runtime control socket did not become ready")
                        time.sleep(0.05)
                with self.assertRaises(self.BenchmarkError):
                    client.command("new_game", run_id="invalid-duration", duration_seconds=0)
                reply = client.command("new_game", run_id="new-game-presents", duration_seconds=0.06)
                status = client.wait_for(
                    lambda value: value["last_command_id"] == reply["id"]
                    and value["capture_state"] in ("complete", "incomplete", "error"),
                    deadline=time.monotonic() + 10, poll_interval=0.02,
                )
                self.assertEqual(status["capture_state"], "complete", status)
                run = root / "runs" / "new-game-presents"
                manifest = json.loads((run / "manifest.json").read_text())
                self.assertEqual(manifest["capture_source"], "new_game")
                self.assertEqual(manifest["run_id"], "new-game-presents")
                self.assertEqual(manifest["requested_duration_seconds"], 0.06)
                self.assertGreaterEqual(manifest["duration_ns"], 60_000_000)
                self.assertGreater(manifest["present_count"], 0)
                self.assertGreater(manifest["present_errors"], 0)
                with (run / "frames.csv").open(newline="") as capture:
                    rows = list(csv.DictReader(capture))
                self.assertTrue(rows)
                self.assertEqual(int(rows[0]["scenario_time_ns"]), 0)
                self.assertEqual(manifest["present_evidence"], "egl_swap_completion")
                self.assertIn("present_count", rows[0])
                self.assertIn("swap_ns", rows[0])
                self.assertTrue(any(int(row["present_count"]) for row in rows))
                self.assertTrue(any(int(row["present_errors"]) for row in rows))
                swap_total = sum(int(row["swap_ns"]) for row in rows)
                self.assertEqual(
                    swap_total,
                    manifest["present_count"] * 123 + manifest["present_errors"] * 456,
                )
                self.assertEqual(manifest["frame_count"], len(rows))
                duplicate = client.command("new_game", run_id="new-game-presents", duration_seconds=5)
                duplicate_status = client.wait_for(
                    lambda value: value["last_command_id"] == duplicate["id"]
                    and value["capture_state"] == "error",
                    deadline=time.monotonic() + 5, poll_interval=0.02,
                )
                self.assertEqual(duplicate_status["last_command_error"], "run_id_exists")
                self.assertEqual(json.loads((run / "manifest.json").read_text()), manifest)
                client.command("quit")
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
            finally:
                if client is not None:
                    client.close()
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)


    def test_socket_interruptions_preserve_new_game_capture_protocol(self):
        with tempfile.TemporaryDirectory(prefix="ps5benchmark-eintr-") as directory:
            root = pathlib.Path(directory)
            (root / "saves").mkdir()
            (root / "scenarios").mkdir()
            token = secrets.token_hex(32)
            port = 19373
            (root / "benchmark.json").write_text(json.dumps({
                "version": 1, "enabled": True,
                "control": {"enabled": True, "bind": "127.0.0.1", "port": port, "token": token},
                "capture": {"enabled": True, "max_frames": 1000},
            }))
            process = subprocess.Popen([str(self.binary), str(root), "socket_interruptions"],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            client = None
            try:
                deadline = time.monotonic() + 10
                while True:
                    if process.poll() is not None:
                        self.fail("runtime exited before listening")
                    try:
                        client = self.BenchmarkClient("127.0.0.1", port, token, timeout=2)
                        client.connect()
                        break
                    except OSError:
                        if client is not None:
                            client.close()
                        client = None
                        if time.monotonic() >= deadline:
                            self.fail("runtime control socket did not become ready")
                        time.sleep(0.05)

                reply = client.command("new_game", run_id="socket-interruptions", duration_seconds=0.06)
                status = client.wait_for(
                    lambda value: value["last_command_id"] == reply["id"]
                    and value["capture_state"] in ("complete", "incomplete", "error"),
                    deadline=time.monotonic() + 10, poll_interval=0.02,
                )
                self.assertEqual(status["capture_state"], "complete", status)
                run = root / "runs" / "socket-interruptions"
                manifest = json.loads((run / "manifest.json").read_text())
                self.assertEqual(manifest["capture_source"], "new_game")
                self.assertEqual(manifest["run_id"], "socket-interruptions")
                with (run / "frames.csv").open(newline="") as capture:
                    rows = list(csv.DictReader(capture))
                self.assertEqual(manifest["frame_count"], len(rows))
                self.assertTrue(rows)

                client.command("quit")
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
            finally:
                if client is not None:
                    client.close()
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)

    def test_new_game_callback_failure_is_published(self):
        with tempfile.TemporaryDirectory(prefix="ps5benchmark-newgame-failure-") as directory:
            root = pathlib.Path(directory)
            (root / "saves").mkdir()
            (root / "scenarios").mkdir()
            token = secrets.token_hex(32)
            port = 19372
            (root / "benchmark.json").write_text(json.dumps({
                "version": 1, "enabled": True,
                "control": {"enabled": True, "bind": "127.0.0.1", "port": port, "token": token},
                "capture": {"enabled": True, "max_frames": 1000},
            }))
            process = subprocess.Popen([str(self.binary), str(root), "new_game_failure"],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            client = None
            try:
                deadline = time.monotonic() + 10
                while True:
                    if process.poll() is not None:
                        self.fail("runtime exited before listening")
                    try:
                        client = self.BenchmarkClient("127.0.0.1", port, token, timeout=2)
                        client.connect()
                        break
                    except OSError:
                        if client is not None:
                            client.close()
                        client = None
                        if time.monotonic() >= deadline:
                            self.fail("runtime control socket did not become ready")
                        time.sleep(0.05)
                reply = client.command("new_game", run_id="new-game-fails", duration_seconds=5)
                status = client.wait_for(
                    lambda value: value["last_command_id"] == reply["id"]
                    and value["capture_state"] == "error",
                    deadline=time.monotonic() + 5, poll_interval=0.02,
                )
                self.assertEqual(status["last_command_error"], "new_game_callback_failed")
                client.command("quit")
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
            finally:
                if client is not None:
                    client.close()
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)
    def test_new_game_and_scenario_reject_pending_screenshot_encoding(self):
        with tempfile.TemporaryDirectory(prefix="ps5benchmark-screenshot-order-") as directory:
            root = pathlib.Path(directory)
            (root / "saves").mkdir()
            (root / "scenarios").mkdir()
            (root / "saves/fixture.omwsave").write_bytes(b"fixture save")
            (root / "scenarios/idle.json").write_text(json.dumps({
                "version": 1, "save": "fixture.omwsave", "warmup_seconds": 0,
                "duration_seconds": 0.06, "events": [{"time": 0, "input": {"forward": 0}}],
                "checkpoints": [],
            }))
            token = secrets.token_hex(32)
            port = 19372
            (root / "benchmark.json").write_text(json.dumps({
                "version": 1, "enabled": True,
                "control": {"enabled": True, "bind": "127.0.0.1", "port": port, "token": token},
                "capture": {"enabled": True, "max_frames": 1000},
            }))
            process = subprocess.Popen(
                [str(self.binary), str(root), "screenshot_capture_order"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            client = None
            try:
                deadline = time.monotonic() + 10
                while True:
                    if process.poll() is not None:
                        self.fail("runtime exited before listening")
                    try:
                        client = self.BenchmarkClient("127.0.0.1", port, token, timeout=2)
                        client.connect()
                        break
                    except OSError:
                        if client is not None:
                            client.close()
                        client = None
                        if time.monotonic() >= deadline:
                            self.fail("runtime control socket did not become ready")
                        time.sleep(0.05)

                client.command("load_save", save="fixture.omwsave")
                client.wait_for(lambda value: value["ready"], deadline=time.monotonic() + 5,
                                poll_interval=0.02)
                screenshot = client.command("screenshot")
                client.wait_for(lambda value: value["last_command_id"] == screenshot["id"],
                                deadline=time.monotonic() + 5, poll_interval=0.02)
                scenario = client.command("run_scenario", scenario="idle.json", run_id="scenario-pending")
                rejected = client.wait_for(
                    lambda value: value["last_command_id"] == scenario["id"]
                    and value["last_command_error"] == "screenshot_active",
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(rejected["capture_state"], "idle")
                self.assertFalse(rejected["completed"])

                (root / "screenshot-encoding-done").touch()
                scenario = client.command("run_scenario", scenario="idle.json", run_id="scenario-after")
                status = client.wait_for(
                    lambda value: value["last_command_id"] == scenario["id"]
                    and value["run_id"] == "scenario-after"
                    and value["capture_state"] in ("complete", "incomplete", "error"),
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(status["capture_state"], "complete", status)
                self.assertEqual(status["run_id"], "scenario-after")

                (root / "screenshot-encoding-done").unlink()
                screenshot = client.command("screenshot")
                client.wait_for(lambda value: value["last_command_id"] == screenshot["id"],
                                deadline=time.monotonic() + 5, poll_interval=0.02)
                new_game = client.command("new_game", run_id="new-game-pending", duration_seconds=0.06)
                rejected = client.wait_for(
                    lambda value: value["last_command_id"] == new_game["id"]
                    and value["last_command_error"] == "screenshot_active",
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(rejected["capture_state"], "complete")
                self.assertFalse((root / "runs/new-game-pending").exists())

                (root / "screenshot-encoding-done").touch()
                new_game = client.command("new_game", run_id="new-game-after", duration_seconds=0.06)
                status = client.wait_for(
                    lambda value: value["last_command_id"] == new_game["id"]
                    and value["run_id"] == "new-game-after"
                    and value["capture_state"] in ("complete", "incomplete", "error"),
                    deadline=time.monotonic() + 5, poll_interval=0.02)
                self.assertEqual(status["capture_state"], "complete", status)
                self.assertEqual(status["run_id"], "new-game-after")
                self.assertGreater(json.loads((root / "runs/new-game-after/manifest.json").read_text())["frame_count"], 0)
                client.command("quit")
                stdout, stderr = process.communicate(timeout=10)
                self.assertEqual(process.returncode, 0, (stdout, stderr))
            finally:
                if client is not None:
                    client.close()
                if process.poll() is None:
                    process.terminate()
                    process.communicate(timeout=5)

if __name__ == "__main__":
    unittest.main()
