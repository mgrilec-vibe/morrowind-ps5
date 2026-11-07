#!/usr/bin/env python3
"""Summarize SIGPROF instruction-pointer samples against an exact linked ELF."""
from __future__ import annotations

import argparse
from bisect import bisect_right
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys

MAX_SAMPLE_FILE_BYTES = 4 * 1024 * 1024
MAX_RECORDED_SAMPLES = 16_384
MAX_CALLERS_PER_SAMPLE = 8
MAX_NM_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_ELF_BYTES = 256 * 1024 * 1024
MAX_REPORTED_MODULES = 256
MAX_SEGMENTS_PER_MODULE = 64
MAX_KNOWN_IMPORTS = 4096
MAX_REPORTED_OFFSETS = 32
UINT64_LIMIT = 1 << 64
MAX_COUNT = (1 << 63) - 1
ADDRESS = re.compile(r"0x[0-9a-fA-F]{1,16}\Z")


class SummaryError(ValueError):
    pass


def _integer(value, label, *, minimum=0, maximum=MAX_COUNT):
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise SummaryError(f"{label} must be an integer from {minimum} through {maximum}")
    return value


def _address(value, label):
    if not isinstance(value, str) or not ADDRESS.fullmatch(value):
        raise SummaryError(f"{label} must be a hexadecimal address string")
    return int(value, 16)


def _canonical_address(value, label):
    address = _address(value, label)
    if address > 0x00007fffffffffff and address < 0xffff800000000000:
        raise SummaryError(f"{label} must be a canonical 64-bit address")
    return address


def _metadata_name(value, label):
    if not isinstance(value, str) or not value or "\0" in value or len(value) > 4096:
        raise SummaryError(f"{label} must be a non-empty string of at most 4096 characters")
    return value


def _read_module_metadata(data):
    modules = data.get("modules", [])
    if not isinstance(modules, list) or len(modules) > MAX_REPORTED_MODULES:
        raise SummaryError(f"modules must be a list of at most {MAX_REPORTED_MODULES} entries")
    parsed_modules = []
    for module_index, module in enumerate(modules):
        label = f"modules[{module_index}]"
        if not isinstance(module, dict):
            raise SummaryError(f"{label} must be an object")
        name = _metadata_name(module.get("name"), f"{label}.name")
        module_id = _integer(module.get("id"), f"{label}.id")
        segments = module.get("segments")
        if not isinstance(segments, list) or len(segments) > MAX_SEGMENTS_PER_MODULE:
            raise SummaryError(f"{label}.segments must be a list of at most {MAX_SEGMENTS_PER_MODULE} entries")
        parsed_segments = []
        for segment_index, segment in enumerate(segments):
            segment_label = f"{label}.segments[{segment_index}]"
            if not isinstance(segment, dict):
                raise SummaryError(f"{segment_label} must be an object")
            start = _canonical_address(segment.get("address"), f"{segment_label}.address")
            size = _integer(segment.get("size"), f"{segment_label}.size", minimum=1, maximum=UINT64_LIMIT - 1)
            end = start + size
            if end > UINT64_LIMIT:
                raise SummaryError(f"{segment_label} address range overflow")
            _canonical_address(f"0x{end - 1:x}", f"{segment_label}.end")
            if (start <= 0x00007fffffffffff) != (end - 1 <= 0x00007fffffffffff):
                raise SummaryError(f"{segment_label} address range is not canonical")
            protection = _integer(segment.get("protection"), f"{segment_label}.protection",
                                  maximum=(1 << 32) - 1)
            parsed_segments.append({
                "address": start,
                "end": end,
                "size": size,
                "protection": protection,
            })
        parsed_modules.append({"name": name, "id": module_id, "segments": parsed_segments})

    query_errors = _integer(data.get("module_query_errors", 0), "module_query_errors")
    query_limit = data.get("module_query_limit_reached", False)
    if not isinstance(query_limit, bool):
        raise SummaryError("module_query_limit_reached must be a boolean")

    imports = data.get("known_imports", [])
    if not isinstance(imports, list) or len(imports) > MAX_KNOWN_IMPORTS:
        raise SummaryError(f"known_imports must be a list of at most {MAX_KNOWN_IMPORTS} entries")
    parsed_imports = []
    for index, known_import in enumerate(imports):
        label = f"known_imports[{index}]"
        if not isinstance(known_import, dict):
            raise SummaryError(f"{label} must be an object")
        name = _metadata_name(known_import.get("name"), f"{label}.name")
        address = known_import.get("address")
        _canonical_address(address, f"{label}.address")
        parsed_imports.append({"name": name, "address": address})
    return parsed_modules, query_errors, query_limit, parsed_imports

