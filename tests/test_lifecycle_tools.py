import ftplib
import importlib.util
import json
from pathlib import Path
import socket
import socketserver
import sys
import tempfile
import threading
import types
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / 'tools'
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT / 'tests'))
import benchmark_launcher
from test_benchmark_launcher import response
from test_benchmark_host import ControlSocketFixture
from benchmark_client import BenchmarkError, FTPStorage, discover_active_title_mount


def load_script(name, module_name):
    spec = importlib.util.spec_from_file_location(module_name, TOOLS / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load_script('run-benchmark.py', 'run_benchmark_lifecycle_tests')
console_game = load_script('console-game.py', 'console_game_lifecycle_tests')


class LifecycleTimeline:
    def __init__(self, statuses, events):
        self.statuses = list(statuses)
        self.events = events
        self.requests = []
        owner = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                command = self.rfile.readline(128).decode('ascii').strip()
                owner.requests.append(command)
                if command == 'STATUS':
                    running, pid = owner.statuses.pop(0)
                    reply = response(command, running=running, pid=pid)
                    owner.events.append(('lifecycle_status', len(owner.requests), running))
                elif command == 'LAUNCH':
                    reply = response(command)
                    owner.events.append(('lifecycle_launch',))
                else:
                    raise AssertionError(f'unexpected lifecycle command: {command}')
                self.wfile.write(json.dumps(reply).encode('ascii') + bytes((10,)))

        self.server = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class _ActiveMountStorage:
    class Storage:
        def __init__(self, listings):
            self.listings = listings

        def list_names(self, path):
            result = self.listings[path]
            if isinstance(result, Exception):
                raise result
            return result


class RunnerMountSelectionTests(unittest.TestCase):
    def test_default_mount_selection_waits_for_title_mount_and_derives_config_path(self):
        class Storage:
            def __init__(self, *args, **kwargs):
                self.connected = False
            def connect(self):
                self.connected = True
            def close(self):
                pass
            def list_names(self, path):
                if path == '/mnt/sandbox':
                    return ['PPSA99630_002']
                if path == '/mnt/sandbox/PPSA99630_002/download0':
                    return ['config', 'benchmark']
                raise AssertionError(path)

        args = types.SimpleNamespace(
            host='console', ftp_port=2121, ftp_user='anonymous',
            ftp_password='benchmark', ftp_timeout=1.0, operation_timeout=1.0,
            poll_interval=0.01, remote_root=None, remote_config=None,
        )
        with patch.object(runner, 'FTPStorage', Storage):
            storage = runner._wait_for_mount(args)
        self.assertTrue(storage.connected)
        self.assertEqual(args.remote_root, '/mnt/sandbox/PPSA99630_002/download0')
        self.assertEqual(args.remote_config,
                         '/mnt/sandbox/PPSA99630_002/download0/config/benchmark.json')

    def test_preparation_discovers_mount_with_config_before_benchmark_exists(self):
        class Storage:
            def __init__(self, *args, **kwargs):
                pass
            def connect(self):
                pass
            def close(self):
                pass
            def list_names(self, path):
                if path == '/mnt/sandbox':
                    return ['PPSA99630_002']
                if path == '/mnt/sandbox/PPSA99630_002/download0':
                    return ['config']
                raise AssertionError(path)

        args = types.SimpleNamespace(
            host='console', ftp_port=2121, ftp_user='anonymous',
            ftp_password='benchmark', ftp_timeout=1.0, operation_timeout=1.0,
            poll_interval=0.01, remote_root=None, remote_config=None, prepare=True,
        )
        with patch.object(runner, 'FTPStorage', Storage):
            storage = runner._wait_for_mount(args)
        self.assertEqual(args.remote_root, '/mnt/sandbox/PPSA99630_002/download0')
        storage.close()

    def test_each_repeat_rediscovers_root_and_derives_its_config_path(self):
        roots = iter(('PPSA99630_002', 'PPSA99630_003'))

        class Storage:
            def __init__(self, *args, **kwargs):
                self.root_name = None
            def connect(self):
                pass
            def close(self):
                pass
            def list_names(self, path):
                if path == '/mnt/sandbox':
                    self.root_name = next(roots)
                    return [self.root_name]
                if path.endswith('/download0'):
                    return ['config', 'benchmark']
                raise AssertionError(path)

        args = types.SimpleNamespace(
            host='console', ftp_port=2121, ftp_user='anonymous',
            ftp_password='benchmark', ftp_timeout=1.0, operation_timeout=1.0,
            poll_interval=0.01, remote_root=None, remote_config=None,
            remote_root_override=None, remote_config_override=None,
        )
        with patch.object(runner, 'FTPStorage', Storage):
            first = runner._wait_for_mount(args)
            first.close()
            self.assertEqual(args.remote_root, '/mnt/sandbox/PPSA99630_002/download0')
            second = runner._wait_for_mount(args)
            second.close()
        self.assertEqual(args.remote_root, '/mnt/sandbox/PPSA99630_003/download0')
        self.assertEqual(args.remote_config,
                         '/mnt/sandbox/PPSA99630_003/download0/config/benchmark.json')

    def test_unsuccessful_ftp_polls_close_every_storage_session(self):
        instances = []

        class Storage:
            def __init__(self, *args, **kwargs):
                self.closed = False
                instances.append(self)
            def connect(self):
                pass
            def close(self):
                self.closed = True
            def list_names(self, path):
                return []

        args = types.SimpleNamespace(
            host='console', ftp_port=2121, ftp_user='anonymous',
            ftp_password='benchmark', ftp_timeout=1.0, operation_timeout=0.01,
            poll_interval=0.001, remote_root=None, remote_config=None,
            remote_root_override=None, remote_config_override=None,
        )
        with patch.object(runner, 'FTPStorage', Storage), \
                self.assertRaises(TimeoutError):
            runner._wait_for_mount(args)
        self.assertTrue(instances)
        self.assertTrue(all(storage.closed for storage in instances))


class ActiveMountDiscoveryTests(unittest.TestCase):
    Storage = _ActiveMountStorage.Storage

    def test_selects_only_mount_with_both_sentinels(self):
        storage = self.Storage({
            '/mnt/sandbox': ['PPSA99630_000', 'PPSA99630_002', 'not-a-title'],
            '/mnt/sandbox/PPSA99630_000/download0': ['config'],
            '/mnt/sandbox/PPSA99630_002/download0': ['config', 'benchmark'],
        })
        self.assertEqual(discover_active_title_mount(storage),
                         '/mnt/sandbox/PPSA99630_002/download0')

    def test_requires_exactly_one_valid_mount(self):
        listings = {
            '/mnt/sandbox': ['PPSA99630_002'],
            '/mnt/sandbox/PPSA99630_002/download0': ftplib.error_perm('550 No such file or directory'),
        }
        with self.assertRaises(BenchmarkError):
            discover_active_title_mount(self.Storage(listings))
        listings['/mnt/sandbox'] = ['PPSA99630_002', 'PPSA99630_003']
        listings['/mnt/sandbox/PPSA99630_002/download0'] = ['config', 'benchmark']
        listings['/mnt/sandbox/PPSA99630_003/download0'] = ['config', 'benchmark']
        with self.assertRaisesRegex(BenchmarkError, 'found 2'):
            discover_active_title_mount(self.Storage(listings))

    def test_missing_candidate_is_ignored_but_unexpected_listing_errors_propagate(self):
        listings = {
            '/mnt/sandbox': ['PPSA99630_001', 'PPSA99630_002'],
            '/mnt/sandbox/PPSA99630_001/download0': ftplib.error_perm('550 No such file or directory'),
            '/mnt/sandbox/PPSA99630_002/download0': ['config', 'benchmark'],
        }
        self.assertEqual(discover_active_title_mount(self.Storage(listings)),
                         '/mnt/sandbox/PPSA99630_002/download0')
        listings['/mnt/sandbox'] = ftplib.error_perm('530 permission denied')
        with self.assertRaisesRegex(ftplib.error_perm, '530'):
            discover_active_title_mount(self.Storage(listings))

    def test_missing_sandbox_is_not_found_and_candidate_permission_errors_propagate(self):
        with self.assertRaises(BenchmarkError):
            discover_active_title_mount(self.Storage({
                '/mnt/sandbox': ftplib.error_perm('550 No such file or directory'),
            }))
        with self.assertRaisesRegex(ftplib.error_perm, '530'):
            discover_active_title_mount(self.Storage({
                '/mnt/sandbox': ['PPSA99630_002'],
                '/mnt/sandbox/PPSA99630_002/download0': ftplib.error_perm('530 denied'),
            }))

    def test_prepare_can_discover_config_only_mount_before_workspace_exists(self):
        storage = self.Storage({
            '/mnt/sandbox': ['PPSA99630_002'],
            '/mnt/sandbox/PPSA99630_002/download0': ['config'],
        })
        self.assertEqual(
            discover_active_title_mount(storage, require_benchmark=False),
            '/mnt/sandbox/PPSA99630_002/download0',
        )
        with self.assertRaises(BenchmarkError):
            discover_active_title_mount(storage)

    def test_550_permission_denial_is_not_treated_as_a_missing_candidate(self):
        storage = self.Storage({
            '/mnt/sandbox': ['PPSA99630_001', 'PPSA99630_002'],
            '/mnt/sandbox/PPSA99630_001/download0': ftplib.error_perm('550 Permission denied'),
            '/mnt/sandbox/PPSA99630_002/download0': ['config', 'benchmark'],
        })
        with self.assertRaisesRegex(ftplib.error_perm, 'Permission denied'):
            discover_active_title_mount(storage)


class ConsoleRestartTests(unittest.TestCase):
    def args(self):
        return types.SimpleNamespace(
            host='console', lifecycle_port=9138, control_port=9137,
            loader_port=9021, launcher_payload=Path('/tmp/launcher.elf'),
            timeout=12.0, poll_interval=0.01,
        )
    def live_services(self, statuses):
        events = []
        lifecycle = LifecycleTimeline(statuses, events)
        runtime = ControlSocketFixture([
            {'ready': True, 'game_state': 'menu'},
        ], events)
        args = self.args()
        args.host = '127.0.0.1'
        args.lifecycle_port = lifecycle.port
        args.control_port = runtime.port
        args.timeout = 3.0
        return args, events, lifecycle, runtime
    def test_restart_bootstraps_absent_lifecycle_helper_before_status(self):
        args = self.args()
        args.host = '127.0.0.1'
        with socket.socket() as probe:
            probe.bind((args.host, 0))
            args.loader_port = probe.getsockname()[1]
        with socket.socket() as probe:
            probe.bind((args.host, 0))
            args.lifecycle_port = probe.getsockname()[1]
        state = {'requests': [], 'payload': bytearray(), 'lifecycle': None, 'thread': None}
        owner = state

        class LifecycleHandler(socketserver.StreamRequestHandler):
            def handle(self):
                command = self.rfile.readline(128).decode('ascii').strip()
                owner['requests'].append(command)
                self.wfile.write(json.dumps(response(command, running=False)).encode() + bytes((10,)))

        class LoaderHandler(socketserver.BaseRequestHandler):
            def handle(self):
                while chunk := self.request.recv(4096):
                    owner['payload'].extend(chunk)
                service = socketserver.ThreadingTCPServer(
                    (args.host, args.lifecycle_port), LifecycleHandler)
                service.daemon_threads = True
                owner['lifecycle'] = service
                owner['thread'] = threading.Thread(target=service.serve_forever, daemon=True)
                owner['thread'].start()

        loader = socketserver.ThreadingTCPServer((args.host, args.loader_port), LoaderHandler)
        loader.daemon_threads = True
        loader_thread = threading.Thread(target=loader.serve_forever, daemon=True)
        loader_thread.start()
        try:
            with tempfile.TemporaryDirectory() as temporary:
                args.launcher_payload = Path(temporary) / 'launcher.elf'
                args.launcher_payload.write_bytes(bytes((127,)) + b'ELFpayload')
                with patch.object(console_game, 'launch_title',
                                  return_value={'process': {'running': True, 'pid': 81}}), \
                        patch.object(console_game, '_wait_game_ready',
                                     return_value={'game_state': 'menu'}):
                    console_game._restart(args, 'd' * 32)
        finally:
            loader.shutdown()
            loader.server_close()
            loader_thread.join(timeout=2)
            if state['lifecycle'] is not None:
                state['lifecycle'].shutdown()
                state['lifecycle'].server_close()
                state['thread'].join(timeout=2)
        self.assertEqual(state['requests'], ['STATUS', 'STATUS'])
        self.assertEqual(state['payload'], bytes((127,)) + b'ELFpayload')

    def test_restarts_from_stopped_state_and_waits_for_menu(self):
        args, events, lifecycle, runtime = self.live_services([
            (False, 0), (False, 0), (False, 0), (True, 81),
        ])
        try:
            console_game._restart(args, 'a' * 32)
        finally:
            lifecycle.close()
            runtime.close()
        self.assertEqual(lifecycle.requests, ['STATUS', 'STATUS', 'STATUS', 'LAUNCH', 'STATUS'])
        launch_index = events.index(('lifecycle_launch',))
        ready_index = max(index for index, event in enumerate(events)
                          if event == ('game_state', 'menu'))
        self.assertLess(launch_index, ready_index)
        self.assertNotIn(('command', 'quit'), events)

    def test_running_restart_quits_waits_for_absence_then_launches_and_reaches_menu(self):
        args, events, lifecycle, runtime = self.live_services([
            (True, 81), (True, 81), (False, 0), (False, 0), (True, 82),
        ])
        try:
            console_game._restart(args, 'b' * 32)
        finally:
            lifecycle.close()
            runtime.close()
        self.assertEqual(
            lifecycle.requests,
            ['STATUS', 'STATUS', 'STATUS', 'STATUS', 'LAUNCH', 'STATUS'],
        )
        quit_index = events.index(('command', 'quit'))
        absent_index = events.index(('lifecycle_status', 3, False))
        launch_index = events.index(('lifecycle_launch',))
        ready_index = max(index for index, event in enumerate(events)
                          if event == ('game_state', 'menu'))
        self.assertLess(quit_index, absent_index)
        self.assertLess(absent_index, launch_index)
        self.assertLess(launch_index, ready_index)

    def test_uncertain_quit_or_process_absence_prevents_launch(self):
        args = self.args()
        for stage in ('quit', 'absence'):
            with self.subTest(stage=stage):
                events = []

                class Client:
                    def connect_until(self, **kwargs):
                        pass
                    def set_timeout(self, timeout):
                        pass
                    def command(self, command):
                        if stage == 'quit':
                            raise console_game.BenchmarkError('quit uncertain')
                    def close(self):
                        pass

                stop = (patch.object(console_game, '_client', return_value=Client()),
                        patch.object(console_game, 'wait_for_title_stopped', side_effect=console_game.LauncherError('absence uncertain')))
                with patch.object(console_game, 'title_status', return_value={'running': True, 'pid': 9}), \
                        stop[0], stop[1], \
                        patch.object(console_game, 'launch_title', side_effect=lambda *a, **k: events.append('launch')):
                    with self.assertRaises((console_game.LauncherError, console_game.BenchmarkError)):
                        console_game._restart(args, 'c' * 32)
                self.assertNotIn('launch', events)

class ConsoleScreenshotTests(unittest.TestCase):
    class Client:
        def __init__(self, *, rejected=False):
            self.rejected = rejected
            self.commands = []
        def connect_until(self, **kwargs):
            pass
        def set_timeout(self, timeout):
            pass
        def command(self, command):
            self.commands.append(command)
            if self.rejected:
                raise console_game.BenchmarkError('screenshot rejected: capture_active')
            return {'id': 7}
        def wait_for(self, predicate, **kwargs):
            status = {'last_command_id': 7, 'last_command_error': ''}
            self.assert_status = predicate(status)
            return status
        def close(self):
            pass

    class Storage:
        PNG = console_game.PNG_SIGNATURE + b'pixels' + console_game.PNG_IEND

        def __init__(self, *, listings, image=None):
            self.listings = listings
            self.image = image
            self.calls = {}
            self.ftp = types.SimpleNamespace(sock=None)
        def set_deadline(self, deadline):
            pass
        def connect(self):
            pass
        def close(self):
            pass
        def list_names(self, path):
            if path == '/mnt/sandbox':
                return ['PPSA99630_001']
            if path == '/mnt/sandbox/PPSA99630_001/download0':
                return ['config', 'benchmark']
            self.calls[path] = self.calls.get(path, 0) + 1
            result = self.listings(self.calls[path])
            if isinstance(result, Exception):
                raise result
            return result
        def read_bytes(self, path, *, max_bytes):
            return self.image

    @staticmethod
    def args(output, timeout=1.0):
        return types.SimpleNamespace(
            output=output, host='console', control_port=9137,
            ftp_port=2121, ftp_user='anonymous', ftp_password='benchmark',
            timeout=timeout, request_timeout=1.0, ftp_timeout=1.0,
            poll_interval=0.001,
        )

    def test_rejected_during_capture_does_not_fetch_or_create_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'shot.png'
            client = self.Client(rejected=True)
            storage = self.Storage(listings=lambda call: ['screenshot001.png'])
            with self.assertRaisesRegex(BenchmarkError, 'capture_active'):
                console_game._screenshot(
                    self.args(output), 'a' * 32,
                    client_factory=lambda *a, **k: client,
                    storage_factory=lambda *a, **k: storage,
                )
            self.assertEqual(client.commands, ['screenshot'])
            self.assertFalse(output.exists())

    def test_ignores_preexisting_image_and_downloads_only_new_complete_png(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'shot.png'
            client = self.Client()
            storage = self.Storage(
                listings=lambda call: (['screenshot001.png'] if call == 1
                                       else ['screenshot001.png', 'screenshot002.png']),
                image=self.Storage.PNG,
            )
            console_game._screenshot(
                self.args(output), 'b' * 32,
                client_factory=lambda *a, **k: client,
                storage_factory=lambda *a, **k: storage,
            )
            self.assertEqual(output.read_bytes(), self.Storage.PNG)

    def test_incomplete_new_image_times_out_instead_of_returning_stale_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'shot.png'
            storage = self.Storage(
                listings=lambda call: (['screenshot001.png'] if call == 1
                                       else ['screenshot001.png', 'screenshot002.png']),
                image=console_game.PNG_SIGNATURE + b'partial',
            )
            with self.assertRaisesRegex(TimeoutError, 'remained incomplete'):
                console_game._screenshot(
                    self.args(output, timeout=0.02), 'c' * 32,
                    client_factory=lambda *a, **k: self.Client(),
                    storage_factory=lambda *a, **k: storage,
                )
            self.assertFalse(output.exists())

    def test_ambiguous_new_screenshot_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'shot.png'
            storage = self.Storage(
                listings=lambda call: (['screenshot001.png'] if call == 1 else [
                    'screenshot001.png', 'screenshot002.png', 'screenshot003.png']),
                image=self.Storage.PNG,
            )
            with self.assertRaisesRegex(BenchmarkError, 'ambiguous screenshot result'):
                console_game._screenshot(
                    self.args(output), 'e' * 32,
                    client_factory=lambda *a, **k: self.Client(),
                    storage_factory=lambda *a, **k: storage,
                )
            self.assertFalse(output.exists())

    def test_expired_ftp_setup_deadline_prevents_screenshot_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / 'shot.png'
            client = self.Client()
            storage = self.Storage(listings=lambda call: ['screenshot001.png'])
            def slow_connect():
                time.sleep(0.02)
            storage.connect = slow_connect
            with self.assertRaisesRegex(TimeoutError, 'before command submission'):
                console_game._screenshot(
                    self.args(output, timeout=0.005), 'd' * 32,
                    client_factory=lambda *a, **k: client,
                    storage_factory=lambda *a, **k: storage,
                )
            self.assertEqual(client.commands, [])
            self.assertFalse(output.exists())

    def test_ftp_download_checks_deadline_during_continuous_data(self):
        now = [1.0]
        class Socket:
            def settimeout(self, timeout):
                pass
        storage = FTPStorage('console', timeout=10.0)
        storage.ftp = types.SimpleNamespace(sock=Socket(), timeout=10.0)
        def retrbinary(command, callback):
            callback(b'first chunk')
            now[0] = 3.0
            callback(b'second chunk')
        storage.ftp.retrbinary = retrbinary
        with patch('benchmark_client.time.monotonic', side_effect=lambda: now[0]):
            storage.set_deadline(2.0)
            with self.assertRaisesRegex(TimeoutError, 'overall deadline'):
                storage.read_bytes('/benchmark/user/screenshots/screenshot000.png', max_bytes=100)

    def test_local_write_or_close_failure_leaves_no_partial_output(self):
        for failure in ('write', 'close'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary) / 'shot.png'
                temporary_file = output.parent / '.partial-shot.tmp'
                class BrokenStream:
                    name = str(temporary_file)
                    def write(self, data):
                        if failure == 'write':
                            raise OSError('disk full')
                        temporary_file.write_bytes(data)
                        return len(data)
                    def flush(self):
                        pass
                    def __enter__(self):
                        temporary_file.touch()
                        return self
                    def __exit__(self, exc_type, exc_value, traceback):
                        if failure == 'close':
                            raise OSError('close failed')
                        return False
                with patch.object(console_game.tempfile, 'NamedTemporaryFile',
                                  return_value=BrokenStream()):
                    with self.assertRaisesRegex(BenchmarkError, 'cannot publish screenshot'):
                        console_game._publish_png(output, self.Storage.PNG)
                self.assertFalse(output.exists())
                self.assertFalse(temporary_file.exists())



if __name__ == '__main__':
    unittest.main()
