#!/usr/bin/env python3
"""Capture the first requested seconds of a normal New Game on an already-running title.

Presentation counts report successful EGL/native completion evidence. They do not
prove physical display scanout.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import sys
import time
from pathlib import Path, PurePosixPath

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
from benchmark_client import (
    BenchmarkClient, BenchmarkError, FTPStorage, discover_active_title_mount,
)

DEFAULT_TOKEN = Path.home() / '.config/openmw-ps5-benchmark/token'
SAFE_RUN_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$')
MAX_CPU_SAMPLE_BYTES = 4 * 1024 * 1024


def validate_run_id(run_id):
    if (not isinstance(run_id, str) or not SAFE_RUN_ID.fullmatch(run_id) or
            run_id in ('.', '..') or '..' in run_id):
        raise ValueError('run ID must be a unique simple identifier (letters, digits, _, ., -)')
    return run_id


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _redact_bytes(data, token):
    if token:
        data = re.sub(re.escape(token.encode('ascii')), b'[REDACTED]', data, flags=re.IGNORECASE)
    return data


def _collect_diagnostics(storage, remote_root, local_dir, token):
    diagnostics_dir = local_dir / 'diagnostics'
    downloaded = []
    errors = []
    for name in ('stdout.log', 'stderr.log'):
        try:
            raw = storage.read_bytes(
                str(PurePosixPath(remote_root) / name), max_bytes=16 * 1024 * 1024)
            redacted = _redact_bytes(raw, token)
            destination = diagnostics_dir / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(redacted)
            downloaded.append({
                'path': name, 'bytes': len(redacted), 'sha256': _sha256(redacted),
            })
        except Exception as error:
            detail = f'{type(error).__name__}: {error}'
            if token:
                detail = re.sub(re.escape(token), '[REDACTED]', detail, flags=re.IGNORECASE)
            errors.append(f'{name}: {detail}')
    diagnostics = {
        'downloaded': downloaded,
        'missing_or_unavailable': errors,
        'token_redacted': bool(token),
    }
    diagnostics_dir.mkdir(parents=True, exist_ok=True)
    (diagnostics_dir / 'collection.json').write_text(
        json.dumps(diagnostics, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return diagnostics


def _retain_unverified_failure_artifacts(
        storage, remote_root, run_id, local_dir, token, *, command_acknowledged):
    """Best-effort retention after a failed capture; these bytes are not validated."""
    run_id = validate_run_id(run_id)
    diagnostics_dir = local_dir / 'diagnostics'
    run_dir = PurePosixPath(remote_root) / 'benchmark' / 'runs' / run_id
    metadata = {
        'run_id': run_id,
        'verified': False,
        'ownership': 'unverified; artifacts are read from the requested run ID path only',
        'command_acknowledged': command_acknowledged,
        'artifacts': {},
        'collection_errors': [],
        'token_redacted': bool(token),
    }
    candidates = (
        ('stdout.log', PurePosixPath(remote_root) / 'stdout.log', 16 * 1024 * 1024, True),
        ('stderr.log', PurePosixPath(remote_root) / 'stderr.log', 16 * 1024 * 1024, True),
        ('manifest.json', run_dir / 'manifest.json', 1024 * 1024, False),
        ('frames.csv', run_dir / 'frames.csv', 128 * 1024 * 1024, False),
        ('cpu-samples.json', run_dir / 'cpu-samples.json', MAX_CPU_SAMPLE_BYTES, False),
    )
    for name, remote_path, limit, is_log in candidates:
        destination = diagnostics_dir / name if is_log else local_dir / name
        entry = {'path': str(remote_path), 'verified': False}
        try:
            if destination.exists():
                entry['already_present'] = True
                entry['retained'] = False
            else:
                data = storage.read_bytes(str(remote_path), max_bytes=limit)
                if is_log:
                    data = _redact_bytes(data, token)
                destination.parent.mkdir(parents=True, exist_ok=True)
                with destination.open('xb') as stream:
                    stream.write(data)
                entry.update({
                    'already_present': False,
                    'retained': True,
                    'bytes': len(data),
                    'sha256': _sha256(data),
                })
        except Exception as error:
            detail = f'{type(error).__name__}: {error}'
            if token:
                detail = _redact_bytes(detail.encode('utf-8', errors='replace'), token).decode(
                    'utf-8', errors='replace')
            metadata['collection_errors'].append(
                f'{name}: {detail[:1024]}')
        metadata['artifacts'][name] = entry

    try:
        diagnostics_dir.mkdir(parents=True, exist_ok=True)
        metadata_path = diagnostics_dir / 'partial-collection.json'
        with metadata_path.open('x', encoding='utf-8') as stream:
            json.dump(metadata, stream, indent=2, sort_keys=True)
            stream.write('\n')
    except Exception:
        pass
    return metadata


def _valid_cpu_pc(value):
    if not isinstance(value, str) or not re.fullmatch(r'0x[0-9a-fA-F]{1,16}', value):
        return False
    pc = int(value, 16)
    return pc >= 0x10000 and (pc >> 47 == 0 or pc >> 47 == 0x1ffff)



def _validate_cpu_caller_metadata(samples, recorded_count):
    keys = ('caller_records', 'sampling_stack_matches', 'stack_bounds_available')
    if not any(key in samples for key in keys + ('stack_bounds_error',)):
        return {}
    if any(key not in samples for key in keys):
        raise ValueError('caller metadata fields must be provided together')

    bounds_available = samples['stack_bounds_available']
    callers = samples['caller_records']
    matches = samples['sampling_stack_matches']
    if (not isinstance(bounds_available, bool) or
            not isinstance(callers, list) or len(callers) != recorded_count or
            not isinstance(matches, list) or len(matches) != recorded_count):
        raise ValueError('caller metadata lengths or types are invalid')
    if bounds_available:
        if 'stack_bounds_error' in samples:
            raise ValueError('stack_bounds_error must be absent when bounds are available')
    else:
        error = samples.get('stack_bounds_error')
        if not isinstance(error, str) or not error or len(error) > 128 or "\0" in error:
            raise ValueError('stack_bounds_error must describe unavailable bounds')

    for index, record in enumerate(callers):
        if (not isinstance(record, list) or len(record) > 8 or
                any(not _valid_cpu_pc(address) for address in record)):
            raise ValueError(f'caller_records[{index}] is invalid')
        matched = matches[index]
        if not isinstance(matched, bool):
            raise ValueError(f'sampling_stack_matches[{index}] must be a boolean')
        if not matched and record:
            raise ValueError(f'caller_records[{index}] must be empty when stack does not match')
        if not bounds_available and matched:
            raise ValueError(f'sampling_stack_matches[{index}] cannot match unavailable bounds')

    return {
        'caller_record_count': sum(bool(record) for record in callers),
        'sampling_stack_match_count': sum(matches),
        'stack_bounds_available': bounds_available,
        **({'stack_bounds_error': samples['stack_bounds_error']}
           if not bounds_available else {}),
    }

def _validate_cpu_frame_ids(samples, recorded_count):
    if 'frame_ids' not in samples:
        return {'frame_attribution_available': False}
    frame_ids = samples['frame_ids']
    if not isinstance(frame_ids, list) or len(frame_ids) != recorded_count:
        raise ValueError('frame_ids length must equal recorded_count')
    if any(type(frame_id) is not int or not 0 <= frame_id <= 0xffffffff
           for frame_id in frame_ids):
        raise ValueError('frame_ids values must be unsigned 32-bit integers')
    return {'frame_attribution_available': True}




def _collect_cpu_samples(storage, run_dir, local_dir, manifest):
    enabled = manifest.get('cpu_sampling_enabled', False)
    if not isinstance(enabled, bool):
        raise BenchmarkError('runtime manifest cpu_sampling_enabled must be a boolean')
    filename = manifest.get('cpu_samples_file')
    digest = manifest.get('cpu_samples_sha256')
    if filename is None and digest is None:
        if enabled and manifest.get('status') == 'complete':
            try:
                storage.download_file(
                    str(run_dir / 'cpu-samples.json'),
                    local_dir / 'cpu-samples.json', max_bytes=MAX_CPU_SAMPLE_BYTES)
            except Exception:
                pass
            raise BenchmarkError('complete sampled run lacks a CPU sample artifact declaration')
        if enabled and manifest.get('status') == 'incomplete':
            try:
                data = storage.download_file(
                    str(run_dir / 'cpu-samples.json'),
                    local_dir / 'cpu-samples.json', max_bytes=MAX_CPU_SAMPLE_BYTES)
            except Exception:
                return None
            return {
                'path': 'cpu-samples.json', 'bytes': len(data),
                'local_sha256': _sha256(data), 'verified': False,
            }
        return None
    if filename != 'cpu-samples.json':
        raise BenchmarkError('runtime CPU sample artifact declaration is invalid')
    try:
        data = storage.download_file(
            str(run_dir / filename), local_dir / filename, max_bytes=MAX_CPU_SAMPLE_BYTES)
    except Exception as error:
        raise BenchmarkError(
            f'promised CPU sample artifact could not be downloaded: {error}') from error
    if (not enabled or not isinstance(digest, str) or
            not re.fullmatch(r'[0-9a-f]{64}', digest)):
        raise BenchmarkError('runtime CPU sample artifact declaration is invalid')
    if _sha256(data) != digest:
        raise BenchmarkError('runtime CPU sample artifact hash is invalid')
    try:
        samples = json.loads(data)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BenchmarkError('runtime CPU sample artifact is not valid JSON') from error
    if not isinstance(samples, dict):
        raise BenchmarkError('runtime CPU sample artifact must be a JSON object')
    try:
        sample_count = samples['sample_count']
        recorded_count = samples['recorded_count']
        dropped_count = samples['dropped_count']
        invalid_count = samples['invalid_context_count']
        pcs = samples['pc_records']
        if (type(samples.get('version')) is not int or samples.get('version') != 1 or
                samples.get('method') != 'SIGPROF/ITIMER_PROF' or
                type(samples.get('requested_interval_us')) is not int or
                samples.get('requested_interval_us') != 1000 or
                samples.get('anchor_symbol') != 'openmw_ps5_cpu_sample_anchor' or
                not isinstance(samples.get('anchor_address'), str) or
                not re.fullmatch(r'0x[0-9a-fA-F]+', samples['anchor_address']) or
                not isinstance(sample_count, int) or isinstance(sample_count, bool) or sample_count < 0 or
                not isinstance(recorded_count, int) or isinstance(recorded_count, bool) or recorded_count < 0 or
                not isinstance(dropped_count, int) or isinstance(dropped_count, bool) or dropped_count < 0 or
                not isinstance(invalid_count, int) or isinstance(invalid_count, bool) or invalid_count < 0 or
                any(value > 0xffffffffffffffff for value in
                    (sample_count, recorded_count, dropped_count, invalid_count)) or
                sample_count != recorded_count + dropped_count or
                not isinstance(pcs, list) or len(pcs) != recorded_count or len(pcs) > 16384 or
                any(not _valid_cpu_pc(pc) for pc in pcs)):
            raise ValueError('CPU sample artifact fields are invalid')
        caller_metadata = _validate_cpu_caller_metadata(samples, recorded_count)
        frame_metadata = _validate_cpu_frame_ids(samples, recorded_count)
    except (KeyError, TypeError, ValueError) as error:
        raise BenchmarkError(f'invalid CPU sample artifact: {error}') from error
    return {
        'path': filename, 'bytes': len(data), 'sha256': digest,
        'sample_count': sample_count, 'recorded_count': recorded_count,
        'dropped_count': dropped_count, 'invalid_context_count': invalid_count,
        **caller_metadata, **frame_metadata,
    }


def collect(storage, remote_root, run_id, local_dir, *, expected_status='complete', token=None):
    """Download and validate a run plus bounded, optional redacted logs."""
    expected = {expected_status} if isinstance(expected_status, str) else set(expected_status)
    if not expected or not expected.issubset({'complete', 'incomplete', 'error'}):
        raise ValueError('expected_status must identify a known terminal runtime state')
    diagnostics = _collect_diagnostics(storage, remote_root, local_dir, token)
    run_dir = PurePosixPath(remote_root) / 'benchmark' / 'runs' / run_id
    manifest_bytes = storage.download_file(str(run_dir / 'manifest.json'),
                                           local_dir / 'manifest.json', max_bytes=1024 * 1024)
    frames_bytes = storage.download_file(str(run_dir / 'frames.csv'),
                                         local_dir / 'frames.csv', max_bytes=128 * 1024 * 1024)
    try:
        manifest = json.loads(manifest_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BenchmarkError('runtime manifest is not valid JSON') from error
    if not isinstance(manifest, dict):
        raise BenchmarkError('runtime manifest must be a JSON object')
    if (manifest.get('schema_version') != 1 or manifest.get('run_id') != run_id or
            manifest.get('status') not in expected or manifest.get('frames_file') != 'frames.csv' or
            manifest.get('frames_sha256') != _sha256(frames_bytes)):
        raise BenchmarkError(
            'runtime manifest identity, expected state, or frame CSV hash is invalid')
    if manifest.get('capture_source') != 'new_game':
        raise BenchmarkError('runtime manifest does not identify a new_game capture')
    cpu_samples = _collect_cpu_samples(storage, run_dir, local_dir, manifest)
    if cpu_samples is not None:
        manifest['_collected_cpu_samples'] = cpu_samples
    return manifest, frames_bytes, diagnostics


def summarize_presentations(csv_bytes, manifest, requested_seconds):
    required = {'present_count', 'present_errors', 'present_first_ns',
                'present_last_ns', 'present_max_gap_ns'}
    try:
        reader = csv.DictReader(csv_bytes.decode('utf-8').splitlines())
        if not reader.fieldnames or not required.issubset(reader.fieldnames):
            raise ValueError('frame CSV lacks successful-presentation fields')
        inter_present_gaps = []
        csv_counts = csv_errors = row_count = 0
        csv_first_ns = csv_last_ns = None
        for row in reader:
            if None in row or any(row.get(name) is None for name in required):
                raise ValueError('frame CSV contains an incomplete row')
            values = {name: int(row[name]) for name in required}
            present_count = values['present_count']
            if present_count < 0 or values['present_errors'] < 0:
                raise ValueError('presentation counts cannot be negative')
            first = values['present_first_ns']
            last = values['present_last_ns']
            gap = values['present_max_gap_ns']
            if gap < 0:
                raise ValueError('presentation gaps cannot be negative')
            if present_count > 1:
                raise ValueError(
                    'cannot calculate exact inter-present percentiles from a frame with multiple presents')
            if present_count == 1:
                if first < 0 or last < first:
                    raise ValueError('frame presentation timestamps are invalid')
                if csv_last_ns is not None:
                    actual_gap = first - csv_last_ns
                    if actual_gap <= 0 or gap != actual_gap:
                        raise ValueError('frame inter-present gap does not match its timestamps')
                    inter_present_gaps.append(actual_gap)
                elif gap != 0:
                    raise ValueError('first-present row must not report an inter-present gap')
                csv_first_ns = first if csv_first_ns is None else csv_first_ns
                csv_last_ns = last
            elif gap != 0:
                raise ValueError('frame without a successful present reports a gap')
            csv_counts += present_count
            csv_errors += values['present_errors']
            row_count += 1
    except (UnicodeDecodeError, csv.Error, TypeError, ValueError, OverflowError) as error:
        raise BenchmarkError(f'invalid presentation frame CSV: {error}') from error
    if row_count == 0:
        raise BenchmarkError('presentation frame CSV has no data rows')
    try:
        counts = manifest['present_count']
        errors = manifest['present_errors']
        first_ns = manifest['present_first_ns']
        last_ns = manifest['present_last_ns']
        max_gap_ns = manifest['present_max_gap_ns']
        duration_ns = manifest['duration_ns']
        setup_ns = manifest.get('new_game_setup_ns')
        if setup_ns is not None and (
                not isinstance(setup_ns, int) or isinstance(setup_ns, bool) or setup_ns < 0):
            raise ValueError('new-game setup duration must be a nonnegative integer')
        integers = (counts, errors, first_ns, last_ns, max_gap_ns, duration_ns)
        if any(not isinstance(value, int) or isinstance(value, bool) for value in integers):
            raise ValueError('manifest presentation metrics must be integers')
        if (counts < 0 or errors < 0 or first_ns < 0 or last_ns < first_ns or
                max_gap_ns < 0 or duration_ns <= 0 or last_ns > duration_ns):
            raise ValueError('manifest presentation metrics are outside the capture window')
    except (KeyError, TypeError, ValueError) as error:
        raise BenchmarkError(f'invalid manifest presentation metrics: {error}') from error
    if csv_counts != counts or csv_errors != errors:
        raise BenchmarkError('manifest presentation totals do not match frame CSV totals')
    if counts and (csv_first_ns != first_ns or csv_last_ns != last_ns):
        raise BenchmarkError('manifest first/last present timestamps do not match frame CSV')
    if max(inter_present_gaps, default=0) != max_gap_ns:
        raise BenchmarkError('manifest maximum inter-present gap does not match frame CSV')

    measured_seconds = duration_ns / 1_000_000_000
    if measured_seconds < requested_seconds:
        raise BenchmarkError(
            f'runtime capture ended before the requested window '
            f'({measured_seconds:.9f}s measured; {requested_seconds:.9f}s requested)')
    fps = counts / measured_seconds
    # Include both window boundaries so startup and terminal stalls remain visible.
    gaps = list(inter_present_gaps)
    if counts:
        gaps.extend((first_ns, duration_ns - last_ns))
    max_gap_ns = max([max_gap_ns, *gaps], default=max_gap_ns)
    ordered = sorted(gaps)
    p99_gap_ns = ordered[math.ceil(len(ordered) * 0.99) - 1] if ordered else 0
    slowest_count = max(1, math.ceil(len(ordered) * 0.01)) if ordered else 0
    slowest_mean_gap_ns = (sum(ordered[-slowest_count:]) / slowest_count
                           if slowest_count else 0.0)
    one_percent_low_fps = (1_000_000_000 / slowest_mean_gap_ns
                           if slowest_mean_gap_ns else 0.0)
    rate_met = fps >= 59.8
    p99_met = p99_gap_ns <= 17_000_000
    max_gap_met = max_gap_ns <= 20_000_000
    errors_met = errors == 0
    sampled = manifest.get('cpu_sampling_enabled', False)
    if not isinstance(sampled, bool):
        raise BenchmarkError('runtime manifest cpu_sampling_enabled must be a boolean')
    return {
        'successful_present_count': counts,
        'present_errors': errors,
        'requested_window_seconds': float(requested_seconds),
        'measured_window_seconds': measured_seconds,
        'new_game_setup_ns': setup_ns,
        'successful_present_fps': fps,
        'first_present_latency_ns': first_ns if counts else None,
        'last_present_timestamp_ns': last_ns if counts else None,
        'terminal_gap_ns': duration_ns - last_ns if counts else duration_ns,
        'p99_inter_present_gap_ns': p99_gap_ns,
        'maximum_inter_present_gap_ns': max_gap_ns,
        'one_percent_low_fps': one_percent_low_fps,
        'thresholds': {
            'minimum_successful_present_fps': 59.8,
            'maximum_p99_inter_present_gap_ns': 17_000_000,
            'maximum_inter_present_gap_ns': 20_000_000,
            'maximum_present_errors': 0,
        },
        'threshold_results': {
            'successful_present_fps': rate_met,
            'p99_inter_present_gap': p99_met,
            'maximum_inter_present_gap': max_gap_met,
            'present_errors': errors_met,
        },
        'target_met': False if sampled else
            rate_met and p99_met and max_gap_met and errors_met,
        'diagnostic_only': sampled,
        'target_verdict': 'diagnostic_only_cpu_sampling' if sampled else
            ('pass' if rate_met and p99_met and max_gap_met and errors_met else 'fail'),
        'presentation_evidence': 'successful EGL/native completion; physical scanout not proven',
    }


def _load_token(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'token file does not exist or is a symbolic link: {path}')
    token = path.read_text(encoding='ascii').strip()
    if len(token) < 32 or any(ch not in '0123456789abcdefABCDEF' for ch in token):
        raise ValueError('token file must contain at least 32 hexadecimal characters')
    return token


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', required=True, help='Address of the running PS5 title')
    parser.add_argument('--run-id', required=True, help='Unique identifier for this capture')
    parser.add_argument('--duration-seconds', type=float, default=5.0,
                        help='Capture duration (default: 5; maximum: 3600)')
    parser.add_argument('--output', type=Path, default=Path('build/new-game-captures'))
    parser.add_argument('--token-file', type=Path, default=DEFAULT_TOKEN)
    parser.add_argument('--ftp-port', type=int, default=2121)
    parser.add_argument('--ftp-user', default='anonymous')
    parser.add_argument('--ftp-password', default='benchmark')
    parser.add_argument('--control-port', type=int, default=9137)
    parser.add_argument('--ftp-timeout', type=float, default=10.0)
    parser.add_argument('--request-timeout', type=float, default=5.0)
    parser.add_argument('--operation-timeout', type=float, default=300.0)
    parser.add_argument('--poll-interval', type=float, default=0.5)
    args = parser.parse_args(argv)
    try:
        validate_run_id(args.run_id)
    except ValueError as error:
        parser.error(str(error))
    if not math.isfinite(args.duration_seconds) or not 0 < args.duration_seconds <= 3600:
        parser.error('--duration-seconds must be finite, greater than 0, and at most 3600')
    for value, label in ((args.ftp_timeout, 'FTP timeout'),
                         (args.request_timeout, 'request timeout'),
                         (args.operation_timeout, 'operation timeout'),
                         (args.poll_interval, 'poll interval')):
        if not math.isfinite(value) or value <= 0:
            parser.error(f'{label} must be positive and finite')
    if not 1 <= args.ftp_port <= 65535 or not 1 <= args.control_port <= 65535:
        parser.error('FTP and control ports must be between 1 and 65535')
    return args


def capture(args, *, client_factory=BenchmarkClient, storage_factory=FTPStorage):
    validate_run_id(args.run_id)
    token = _load_token(args.token_file)
    client = client_factory(args.host, args.control_port, token,
                            timeout=args.request_timeout)
    storage = None
    remote_root = None
    command_acknowledged = False
    local_dir = args.output / args.run_id
    local_dir.mkdir(parents=True, exist_ok=False)
    try:
        client.connect_until(deadline=time.monotonic() + args.operation_timeout,
                             poll_interval=args.poll_interval)
        state = client.wait_for(
            lambda value: value['game_state'] == 'menu',
            deadline=time.monotonic() + args.operation_timeout,
            poll_interval=args.poll_interval, description='normal game menu')
        if state['capture_state'] not in ('idle', 'complete', 'incomplete'):
            raise BenchmarkError(f"runtime already has an active capture: {state['capture_state']}")
        storage = storage_factory(args.host, args.ftp_port, args.ftp_user,
                                  args.ftp_password, timeout=args.ftp_timeout).connect()
        remote_root = discover_active_title_mount(storage)
        workspace = PurePosixPath(remote_root) / 'benchmark'
        expected = {'runs', 'config'}
        if not expected.issubset({name.casefold() for name in storage.list_names(str(workspace))}):
            raise BenchmarkError('active PPSA99630 mount lacks benchmark run collection directories')

        reply = client.command('new_game', run_id=args.run_id,
                               duration_seconds=args.duration_seconds)
        command_acknowledged = True
        deadline = time.monotonic() + min(7200.0, args.operation_timeout + args.duration_seconds)
        terminal_state = None
        terminal_error = None
        run_id_matches = False
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('timed out waiting for new-game capture completion')
            client.set_timeout(min(args.request_timeout, remaining))
            current = client.status()
            command_is_current = current['last_command_id'] == reply['id']
            run_id_matches = current['run_id'] == args.run_id
            command_error = current['last_command_error'] if command_is_current else None
            if command_error:
                terminal_state = 'error'
                terminal_error = command_error
                break
            if run_id_matches and current['capture_state'] == 'error':
                terminal_state = 'error'
                terminal_error = (current['error'] if not current['last_command_error'] else None) or 'error'
                break
            if (run_id_matches and current['capture_state'] in ('complete', 'incomplete')
                    and current['completed']):
                terminal_state = current['capture_state']
                terminal_error = (None if terminal_state == 'complete' else
                                  (current['error'] if not current['last_command_error'] else None)
                                  or terminal_state)
                break
            time.sleep(min(args.poll_interval, max(0.0, deadline - time.monotonic())))

        client.set_timeout(args.request_timeout)
        expected_status = (('error', 'incomplete') if terminal_state == 'error'
                           else terminal_state)
        capture_complete = (terminal_state == 'complete' and run_id_matches and
                            terminal_error is None)
        try:
            manifest, frames, diagnostics = collect(
                storage, remote_root, args.run_id, local_dir,
                expected_status=expected_status, token=token)
        except Exception as collection_error:
            if not capture_complete:
                reason = terminal_error or f'runtime capture state {terminal_state}'
                failure = {
                    'run_id': args.run_id, 'capture_source': 'new_game',
                    'status': 'incomplete', 'reason': reason,
                    'runtime_capture_state': terminal_state,
                    'artifact_collection_error': f'{type(collection_error).__name__}: {collection_error}',
                }
                diagnostics_path = local_dir / 'diagnostics' / 'collection.json'
                if diagnostics_path.is_file():
                    failure['diagnostics'] = json.loads(diagnostics_path.read_text())
                (local_dir / 'summary.json').write_text(
                    json.dumps(failure, indent=2, sort_keys=True) + '\n', encoding='utf-8')
                raise BenchmarkError(
                    f'new-game capture failed: {reason}; artifact collection also failed: '
                    f'{collection_error}. Summary: {local_dir / "summary.json"}') from collection_error
            raise

        if not capture_complete:
            reason = (terminal_error or
                      ('runtime did not report the requested run ID' if not run_id_matches else
                       f'runtime capture state {terminal_state}'))
            failure = {
                'run_id': args.run_id, 'capture_source': 'new_game',
                'status': 'incomplete', 'reason': reason,
                'runtime_capture_state': terminal_state,
                'runtime_manifest_status': manifest['status'],
                'runtime_manifest_sha256': _sha256((local_dir / 'manifest.json').read_bytes()),
                'requested_duration_seconds': args.duration_seconds,
                'measured_duration_ns': manifest.get('duration_ns'),
                'new_game_setup_ns': manifest.get('new_game_setup_ns'),
                'successful_present_count': manifest.get('present_count'),
                'present_errors': manifest.get('present_errors'),
                'diagnostics': diagnostics,
                'target_met': False,
            }
            cpu_samples = manifest.get('_collected_cpu_samples')
            if cpu_samples is not None:
                failure['cpu_samples'] = cpu_samples
            (local_dir / 'summary.json').write_text(
                json.dumps(failure, indent=2, sort_keys=True) + '\n', encoding='utf-8')
            raise BenchmarkError(
                f'new-game capture incomplete: {reason}. Artifacts and summary: '
                f'{local_dir}')

        requested_duration = manifest.get('requested_duration_seconds')
        if (isinstance(requested_duration, bool) or
                not isinstance(requested_duration, (int, float)) or
                not math.isfinite(requested_duration) or
                not math.isclose(requested_duration, args.duration_seconds,
                                 rel_tol=0, abs_tol=1e-9)):
            raise BenchmarkError('runtime manifest duration does not match the requested duration')
        metrics = summarize_presentations(frames, manifest, args.duration_seconds)
        cpu_samples = manifest.get('_collected_cpu_samples')
        summary = {
            'run_id': args.run_id,
            'capture_source': 'new_game',
            'status': ('diagnostic_only' if metrics['diagnostic_only'] else
                       'complete' if metrics['target_met'] else 'target_not_met'),
            'requested_duration_seconds': args.duration_seconds,
            'runtime_manifest_sha256': _sha256((local_dir / 'manifest.json').read_bytes()),
            'diagnostics': diagnostics,
            **metrics,
        }
        if cpu_samples is not None:
            summary['cpu_samples'] = cpu_samples
        (local_dir / 'summary.json').write_text(
            json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + '\n', encoding='utf-8')
        if not metrics['target_met'] and not metrics['diagnostic_only']:
            raise BenchmarkError(
                f"requested 60 FPS target was not met: "
                f"{metrics['successful_present_count']} successful presents in "
                f"{metrics['measured_window_seconds']:.9f}s measured "
                f"(requested {args.duration_seconds:.9f}s; "
                f"{metrics['successful_present_fps']:.3f} FPS); "
                f"first-present latency {metrics['first_present_latency_ns']} ns; "
                f"1% low {metrics['one_percent_low_fps']:.3f} FPS; "
                f"p99 gap {metrics['p99_inter_present_gap_ns']} ns; "
                f"max gap {metrics['maximum_inter_present_gap_ns']} ns; "
                f"errors {metrics['present_errors']}. "
                f"Durable summary: {local_dir / 'summary.json'}")
        return summary
    except Exception as error:
        if storage is not None and remote_root is not None:
            try:
                _retain_unverified_failure_artifacts(
                    storage, remote_root, args.run_id, local_dir, token,
                    command_acknowledged=command_acknowledged)
            except Exception:
                pass
        failure = {'run_id': args.run_id, 'capture_source': 'new_game',
                   'status': 'incomplete', 'error': f'{type(error).__name__}: {error}'}
        summary_path = local_dir / 'summary.json'
        if not summary_path.exists():
            summary_path.write_text(json.dumps(failure, indent=2, sort_keys=True) + '\n',
                                    encoding='utf-8')
        raise
    finally:
        client.close()
        if storage is not None:
            active_error = sys.exc_info()[0] is not None
            try:
                storage.close()
            except Exception:
                if not active_error:
                    raise


def main(argv=None):
    args = parse_args(argv)
    try:
        summary = capture(args)
    except Exception as error:
        print(f'capture failed: {error}', file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
