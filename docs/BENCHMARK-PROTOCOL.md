# Benchmark runtime protocol

The benchmark runtime is opt-in. It reads one JSON configuration during startup. The document must be strict JSON (not general YAML), at most 64 KiB, and must not use duplicate keys. A missing file leaves benchmarking disabled. Invalid configuration disables the feature. Scenario files and network requests are also strict JSON and have bounded sizes.

The OpenMW core performance optimizations described in historical reports have been reverted. The graphics, native, build, benchmark, and control work documented here is retained. This protocol does not claim current performance results; see [validation](VALIDATION.md#rendering-and-performance) for the rollback scope.

## Configuration

```json
{
  "version": 1,
  "enabled": true,
  "control": {
    "enabled": true,
    "bind": "127.0.0.1",
    "port": 9137,
    "token": "0123456789abcdef0123456789abcdef"
  },
  "capture": { "enabled": true, "cpu_sampling": false, "max_frames": 36000 },
  "startup_scenario": "route.json"
}
```

`version` must be `1`. `enabled` is required. When `enabled` is false, no control worker or capture timing runs. `control` and `capture` are optional; if present, their `enabled` fields are required. `max_frames` is from 1 through 1,000,000. When control is enabled, `token` is required and must be 32–128 hexadecimal characters. The token is a shared secret; keep the control socket on a trusted interface and do not expose it to an untrusted network. `startup_scenario` is optional. The runtime uses a fixed workspace root (`/download0/benchmark` on PS5); host test code can pass a local root through the non-PS5 C++ API, but no network command can select a path.
`capture.cpu_sampling` is optional and defaults to `false`. Set it to `true` only for diagnostic runs. The runtime starts SIGPROF sampling when the capture window activates and stops it before writing the run artifacts. Unsupported platforms and sampler start, stop, or write errors make the capture incomplete; there is no fallback sampler.

With a valid enabled configuration, the runtime creates `config`, `user`, `cache`, `saves`, `scenarios`, and `runs` below the workspace and publishes the isolated-path flag before engine configuration is read. Put save files in `saves/` and scenarios in `scenarios/`. A save name is a single filename, not a path.

## Scenario

A scenario file is strict JSON, at most 1 MiB:

```json
{
  "version": 1,
  "save": "route.ess",
  "warmup_seconds": 5,
  "duration_seconds": 120,
  "events": [
    { "time": 0, "input": { "forward": 1, "strafe": 0 } },
    { "time": 10, "input": { "forward": 0, "strafe": 1, "run": true } }
  ],
  "checkpoints": [
    { "time": 15, "cell": "Balmora", "x": 100, "y": 200, "z": 10, "tolerance": 5 }
  ]
}
```

`save`, `warmup_seconds`, `duration_seconds`, and `events` are required. Duration must be positive and is capped at one hour; warmup may be zero and is capped at one hour. Event times are nondecreasing simulation seconds from the scenario-ready origin and must be within the capture duration. Events set the complete input state; omitted axes default to zero and omitted buttons to false. `forward`, `strafe`, `look_x`, and `look_y` are finite numbers in [-1, 1]. Buttons are `jump`, `activate`, `attack`, `run`, and `sneak` booleans.

`checkpoints` is optional and has nondecreasing simulation-second times. Each checkpoint must specify a `cell`, a complete `x/y/z` position plus `tolerance`, or a complete `rot_x/rot_y/rot_z` plus `rotation_tolerance`. A checkpoint mismatch invalidates the capture. Position uses the player actor reference position; rotation uses its Euler rotation. These fields do not describe camera orientation.

Warmup and capture duration are measured with a monotonic wall clock. Event and checkpoint schedules use engine simulation seconds. This separates stable route scheduling from the wall-clock capture window. Loading, paused or skipped outer frames, physical input during a run, and failed checkpoints invalidate a run. Cell streaming stalls remain part of the measured route.

## TCP control protocol

The server accepts one client at a time. Each message is one UTF-8 JSON object followed by `\n`; each request must be at most 65,536 bytes. A request has `version: 1`, a positive integer `id`, the configured `token`, and a `command`. Replies are newline-delimited JSON with the same `id`, `accepted`, `complete`, optional `error`, and a `status` snapshot. A command reply with `accepted: true` means queued, not completed. Poll `status` until the requested state is reached. For asynchronous command outcomes, match `status.last_command_id` to the request id and inspect `status.last_command_error`.

Example request:

```json
{"version":1,"id":1,"token":"0123456789abcdef0123456789abcdef","command":"status"}
```

Commands:

- `status`: return the latest published status.
- `load_save`: provide `save`, a filename below `saves/`. The engine must finish loading before the runtime reports the world ready.
- `run_scenario`: provide `scenario` and unique `run_id`. The scenario save must be the currently loaded save. Existing run paths are never overwritten.
- `new_game`: provide a unique `run_id` and finite `duration_seconds` greater than zero and no greater than 3600. Start the normal new-game flow and automatically capture from the first ready, unpaused world frame with zero warmup. No save or scenario file is required. Existing run paths are never overwritten.
- `stop_capture`: stop an active warmup or capture and finalize it as incomplete.
- `ui_action`: provide `action` as exactly one of `menu`, `settings`, `settings_scripts`, or `close_settings`. `menu` executes OpenMW's normal `A_GameMenu` action and reports `ui_action_failed` if the `GM_MainMenu` mode is unchanged; it does not force-close modal dialogs. `settings` opens the settings window if it is not already visible; `settings_scripts` opens it if needed and selects its existing Scripts tab. Both settings actions report `ui_action_failed` when an incompatible GUI or modal state is active and leave the UI unchanged. `close_settings` closes the settings window only when visible. Actions run on the game thread and are rejected while capture is loading, waiting for the world, warming, or capturing, or while screenshot readback or encoding is active. They do not run scripts, advance gameplay, or write game saves. They remain available during ordinary paused-world and menu states. Poll until `last_command_id` matches the request id and check `last_command_error`. Do not assume every menu toggle succeeds during chargen: the Name modal is not bypassed, and `menu` can be rejected with `ui_action_failed`.

Status includes `ready`, `game_state`, `run_id`, `capture_state`, `completed`, `manifest`, `frames`, `loaded_save`, `error`, `last_command_id`, and `last_command_error`. `capture_state` is `idle`, `loading`, `waiting_world`, `warming`, `capturing`, `complete`, `incomplete`, or `error`. `completed` is true only after the CSV and manifest have been finalized successfully. A client disconnect releases that client's input lease. An unauthenticated client cannot interrupt a different authenticated run.

## Output and timing

Each run writes `runs/<run_id>/frames.csv` and `runs/<run_id>/manifest.json` after measurement, not during measured frame callbacks. `manifest.frames_file` is the basename `frames.csv`, relative to the run directory. An incomplete run is still finalized with `status: "incomplete"` and an explanatory `reason`; consumers must reject it rather than report zero FPS. `frame_count` is the number of CSV data rows. `frame_capacity` is only the preallocated row limit, not an expected frame count. The manifest includes a SHA-256 hash of the CSV.
When `capture.cpu_sampling` is enabled, the runtime writes `runs/<run_id>/cpu-samples.json` after stopping the sampler. The manifest sets `cpu_sampling_enabled` and, only when the file was written and hashed, includes `cpu_samples_file: "cpu-samples.json"` and `cpu_samples_sha256`. The artifact contains at most 16,384 program-counter records plus sample, dropped, and invalid-context counts. Its `frame_ids` array is parallel to `pc_records`; each element identifies the CSV `frame_id` for that sample, or `0` when no outer frame is identified. Optional `caller_records` provide up to eight candidate PCs per record, with parallel `sampling_stack_matches` flags; these candidates are not a guaranteed call stack or unwind. `stack_bounds_available` reports bounds availability, and `stack_bounds_error` is optional. Host collection enforces an exact basename, a 4 MiB download limit, JSON/schema validity, and the manifest hash. A promised but missing or invalid artifact fails collection, including for incomplete captures.

If an incomplete sampled run has no artifact declaration, the host tries to retain a bounded `cpu-samples.json` file if one exists. It marks this partial file unverified because the manifest has no hash for it.

CPU sampling uses a 1 ms `ITIMER_PROF` interval and a `SIGPROF` handler on the capture thread. Sampling adds signal/timer work to the measured process and can perturb frame timing. Its periodic samples represent process CPU time, not wall time, GPU time, or exact instruction frequency; capped records, dropped samples, invalid contexts, and sampling bias must be considered. Treat FPS from sampled runs as diagnostic only. A sampled run cannot pass the 60 FPS target verdict.

The PS5 signal-context prefix and RIP offset used by the sampler are documented and compile-time checked in `source-overlays/openmw/apps/openmw/ps5cpusampler.cpp`. That module cites the PS5 payload SDK `platform/include/ps5platform/context.h` as its primary layout reference and the console probe used to verify RIP at offset `0xe0`.

The isolated user path is `/download0/benchmark/user`; OpenMW writes screenshots below its `screenshots/` subdirectory. Set `screenshot format = png` in the effective settings. The PS5 build includes the OpenSceneGraph PNG writer. The host tool snapshots existing screenshot names before requesting a screenshot, then downloads exactly one new, complete PNG without re-encoding it. A failed or unavailable encoder/output is reported as missing PNG output. Screenshot readback and encoding are asynchronous, so `new_game` and `run_scenario` requests are rejected with `screenshot_active` while this work is pending. Do not request a screenshot during a measured capture: image readback adds work outside the benchmark's intended frame timings.

CSV columns are:

`frame_id,phase,scenario_time_ns,outer_interval_ns,update_ns,render_ns,lua_wait_ns,limiter_ns,checkpoint_index,paused,loading,cell_id,player_x,player_y,player_z,player_rot_x,player_rot_y,player_rot_z,present_count,present_errors,present_first_ns,present_last_ns,present_max_gap_ns,swap_ns,stage_input_ns,stage_sound_ns,stage_lua_sync_update_ns,stage_state_ns,stage_script_ns,stage_mechanics_ns,stage_physics_ns,stage_world_ns,stage_gui_ns,world_weather_ns,world_navigator_ns,world_player_ns,world_debug_draw_ns,world_scene_ns,world_rendering_ns,world_sound_ns,world_spell_preload_ns,world_navigation_wait_ns,lua_new_game_ns,lua_input_events_ns,lua_menu_events_ns,lua_input_actions_ns,lua_menu_frame_ns,lua_player_frame_ns,lua_delayed_actions_ns,lua_ui_mode_changed_ns,stage_focus_ns`

`frame_id` is the benchmark outer-loop identifier, not an OSG, native-present, or displayed-frame count. `outer_interval_ns` is wall time from one captured outer-loop start to the next and includes limiter time; the first captured record begins at the capture onset within its outer iteration. Component times are the supplied update, render, Lua-wait, and limiter durations for that captured interval. `scenario_time_ns` is simulation time relative to scenario readiness. `cell_id` identifies a cell-name transition. Position and Euler rotation are player actor reference-data values. No GPU or physical display timing is claimed.

The `stage_*_ns` columns report the existing Input, Sound, LuaSyncUpdate, State, Script, Mechanics, Physics, World, and Gui `ScopedProfile` durations as integer nanoseconds in CPU-sampling diagnostic captures. `-1` means that a profile value was unavailable; clean FPS captures leave all nine columns at `-1` and do not enable extra engine-stat collection. These scopes can include nested engine work; do not sum them as independent frame components. Diagnostic captures enable engine-stat collection only if it was previously off and restore the prior state after capture.

The eight `lua_*_ns` columns are `lua_new_game_ns`, `lua_input_events_ns`, `lua_menu_events_ns`, `lua_input_actions_ns`, `lua_menu_frame_ns`, `lua_player_frame_ns`, `lua_delayed_actions_ns`, and `lua_ui_mode_changed_ns`. They report Lua-phase CPU-sampling diagnostics in integer nanoseconds, not clean performance evidence. `-1` is the source sentinel for a disabled or unmeasured phase. These timings include diagnostic overhead and are not GPU or display timing.

The appended `stage_focus_ns` column reports the existing Focus `ScopedProfile` duration in integer nanoseconds. It uses the existing profile value and adds no clock read. `-1` means the profile was unavailable. Only CPU-sampling diagnostic captures report this profile value; sampled FPS is diagnostic-only and cannot pass the 60 FPS target verdict.

The `world_*_ns` columns report nanosecond durations for the existing World updateWeather, updateNavigator, player update, physics debugDraw, scene update, rendering update, sound-listener update, spell-preload call, and required-tile navigation wait/reset block, respectively. They are populated only in CPU-sampling diagnostic captures. `-1` means the operation did not run or its value was unavailable; in particular, spell preload is `-1` when its timer did not expire, and navigation wait is `-1` when no cell load was pending. Clean FPS captures leave all nine columns at `-1` and perform no substage clock reads. Diagnostic captures check the opt-in flag once per World update and read the monotonic clock around each executed substage; this timing overhead is diagnostic-only. These durations cover calls/blocks as named and can overlap with other profile scopes, so do not add them to `stage_*_ns` values or to derive frame duration.

The presentation fields count successful EGL swaps and failed swaps separately. First and last presentation times are monotonic nanoseconds relative to capture start. The maximum gap is between successive successful completions; a cross-frame gap belongs to its ending frame. `swap_ns` is elapsed CPU time inside EGL swap calls, including failed calls. It is a subset of rendering time, not GPU execution time.

The manifest identifies `capture_source`, requested duration, measured `duration_ns`, aggregate presentation counts and timestamps, and `present_evidence`. New-game captures use `capture_source: "new_game"` and report `new_game_setup_ns`, elapsed monotonic nanoseconds from the new-game command to the first ready, unpaused world frame where capture starts. This setup time is outside measured capture duration and does not change capture start, duration, or FPS math. Scenario captures report `new_game_setup_ns: 0` because that measure does not apply. Measured duration includes the first frame and the terminal frame interval; it is not rounded down to the requested duration. Successful swap completion does not independently prove physical scanout or unique displayed images.