def _read_caller_metadata(data, recorded_count):
    keys = ("caller_records", "sampling_stack_matches", "stack_bounds_available")
    if not any(key in data for key in keys + ("stack_bounds_error",)):
        return {}
    if any(key not in data for key in keys):
        raise SummaryError("caller metadata fields must be provided together")

    bounds_available = data["stack_bounds_available"]
    callers = data["caller_records"]
    matches = data["sampling_stack_matches"]
    if not isinstance(bounds_available, bool):
        raise SummaryError("stack_bounds_available must be a boolean")
    if not isinstance(callers, list) or len(callers) != recorded_count:
        raise SummaryError("caller_records length must equal recorded_count")
    if not isinstance(matches, list) or len(matches) != recorded_count:
        raise SummaryError("sampling_stack_matches length must equal recorded_count")
    if bounds_available:
        if "stack_bounds_error" in data:
            raise SummaryError("stack_bounds_error must be absent when stack bounds are available")
    else:
        error = data.get("stack_bounds_error")
        if not isinstance(error, str) or not error or len(error) > 128 or "\0" in error:
            raise SummaryError("stack_bounds_error must describe unavailable stack bounds")

    parsed_callers = []
    for index, record in enumerate(callers):
        label = f"caller_records[{index}]"
        if not isinstance(record, list) or len(record) > MAX_CALLERS_PER_SAMPLE:
            raise SummaryError(f"{label} must contain at most {MAX_CALLERS_PER_SAMPLE} addresses")
        parsed = []
        for caller_index, caller in enumerate(record):
            address = _canonical_address(caller, f"{label}[{caller_index}]")
            if address < 0x10000 or not (address >> 47 == 0 or address >> 47 == 0x1ffff):
                raise SummaryError(f"{label}[{caller_index}] must be a valid user PC")
            parsed.append(caller)
        parsed_callers.append(parsed)

    for index, matched in enumerate(matches):
        if not isinstance(matched, bool):
            raise SummaryError(f"sampling_stack_matches[{index}] must be a boolean")
        if not matched and parsed_callers[index]:
            raise SummaryError(f"caller_records[{index}] must be empty when the sampling stack does not match")
        if not bounds_available and matched:
            raise SummaryError(f"sampling_stack_matches[{index}] cannot match unavailable stack bounds")

    return {
        "caller_records": parsed_callers,
        "sampling_stack_matches": matches,
        "stack_bounds_available": bounds_available,
        **({"stack_bounds_error": data["stack_bounds_error"]} if not bounds_available else {}),
    }



def _build_unique_interval_ranges(intervals):
    events = []
    for start, end, key in intervals:
        events.append((start, True, key))
        events.append((end, False, key))
    events.sort()
    starts = []
    ends = []
    locations = []
    active = set()
    index = 0
    while index < len(events):
        address = events[index][0]
        group_end = index
        while group_end < len(events) and events[group_end][0] == address:
            group_end += 1
        for _, is_start, key in events[index:group_end]:
            if not is_start:
                active.remove(key)
        for _, is_start, key in events[index:group_end]:
            if is_start:
                active.add(key)
        if group_end < len(events):
            next_address = events[group_end][0]
            if active and next_address > address:
                starts.append(address)
                ends.append(next_address)
                locations.append(next(iter(active)) if len(active) == 1 else None)
        index = group_end
    return starts, ends, locations


