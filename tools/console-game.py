#!/usr/bin/env python3
"""Start, stop, or inspect the registered Morrowind title over the trusted LAN."""
from __future__ import annotations

import argparse
import ftplib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from benchmark_client import (
    BenchmarkClient, BenchmarkError, FTPStorage, discover_active_title_mount,
    is_missing_ftp_path,
)
from benchmark_launcher import (
    DEFAULT_LIFECYCLE_PORT,
    DEFAULT_LOADER_PORT,
    DEFAULT_PAYLOAD_PATH,
    LauncherError,
    ensure_helper,
    launch_title,
    title_status,
    wait_for_title_stopped,
)

DEFAULT_TOKEN_FILE = Path.home() / ".config/openmw-ps5-benchmark/token"
TOKEN_PATTERN = re.compile(r"^[0-9a-fA-F]{32,}$")


def _load_token(path):
    try:
        token = Path(path).read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as error:
        raise LauncherError(f"cannot read benchmark token file {path}: {error}") from error
    if not TOKEN_PATTERN.fullmatch(token):
        raise LauncherError(f"benchmark token file {path} must contain at least 32 hexadecimal characters")
    return token


def _client(args, token, timeout):
    return BenchmarkClient(args.host, args.control_port, token, timeout=timeout)


def _wait_game_ready(args, token, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LauncherError("timed out waiting for authenticated game readiness")
    client = _client(args, token, min(args.timeout, remaining))
    try:
        client.connect_until(deadline=deadline, poll_interval=args.poll_interval)
        return client.wait_for(
            lambda status: status["game_state"] in ("menu", "ready", "paused"),
            deadline=deadline, poll_interval=args.poll_interval,
            description="authenticated game menu or world readiness",
        )
    finally:
        client.close()


def _start(args, token):
    deadline = time.monotonic() + args.timeout
    launch = launch_title(
        args.host, "PPSA99630", payload_path=args.launcher_payload,
        loader_port=args.loader_port, lifecycle_port=args.lifecycle_port,
        timeout_s=args.timeout, poll_interval_s=args.poll_interval,
    )
    game = _wait_game_ready(args, token, deadline)
    print(json.dumps({"action": "start", "title_id": "PPSA99630",
                      "launch": launch, "game_status": game}, sort_keys=True))


def _stop(args, token):
    deadline = time.monotonic() + args.timeout
    process = title_status(args.host, lifecycle_port=args.lifecycle_port,
                           timeout_s=min(args.timeout, 10.0))
    if process["running"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LauncherError("stop deadline expired before authenticated quit")
        client = _client(args, token, min(args.timeout, remaining))
        try:
            client.connect_until(deadline=deadline, poll_interval=args.poll_interval)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LauncherError("stop deadline expired before authenticated quit")
            client.set_timeout(remaining)
            client.command("quit")
        finally:
            client.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LauncherError("stop deadline expired before process absence was confirmed")
        stopped = wait_for_title_stopped(
            args.host, "PPSA99630", lifecycle_port=args.lifecycle_port,
            timeout_s=remaining, poll_interval_s=args.poll_interval,
        )
    else:
        stopped = {"title_id": "PPSA99630", "stopped": True, "process": None}
    print(json.dumps({"action": "stop", "process": stopped}, sort_keys=True))

def _restart(args, token):
    deadline = time.monotonic() + args.timeout
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LauncherError("restart deadline expired before process status")
    ensure_helper(
        args.host, payload_path=args.launcher_payload,
        loader_port=args.loader_port, lifecycle_port=args.lifecycle_port,
        timeout_s=remaining, poll_interval_s=args.poll_interval,
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LauncherError("restart deadline expired before process status")
    process = title_status(args.host, lifecycle_port=args.lifecycle_port,
                           timeout_s=min(remaining, 10.0))
    if process["running"]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LauncherError("restart deadline expired before authenticated quit")
        client = _client(args, token, min(args.timeout, remaining))
        try:
            client.connect_until(deadline=deadline, poll_interval=args.poll_interval)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise LauncherError("restart deadline expired before authenticated quit")
            client.set_timeout(remaining)
            client.command("quit")
        finally:
            client.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LauncherError("restart deadline expired before process absence was confirmed")
        wait_for_title_stopped(
            args.host, "PPSA99630", lifecycle_port=args.lifecycle_port,
            timeout_s=remaining, poll_interval_s=args.poll_interval,
        )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LauncherError("restart deadline expired before launch")
    launch = launch_title(
        args.host, "PPSA99630", payload_path=args.launcher_payload,
        loader_port=args.loader_port, lifecycle_port=args.lifecycle_port,
        timeout_s=remaining, poll_interval_s=args.poll_interval,
    )
    game = _wait_game_ready(args, token, deadline)
    print(json.dumps({"action": "restart", "title_id": "PPSA99630",
                      "launch": launch, "game_status": game}, sort_keys=True))


def _status(args, token):
    try:
        process = title_status(args.host, lifecycle_port=args.lifecycle_port,
                               timeout_s=min(args.timeout, 10.0))
    except LauncherError as error:
        process = {"unavailable": f"{type(error).__name__}: {error}"}
    if not token:
        game = {"unavailable": "private token file is not available"}
    else:
        try:
            with _client(args, token, min(args.timeout, 5.0)) as client:
                game = client.status()
        except Exception as error:
            game = {"unavailable": f"{type(error).__name__}: {error}"}
    print(json.dumps({"action": "status", "process": process, "game_status": game}, sort_keys=True))

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
MAX_SCREENSHOT_BYTES = 64 * 1024 * 1024
SCREENSHOT_NAME = re.compile(r"^screenshot[0-9]+\.[A-Za-z0-9]+$", re.IGNORECASE)


def _is_complete_png(data):
    return (len(data) >= len(PNG_SIGNATURE) + len(PNG_IEND)
            and data.startswith(PNG_SIGNATURE) and data.endswith(PNG_IEND))




def _publish_png(output, data):
    temporary = None
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
                mode="wb", prefix=f".{output.name}.", suffix=".tmp",
                dir=output.parent, delete=False) as stream:
            temporary = Path(stream.name)
            written = stream.write(data)
            if written != len(data):
                raise OSError(f"short write: {written} of {len(data)} bytes")
            stream.flush()
        os.link(temporary, output)
    except FileExistsError as error:
        raise BenchmarkError(f"refusing to overwrite existing screenshot output: {output}") from error
    except OSError as error:
        raise BenchmarkError(f"cannot publish screenshot output {output}: {error}") from error
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
def _screenshot(args, token, *, client_factory=BenchmarkClient, storage_factory=FTPStorage):
    output = Path(args.output)
    if output.exists() or output.is_symlink():
        raise BenchmarkError(f"refusing to overwrite existing screenshot output: {output}")
    deadline = time.monotonic() + args.timeout
    client = client_factory(args.host, args.control_port, token,
                            timeout=min(args.timeout, args.request_timeout))
    storage = storage_factory(args.host, args.ftp_port, args.ftp_user,
                              args.ftp_password, timeout=min(args.timeout, args.ftp_timeout))
    try:
        client.connect_until(deadline=deadline, poll_interval=args.poll_interval)
        storage.set_deadline(deadline)
        storage.connect()
        mount = discover_active_title_mount(storage)
        screenshot_dir = str(PurePosixPath(mount) / "benchmark" / "user" / "screenshots")
        try:
            before = {name for name in storage.list_names(screenshot_dir)
                      if SCREENSHOT_NAME.fullmatch(name)}
        except ftplib.error_perm as error:
            if is_missing_ftp_path(error):
                raise BenchmarkError(
                    f"isolated screenshot directory is missing: {screenshot_dir}") from error
            raise

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("screenshot deadline expired before command submission")
        client.set_timeout(min(args.request_timeout, remaining))
        reply = client.command("screenshot")
        request_id = reply["id"]
        state = client.wait_for(
            lambda value: value["last_command_id"] == request_id,
            deadline=deadline, poll_interval=args.poll_interval,
            description="screenshot command acknowledgement",
        )
        if state["last_command_error"]:
            raise BenchmarkError(f"screenshot command rejected: {state['last_command_error']}")

        saw_incomplete = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = "new screenshot remained incomplete" if saw_incomplete else (
                    "no new PNG screenshot appeared; check the PNG encoder and isolated screenshot output")
                raise TimeoutError(f"timed out waiting for {reason}")
            try:
                new_names = sorted(
                    {name for name in storage.list_names(screenshot_dir)
                     if SCREENSHOT_NAME.fullmatch(name)} - before)
            except ftplib.error_perm as error:
                if is_missing_ftp_path(error):
                    time.sleep(min(args.poll_interval, remaining))
                    continue
                raise
            if len(new_names) > 1:
                raise BenchmarkError(
                    f"ambiguous screenshot result: {len(new_names)} new screenshot files")
            if new_names:
                remote_name = new_names[0]
                if Path(remote_name).suffix.lower() != ".png":
                    raise BenchmarkError(
                        f"screenshot output is {Path(remote_name).suffix or 'extensionless'}, not PNG; "
                        "check the configured screenshot format and PNG encoder")
                try:
                    data = storage.read_bytes(
                        str(PurePosixPath(screenshot_dir) / remote_name),
                        max_bytes=MAX_SCREENSHOT_BYTES,
                    )
                except ftplib.error_perm as error:
                    if is_missing_ftp_path(error):
                        data = b""
                    else:
                        raise
                if data:
                    if len(data) > MAX_SCREENSHOT_BYTES:
                        raise BenchmarkError("screenshot exceeds the 64 MiB download limit")
                    if _is_complete_png(data):
                        if time.monotonic() >= deadline:
                            raise TimeoutError("timed out waiting for complete screenshot output")
                        _publish_png(output, data)
                        print(json.dumps({
                            "action": "screenshot",
                            "remote": str(PurePosixPath(screenshot_dir) / remote_name),
                            "output": str(output),
                            "bytes": len(data),
                        }, sort_keys=True))
                        return
                    saw_incomplete = True
            time.sleep(min(args.poll_interval, max(0.0, deadline - time.monotonic())))

    finally:
        client.close()
        storage.close()

def _ui(args, token, *, client_factory=BenchmarkClient):
    deadline = time.monotonic() + args.timeout
    client = client_factory(args.host, args.control_port, token,
                            timeout=min(args.timeout, args.request_timeout))
    try:
        client.connect_until(deadline=deadline, poll_interval=args.poll_interval)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("UI action deadline expired before command submission")
        client.set_timeout(min(args.request_timeout, remaining))
        reply = client.command("ui_action", action=args.action)
        state = client.wait_for(
            lambda value: value["last_command_id"] == reply["id"],
            deadline=deadline, poll_interval=args.poll_interval,
            description="UI action acknowledgement",
        )
        if state["last_command_error"]:
            raise BenchmarkError(f"UI action rejected: {state['last_command_error']}")
        print(json.dumps({"action": args.action, "status": state}, sort_keys=True))
    finally:
        client.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("start", "stop", "restart", "status", "screenshot", "ui"))
    parser.add_argument("--host", required=True, help="Console address reachable from this host")
    parser.add_argument("--loader-port", type=int, default=DEFAULT_LOADER_PORT)
    parser.add_argument("--lifecycle-port", type=int, default=DEFAULT_LIFECYCLE_PORT)
    parser.add_argument("--launcher-payload", type=Path, default=DEFAULT_PAYLOAD_PATH)
    parser.add_argument("--control-port", type=int, default=9137)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--poll-interval", type=float, default=0.5)
    parser.add_argument("--request-timeout", type=float, default=5.0)
    parser.add_argument("--ftp-port", type=int, default=2121)
    parser.add_argument("--ftp-user", default="anonymous")
    parser.add_argument("--ftp-password", default="benchmark")
    parser.add_argument("--ftp-timeout", type=float, default=10.0)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--action", choices=("menu", "settings", "settings_scripts", "close_settings"),
                        help="fixed UI action for the ui command")
    args = parser.parse_args(argv)
    for name, port in (("loader", args.loader_port), ("lifecycle", args.lifecycle_port),
                       ("control", args.control_port), ("ftp", args.ftp_port)):
        if not 1 <= port <= 65535:
            parser.error(f"--{name}-port must be between 1 and 65535")
    for name, value in (("timeout", args.timeout), ("poll-interval", args.poll_interval),
                        ("request-timeout", args.request_timeout), ("ftp-timeout", args.ftp_timeout)):
        if not math.isfinite(value) or value <= 0:
            parser.error(f"--{name} must be positive and finite")
    if args.command == "screenshot":
        if args.output is None:
            parser.error("screenshot requires --output")
        if args.output.suffix.lower() != ".png":
            parser.error("--output must use the .png extension")
        if args.output.exists() or args.output.is_symlink():
            parser.error(f"refusing to overwrite existing screenshot output: {args.output}")
    if args.command == "ui" and args.action is None:
        parser.error("ui requires --action")
    if args.command != "status" and not args.token_file.is_file():
        parser.error(f"token file does not exist: {args.token_file}")
    return args


def main(argv=None):
    args = parse_args(argv)
    try:
        try:
            token = _load_token(args.token_file) if args.token_file.is_file() else None
        except LauncherError:
            if args.command != "status":
                raise
            token = None
        if args.command != "status" and token is None:
            raise LauncherError(f"token file does not exist: {args.token_file}")
        {"start": _start, "stop": _stop, "restart": _restart, "status": _status,
         "screenshot": _screenshot, "ui": _ui}[args.command](args, token)
    except (LauncherError, BenchmarkError, TimeoutError) as error:
        print(f"console-game: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