def _build_executable_module_ranges(modules):
    intervals = []
    for module_index, module in enumerate(modules):
        for segment_index, segment in enumerate(module["segments"]):
            if segment["protection"] & 4:
                intervals.append((segment["address"], segment["end"],
                                  (module_index, segment_index)))
    return _build_unique_interval_ranges(intervals)


def _build_function_ranges(functions):
    return _build_unique_interval_ranges(
        (start, end, function_index)
        for function_index, (start, end, _) in enumerate(functions)
    )


def _find_interval_location(address, starts, ends, locations):
    range_index = bisect_right(starts, address) - 1
    if range_index < 0 or address >= ends[range_index]:
        return False, None
    return True, locations[range_index]


def load_samples(path):
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise SummaryError(f"cannot read samples file: {error}") from error
    if not raw or len(raw) > MAX_SAMPLE_FILE_BYTES:
        raise SummaryError(f"samples file must be non-empty and no larger than {MAX_SAMPLE_FILE_BYTES} bytes")
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as error:
        raise SummaryError(f"samples file is not valid JSON: {error}") from error
    if not isinstance(data, dict) or isinstance(data.get("version"), bool) or data.get("version") != 1:
        raise SummaryError("samples must be a JSON object with version 1")
    if data.get("method") != "SIGPROF/ITIMER_PROF":
        raise SummaryError('method must be "SIGPROF/ITIMER_PROF"')
    interval = _integer(data.get("requested_interval_us"), "requested_interval_us", minimum=1, maximum=1_000_000_000)
    anchor_name = data.get("anchor_symbol")
    if not isinstance(anchor_name, str) or not anchor_name or "\0" in anchor_name:
        raise SummaryError("anchor_symbol must be a non-empty string")
    anchor_runtime = _address(data.get("anchor_address"), "anchor_address")
    sample_count = _integer(data.get("sample_count"), "sample_count")
    recorded_count = _integer(data.get("recorded_count"), "recorded_count", maximum=MAX_RECORDED_SAMPLES)
    dropped_count = _integer(data.get("dropped_count"), "dropped_count")
    invalid_context_count = _integer(data.get("invalid_context_count"), "invalid_context_count")
    if recorded_count + dropped_count != sample_count:
        raise SummaryError("recorded_count + dropped_count must equal sample_count")
    records = data.get("pc_records")
    if not isinstance(records, list) or len(records) != recorded_count:
        raise SummaryError("pc_records length must equal recorded_count")
    pcs = [_address(pc, f"pc_records[{index}]") for index, pc in enumerate(records)]
    frame_ids = None
    if "frame_ids" in data:
        raw_frame_ids = data["frame_ids"]
        if not isinstance(raw_frame_ids, list) or len(raw_frame_ids) != recorded_count:
            raise SummaryError("frame_ids length must equal recorded_count")
        frame_ids = [
            _integer(frame_id, f"frame_ids[{index}]", maximum=(1 << 32) - 1)
            for index, frame_id in enumerate(raw_frame_ids)
        ]
    caller_metadata = _read_caller_metadata(data, recorded_count)
    modules, query_errors, query_limit, known_imports = _read_module_metadata(data)
    return {
        "requested_interval_us": interval,
        "anchor_symbol": anchor_name,
        "anchor_address": anchor_runtime,
        "sample_count": sample_count,
        "recorded_count": recorded_count,
        "dropped_count": dropped_count,
        "invalid_context_count": invalid_context_count,
        "modules": modules,
        "module_query_errors": query_errors,
        "module_query_limit_reached": query_limit,
        "known_imports": known_imports,
        "pc_records": pcs,
        "frame_ids": frame_ids,
        **caller_metadata,
    }


def _read_load_ranges(elf_path):
    try:
        size = elf_path.stat().st_size
        if size <= 0 or size > MAX_ELF_BYTES:
            raise SummaryError(f"ELF must be non-empty and no larger than {MAX_ELF_BYTES} bytes")
        with elf_path.open("rb") as stream:
            header = stream.read(64)
    except OSError as error:
        raise SummaryError(f"cannot read ELF: {error}") from error
    if len(header) < 16 or header[:4] != b"\x7fELF":
        raise SummaryError("ELF file has an invalid ELF identification")
    elf_class, encoding = header[4], header[5]
    if elf_class not in (1, 2) or encoding not in (1, 2):
        raise SummaryError("ELF class or byte order is unsupported")
    endian = "<" if encoding == 1 else ">"
    try:
        if elf_class == 2:
            if len(header) < 64:
                raise SummaryError("ELF64 header is truncated")
            e_phoff = struct.unpack_from(endian + "Q", header, 32)[0]
            e_phentsize, e_phnum = struct.unpack_from(endian + "HH", header, 54)
            min_ph_size = 56
            fields = endian + "IIQQQQQQ"
        else:
            if len(header) < 52:
                raise SummaryError("ELF32 header is truncated")
            e_phoff = struct.unpack_from(endian + "I", header, 28)[0]
            e_phentsize, e_phnum = struct.unpack_from(endian + "HH", header, 42)
            min_ph_size = 32
            fields = endian + "IIIIIIII"
        if e_phnum == 0xFFFF or e_phnum > 8192 or e_phentsize < min_ph_size:
            raise SummaryError("ELF program header table is unsupported")
        if e_phoff > size or e_phnum * e_phentsize > size - e_phoff:
            raise SummaryError("ELF program header table is out of file bounds")
        ranges = []
        with elf_path.open("rb") as stream:
            for index in range(e_phnum):
                stream.seek(e_phoff + index * e_phentsize)
                entry = stream.read(e_phentsize)
                if len(entry) != e_phentsize:
                    raise SummaryError("ELF program header table is truncated")
                values = struct.unpack_from(fields, entry)
                p_type = values[0]
                if elf_class == 2:
                    p_flags, p_vaddr, p_memsz = values[1], values[3], values[6]
                else:
                    p_vaddr, p_memsz, p_flags = values[2], values[5], values[6]
                if p_type == 1 and p_memsz:
                    ranges.append((p_vaddr, p_vaddr + p_memsz, bool(p_flags & 1)))
        if not ranges:
            raise SummaryError("ELF has no non-empty PT_LOAD segments")
        return ranges
    except (struct.error, OverflowError) as error:
        raise SummaryError(f"cannot parse ELF program headers: {error}") from error


def _find_nm():
    for name in ("llvm-nm", "nm"):
        path = shutil.which(name)
        if path:
            return path
    raise SummaryError("neither llvm-nm nor nm is available on PATH")


def _read_symbols(elf_path, anchor_symbol):
    nm = _find_nm()
    try:
        process = subprocess.run(
            [nm, "-n", "-S", "--defined-only", "-C", str(elf_path)],
            check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SummaryError(f"cannot run {Path(nm).name}: {error}") from error
    if process.returncode:
        message = process.stderr.decode("utf-8", "replace").strip()
        raise SummaryError(f"{Path(nm).name} failed ({process.returncode}): {message}")
    if len(process.stdout) > MAX_NM_OUTPUT_BYTES:
        raise SummaryError(f"{Path(nm).name} output exceeds {MAX_NM_OUTPUT_BYTES} bytes")
    anchor_rows = []
    functions = []
    for line in process.stdout.decode("utf-8", "replace").splitlines():
        fields = line.split(None, 3)
        if len(fields) != 4:
            continue
        address_text, size_text, symbol_type, name = fields
        if not re.fullmatch(r"[0-9a-fA-F]+", address_text) or not re.fullmatch(r"[0-9a-fA-F]+", size_text):
            continue
        address, size = int(address_text, 16), int(size_text, 16)
        if name == anchor_symbol:
            anchor_rows.append(address)
        if symbol_type in ("t", "T") and size > 0 and address + size <= (1 << 64):
            functions.append((address, address + size, name))
    if len(anchor_rows) != 1:
        raise SummaryError(f"anchor symbol {anchor_symbol!r} must resolve to exactly one defined symbol (found {len(anchor_rows)})")
    return anchor_rows[0], functions


def _digest_file(path):
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as error:
        raise SummaryError(f"cannot hash ELF: {error}") from error
    return digest.hexdigest()


def summarize(samples_path, elf_path, frame_id=None):
    samples = load_samples(samples_path)
    if frame_id is not None:
        frame_id = _integer(frame_id, "frame_id", maximum=(1 << 32) - 1)
        if samples["frame_ids"] is None:
            raise SummaryError("cannot filter by frame ID: sample artifact has no frame_ids attribution")
        selected_indices = [
            index for index, sample_frame_id in enumerate(samples["frame_ids"])
            if sample_frame_id == frame_id
        ]
    else:
        selected_indices = list(range(samples["recorded_count"]))
    selected_sample_count = len(selected_indices)
    samples["pc_records"] = [samples["pc_records"][index] for index in selected_indices]
    if samples["frame_ids"] is not None:
        samples["frame_ids"] = [samples["frame_ids"][index] for index in selected_indices]
    if "caller_records" in samples:
        samples["caller_records"] = [samples["caller_records"][index] for index in selected_indices]
        samples["sampling_stack_matches"] = [
            samples["sampling_stack_matches"][index] for index in selected_indices
        ]
    elf = Path(elf_path)
    try:
        if not elf.is_file():
            raise SummaryError("ELF path must name a regular file")
        if elf.stat().st_size > MAX_ELF_BYTES:
            raise SummaryError(f"ELF must be no larger than {MAX_ELF_BYTES} bytes")
    except OSError as error:
        raise SummaryError(f"cannot access ELF: {error}") from error
    load_ranges = _read_load_ranges(elf)
    anchor_link, functions = _read_symbols(elf, samples["anchor_symbol"])
    relocation = samples["anchor_address"] - anchor_link
    function_range_starts, function_range_ends, function_range_locations = (
        _build_function_ranges(functions)
    )
    module_range_starts, module_range_ends, module_range_locations = _build_executable_module_ranges(
        samples["modules"])
    counts = {}
    unknown = 0
    outside_image = 0
    unmapped_module_pcs = 0
    ambiguous_module_pcs = 0
    module_counts = {}
    module_offsets = {}
    for runtime_pc in samples["pc_records"]:
        link_pc = runtime_pc - relocation
        in_image = any(start <= link_pc < end for start, end, _ in load_ranges)
        if not in_image:
            outside_image += 1
            covered, key = _find_interval_location(
                runtime_pc, module_range_starts, module_range_ends, module_range_locations)
            if not covered:
                unmapped_module_pcs += 1
                continue
            if key is None:
                unmapped_module_pcs += 1
                ambiguous_module_pcs += 1
                continue
            module_index, segment_index = key
            module_counts[key] = module_counts.get(key, 0) + 1
            offset = runtime_pc - samples["modules"][module_index]["segments"][segment_index]["address"]
            offsets = module_offsets.setdefault(key, {})
            offsets[offset] = offsets.get(offset, 0) + 1
            continue
        if not any(executable and start <= link_pc < end for start, end, executable in load_ranges):
            unknown += 1
            continue
        covered, function_index = _find_interval_location(
            link_pc, function_range_starts, function_range_ends, function_range_locations)
        if not covered or function_index is None:
            unknown += 1
            continue
        name = functions[function_index][2]
        counts[name] = counts.get(name, 0) + 1
    denominator = selected_sample_count
    function_rows = [
        {"function": name, "sample_count": count,
         "percentage_of_selected_samples": round(100.0 * count / denominator, 6) if denominator else 0.0}
        for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]
    module_rows = []
    for (module_index, segment_index), sample_count in sorted(
            module_counts.items(),
            key=lambda item: (-item[1], samples["modules"][item[0][0]]["name"],
                              samples["modules"][item[0][0]]["id"],
                              samples["modules"][item[0][0]]["segments"][item[0][1]]["address"])):
        module = samples["modules"][module_index]
        segment = module["segments"][segment_index]
        top_offsets = sorted(
            module_offsets[(module_index, segment_index)].items(),
            key=lambda item: (-item[1], item[0]),
        )[:MAX_REPORTED_OFFSETS]
        module_rows.append({
            "name": module["name"],
            "id": module["id"],
            "segment_address": f"0x{segment['address']:x}",
            "segment_size": segment["size"],
            "protection": segment["protection"],
            "sample_count": sample_count,
            "top_offsets": [
                {"offset": f"0x{offset:x}", "sample_count": count}
                for offset, count in top_offsets
            ],
        })
    classified = sum(counts.values())
    result = {
        "version": 1,
        "method": "SIGPROF/ITIMER_PROF",
        "sampling_interval_us": samples["requested_interval_us"],
        "measurement_note": "CPU instruction-pointer sample counts are not wall-clock FPS and are not measured CPU time; the requested sampling interval is not CPU time.",
        "count_scope": "selected_sample_count",
        "elf_sha256": _digest_file(elf),
        "anchor_symbol": samples["anchor_symbol"],
        "anchor_link_address": f"0x{anchor_link:x}",
        "anchor_runtime_address": f"0x{samples['anchor_address']:x}",
        "runtime_relocation": relocation,
        "frame_id_filter": frame_id,
        "frame_attribution_available": samples["frame_ids"] is not None,
        "selected_sample_count": selected_sample_count,
        "total_sample_count": samples["sample_count"],
        "total_recorded_count": samples["recorded_count"],
        "total_dropped_count": samples["dropped_count"],
        "total_invalid_context_count": samples["invalid_context_count"],
        "classified_count": classified,
        "unknown_count": unknown,
        "outside_image_count": outside_image,
        "functions": function_rows,
        "module_query_errors": samples["module_query_errors"],
        "module_query_limit_reached": samples["module_query_limit_reached"],
        "known_imports": samples["known_imports"],
        "reported_module_locations": module_rows,
        "unmapped_pc_count": unmapped_module_pcs,
        "ambiguous_module_pc_count": ambiguous_module_pcs,
    }
    if "caller_records" in samples:
        result.update({
            "caller_record_count": sum(bool(record) for record in samples["caller_records"]),
            "sampling_stack_match_count": sum(samples["sampling_stack_matches"]),
            "stack_bounds_available": samples["stack_bounds_available"],
            **({"stack_bounds_error": samples["stack_bounds_error"]}
               if not samples["stack_bounds_available"] else {}),
        })
    return result



def _parse_frame_id(value):
    try:
        frame_id = int(value, 10)
    except ValueError as error:
        raise argparse.ArgumentTypeError("frame ID must be an unsigned 32-bit integer") from error
    if not 0 <= frame_id <= (1 << 32) - 1:
        raise argparse.ArgumentTypeError("frame ID must be an unsigned 32-bit integer")
    return frame_id


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", required=True, type=Path, help="cpu-samples.json")
    parser.add_argument("--elf", required=True, type=Path, help="exact linked build/.../build/llvm-pie.elf")
    parser.add_argument("--output", type=Path, help="write JSON to a new path (never overwrite)")
    parser.add_argument("--frame-id", type=_parse_frame_id,
                        help="summarize only samples attributed to this frame ID (requires frame_ids)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        result = summarize(args.samples, args.elf, frame_id=args.frame_id)
        rendered = json.dumps(result, indent=2, sort_keys=True, allow_nan=False) + "\n"
        if args.output is None:
            sys.stdout.write(rendered)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            descriptor = os.open(args.output, flags, 0o666)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(rendered)
    except (SummaryError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
