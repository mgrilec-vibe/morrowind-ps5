# Host benchmark guide

The benchmark tools measure OpenMW outer-loop frame intervals. They do not measure GPU execution or display scanout. The runtime is opt-in and must be built with the benchmark patch. See [the runtime protocol](BENCHMARK-PROTOCOL.md) for the JSON and CSV schemas.

The OpenMW core performance optimizations described in historical reports have been reverted. This guide covers retained graphics, native, build, benchmark, and control work; it does not claim current performance results. See [validation](VALIDATION.md#rendering-and-performance) for the rollback scope.

## Requirements

- Use your own registered OpenMW title and Morrowind game data. The project does not package game data or saves.
- Keep a local copy of the save that you want to use for the test. The host uploads a unique benchmark copy and does not overwrite the original save.
- Install the packaged title with its benchmark runtime. The disabled example is `assets/benchmark/examples/benchmark-disabled.json`; it does not enable the runtime.
- For automatic start and stop, use a trusted LAN and a working elfldr-compatible listener on TCP 9021. Build the lifecycle ELF with `python3 tools/build-benchmark-launcher.py`. The host streams `build/benchmark-launcher.elf` to the loader only when the lifecycle helper is not reachable. The raw ELF-loader port has no authentication; restrict it to a trusted network.
- The helper exposes the fixed-title lifecycle service on TCP 9138. The game runtime uses its separate authenticated control service, normally TCP 9137. Keep both ports on a trusted LAN. Do not expose them to an untrusted network.
- FTP access must show the active title's writable mount. The runner uses FTP `NLST`; if the server returns `502`, it falls back to `LIST`.

Automatic benchmark runs discover the unique active `PPSA99630_###/download0` root under `/mnt/sandbox` after the title is ready. Benchmark runs require its existing `config` and `benchmark` sentinels; `--prepare` needs only `config` and creates the benchmark workspace below that root. The runner fails if the FTP-visible mount is missing or ambiguous. Use `--remote-root` to override discovery and `--remote-config` to override the config path. It never creates a missing mount root.

## One-time prepare and restart

The runtime reads its config and isolated settings at startup. The first setup cannot enable itself while the feature is disabled, and changing files after startup does not change the running engine. To opt in:

1. Start the installed title normally so its actual writable FTP mount is visible. Do not create a fake sandbox tree while the title is stopped.
2. Run `--prepare` while that mount is visible. This writes only the benchmark config, benchmark-specific settings, scenario, and a unique test-save copy. It copies the settings snapshot before the next startup. It does not change normal game config, saves, caches, or the running title.
3. Normal-exit the title. Use the automatic runner below to start a new process, or start it manually and use `--attach`. The new process reads the enabled config and isolated settings.

Example:

```sh
python3 tools/run-benchmark.py --prepare \
  --host 192.0.2.20 \
  --scenario config/benchmark-example-idle.json \
  --save /path/to/local-test-copy.omwsave \
  --settings config/settings.cfg \
  --output build/benchmark-prepare \
  --remote-root /download0 \
  --remote-config /download0/config/benchmark.json
```

Replace the example host and local save path with your values. If the active FTP view uses another root, set both `--remote-root` and `--remote-config` to the observed paths. The benchmark workspace must match the runtime's `/download0/benchmark` workspace as seen through that FTP view.

Prepare stores a generated hexadecimal token in a private local file (default `~/.config/openmw-ps5-benchmark/token`, mode `0600`). The token is not passed on the command line or printed. Keep it private. The prepare output includes `prepare_summary.json`. If an earlier benchmark config or isolated settings file exists, the runner saves local backups and refuses to overwrite an existing backup. Use a new `--output` directory for a later prepare when the prior backup files already exist. A failed config/settings write restores the previous values where possible; review the error if rollback itself fails.

## Direct game lifecycle

`tools/console-game.py` provides direct `start`, `stop`, `restart`, and `status` commands for PPSA99630:

```sh
python3 tools/console-game.py start --host 192.0.2.20 --token-file ~/.config/openmw-ps5-benchmark/token
python3 tools/console-game.py status --host 192.0.2.20 --token-file ~/.config/openmw-ps5-benchmark/token
python3 tools/console-game.py stop --host 192.0.2.20 --token-file ~/.config/openmw-ps5-benchmark/token
python3 tools/console-game.py restart --host 192.0.2.20 --token-file ~/.config/openmw-ps5-benchmark/token
```

`start` launches through the helper and keeps its first authenticated game-control connection open while it waits for status `menu`, `ready`, or `paused`. `stop` requests normal game quit through the token-authenticated runtime and waits for helper-confirmed process absence. `restart` uses the same normal quit and process-absence checks when the title is running, then launches and waits for menu readiness; it also launches when the title is already stopped. Any uncertain stop result prevents launch. `status` reports helper process state and game status when the authenticated runtime is available. The token file is read locally and is never printed. These commands use `--loader-port`, `--lifecycle-port`, `--launcher-payload`, `--control-port`, `--timeout`, and `--token-file`; defaults match the benchmark runner.

Save progress before using `stop`; the command does not request a save. After a console reboot, the ELF loader must be available again. The next `start` or `restart` command reloads the helper if its listener is absent.

Use native UI actions to open the game menu or inspect settings without a controller:

```sh
python3 tools/console-game.py ui --action menu --host 192.0.2.20
python3 tools/console-game.py ui --action settings --host 192.0.2.20
python3 tools/console-game.py ui --action settings_scripts --host 192.0.2.20
python3 tools/console-game.py ui --action close_settings --host 192.0.2.20
```

`menu` uses OpenMW's normal game-menu action. `settings` opens the settings window; `settings_scripts` opens it if needed and selects its Scripts tab. `close_settings` closes the existing settings window. These actions use normal game-menu and settings behavior, not visibility-only manipulation. The settings actions reject incompatible GUI or modal states and leave the UI unchanged. In particular, a menu action during chargen can be rejected with `ui_action_failed` when the Name modal is open; do not assume every menu toggle succeeds during chargen.

On the configured PS5, opening `settings_scripts` through the normal game-menu flow entered `game_state=paused`. The Scripts tab auto-selected OpenMW Camera and showed the wrapped descriptions and editable values. After the settings window remained open for ten seconds, `close_settings` returned to the paused main menu (verified by screenshot). `menu` then resumed normally. Starting chargen displayed the Name modal, and a subsequent `menu` was correctly rejected with `ui_action_failed` rather than bypassing the modal.

These commands do not save game progress, stop, or restart the title. They require the private token and reject active captures or pending screenshots. The host sends each action once and waits for its command acknowledgment.

The production commands completed a loader bootstrap, launch to the main menu, normal shutdown with confirmed process absence, and relaunch on the configured PS5. See [validation](VALIDATION.md#network-benchmark-build). This does not establish compatibility with other consoles or firmware.

## First five seconds of a new game

Use an enabled benchmark build and its private token. See [runtime configuration](BENCHMARK-PROTOCOL.md#configuration). This capture does not upload or load a save.

```sh
python3 tools/console-game.py restart --host 192.0.2.20
python3 tools/capture-new-game.py --host 192.0.2.20 \
  --run-id opening-001 --duration-seconds 5 \
  --output build/new-game-captures
```

The capture command requires the main menu. It performs the normal New Game action, including menu removal and the non-bypass game-start path. Capture starts before the first ready, unpaused world update and render. Loading and the opening movie precede the capture. There is no warmup. Do not use the controller during capture.

The command discovers the active numbered title mount. It saves the runtime manifest, checksum-verified frame CSV, summary, and available stdout/stderr logs. It preserves incomplete-run artifacts and the original failure reason. Incomplete runs cannot pass the FPS check. Use a new run ID for each attempt.

If the control connection fails before terminal status, the tool best-effort retains bounded logs and available files from the exact run-ID path. The partial-collection inventory marks these bytes unverified; they are not used for an FPS verdict.

The 60 FPS check requires at least 59.8 successful presentations per second, a p99 gap no greater than 17 ms, a maximum gap no greater than 20 ms, and no failed swaps. The first-present latency and final interval remain in the measurement. The measured window must cover the requested duration; a final frame can extend it. The summary reports both durations and the mean of the slowest one percent of gaps as the 1% low.

Presentation evidence is a successful EGL swap and native completion path, not independent physical display capture. Percentiles require at most one successful presentation per CSV row; the tool rejects unsupported multi-presentation rows rather than inventing a gap distribution. A failed target check returns a nonzero exit status and retains the summary.

## Optional CPU sampling

CPU sampling is off by default. To enable it, set `"cpu_sampling": true` inside the `capture` object in the runtime config (`/download0/config/benchmark.json`) and restart the title. Keep it off for normal FPS measurements. Sampling starts only when capture starts after new-game preparation; it stops before artifact finalization. A successful run includes `cpu-samples.json` and manifest hashes. Start, stop, or output errors mark the run incomplete and preserve available artifacts.
The legacy scenario runner (`tools/run-benchmark.py`) does not collect CPU samples. It rejects configs with `capture.cpu_sampling: true`; use `capture-new-game.py` for sampled diagnostics, or set the flag to `false` for scenario runs.

The sampler uses a 1 ms `SIGPROF`/`ITIMER_PROF` timer. Signal delivery adds CPU work and can perturb frame timing. Samples are periodic process-CPU-time observations, not exact instruction counts or GPU measurements. A 16,384-record cap, dropped samples, invalid signal contexts, and sampling bias affect counts. Optional `caller_records` list up to eight candidate PCs for each sample, with parallel `sampling_stack_matches` flags and stack-bound status. These are candidate addresses, not a guaranteed call stack or stack unwind. `stack_bounds_available` reports whether bounds were available; `stack_bounds_error` is optional. Sampled runs report FPS as diagnostic only and cannot pass the 60 FPS target verdict.

The capture and symbolization summaries report counts of samples with caller candidates and matching thread stacks. Full caller records remain in the checksum-verified `cpu-samples.json` artifact; neither command prints those arrays.

To symbolize samples, use the exact `llvm-pie.elf` that was linked into the title used for that capture. Do not use an ELF from a later rebuild. With the build recipe's `--out build/package`, the required file is `build/package/build/llvm-pie.elf`:

```sh
python3 tools/summarize-cpu-samples.py \
  --samples build/new-game-captures/opening-001/cpu-samples.json \
  --elf build/package/build/llvm-pie.elf
```

To inspect one frame, add `--frame-id 3`. Frame IDs are one-based row numbers in `frames.csv`. New sample artifacts include a parallel `frame_ids` array; zero means that no frame was assigned. A filtered summary reports the selected sample count and calculates symbol percentages from that subset. Older artifacts remain readable without `--frame-id`, but cannot be filtered if they lack frame IDs.

The sampler's signal-context prefix and RIP offset are documented in `source-overlays/openmw/apps/openmw/ps5cpusampler.cpp`, with the PS5 payload SDK context header as the primary layout reference and the measured console probe as validation. The summary keeps exact ELF function matches separate from external runtime module locations. It reports matching executable segments and up to 32 of the most frequent recorded offsets from each segment start. Module records describe runtime mappings. They are not exact DSO debug symbols. The summary leaves PCs unmapped when no reported executable segment matches or when overlapping segments make the match ambiguous. It preserves known import names and addresses as metadata only. It does not infer a function from an address near an import. Module-query errors and the query-limit status appear in the summary. Samples without module metadata remain supported. These fields report sample counts, not CPU time or FPS.

After the five-second capture completes, retrieve a real in-game PNG with:

```sh
python3 tools/console-game.py screenshot --host 192.0.2.20 \
  --output build/new-game-captures/opening.png
```

The screenshot command does not start or stop the title. It uses the private benchmark token and FTP access to find the active title mount, then saves exactly one new complete PNG from `/download0/benchmark/user/screenshots/`. The destination must not already exist. Set the effective screenshot format to `png`. The command rejects active loading, waiting, warmup, capture, and prior screenshot readback/encoding states; run it after the capture command returns. New capture commands are also rejected until screenshot encoding finishes. Screenshot readback is not part of the FPS measurement. Do not use it during any measured capture.

An explicit native launch rejection is reported with its numeric code. Process absence does not prove that the console's application manager has finished teardown. The tools do not hide rejection with an arbitrary sleep or retry an ambiguous launch.


## Automatic launch and repeats

After preparation, leave the title stopped, then run:

```sh
python3 tools/run-benchmark.py \
  --host 192.0.2.20 \
  --scenario config/benchmark-example-idle.json \
  --save /path/to/local-test-copy.omwsave \
  --settings config/settings.cfg \
  --output build/benchmark-runs \
  --repeat 5 \
  --build-meta /path/to/PPSA99630/assets/benchmark/buildmeta.json \
  --remote-root /download0 \
  --remote-config /download0/config/benchmark.json
```

The runner starts the fixed title through the resident lifecycle helper, waits for helper-confirmed process presence, then waits for the game's authenticated control service before connecting to FTP. Process presence is not proof that the game is ready. If the helper is absent, the runner verifies the ELF magic and uploads the configured launcher payload through the raw ELF loader once, then waits for the helper. It does not upload PS5Upload or use its HTTP API. The runner checks the active config and settings hashes without rewriting either file. If they do not match the prepared profile, the run fails and asks for another prepare/restart; it does not pretend new settings are effective.

For each repeat, the runner uploads a unique test-save copy and scenario, waits for the requested save to be loaded, then runs the scenario. It matches the asynchronous command ID and exact new `run_id` before accepting completion. It collects the CSV and manifest before requesting normal quit through the authenticated game service, then waits for the lifecycle helper to confirm process absence before starting the next repeat. A failure stops the repeat sequence. Timeouts are bounded by `--operation-timeout`, `--request-timeout`, `--ftp-timeout`, and `--poll-interval`.

Use `--loader-port`, `--lifecycle-port`, and `--launcher-payload` to override the defaults (9021, 9138, and `build/benchmark-launcher.elf`). Other useful options are `--control-port`, `--ftp-port`, `--ftp-user`, `--ftp-password`, and `--max-frames`. Do not place secrets directly in shell history. The FTP password is independent of the runtime token.

## Manual attach

Use `--attach` to run against an already launched title with the configured runtime control service. This mode does not invoke the helper or loader and does not need a launcher ELF. The runner loads the selected benchmark save and scenario, collects the result, then disconnects without quitting the manually started title. It is limited to one run per invocation; `--attach --repeat` greater than one is rejected. If a capture fails, the runner attempts to stop that capture and collect diagnostics, but it still leaves the title running.

## Results and analysis

Each run has a `run-*/` directory with the raw `frames.csv`, runtime `manifest.json`, `source_scenario.json`, uploaded `scenario.json`, `test_save.sha256`, `effective_settings.cfg`, `run_metadata.json`, and `summary.json`. The runner archives save bytes by hash only; it does not copy the local save into the result directory. The `diagnostics/` directory contains available `stderr.log`, `stdout.log`, `config/openmw.log`, `benchmark/config/openmw.log`, and `ps5-opengl.log` files. Its `collection.json` records downloaded log hashes, optional missing files, and retrieval errors. Metadata records hashes of the source and uploaded scenario, test-save bytes, effective settings, and optional packaged build metadata supplied with `--build-meta`. The top-level `repeat_summary.json` reports completed repeats, failures, and across-run summary metrics. Incomplete runs retain diagnostic artifacts when the runtime made them available and are never reported as successful measurements.

Analyze a full capture with:

```sh
python3 tools/analyze-frame-pacing.py build/benchmark-runs/run-*/frames.csv
```

The analyzer validates the manifest checksum and row count when called on a `frames.csv` file. It reports measured outer intervals, interpolated percentiles, and strict `>16.67`, `>33.33`, and `>50 ms` stall counts. Legacy engine-log samples are labeled separately and are not full-frame timing data. Update/render/Lua/limiter durations are CPU-side engine measurements; none is GPU time or physical display timing.

The analyzer accepts CSVs whose header begins with the original frame-header fields, so it can read older CSVs with that header prefix. This does not bypass the requirement to validate a `frames.csv` manifest checksum and complete row count, or the analyzer's full-frame checks. Appended diagnostic columns are not a substitute for valid manifest or complete frame data.

The `stage_*_ns` columns report existing OpenMW stage-profile durations as integer nanoseconds in CPU-sampling diagnostic captures. A value of `-1` means that the stage profile was unavailable; clean FPS captures leave these columns at `-1` and do not enable extra engine-stat collection. These scopes can include nested engine work; do not sum their durations as independent frame components. Diagnostic captures enable engine-stat collection only if it was previously off and restore the prior state after capture.

The appended `stage_focus_ns` column reports the existing Focus `ScopedProfile` duration in integer nanoseconds. It uses the existing profile value and adds no clock read. A value of `-1` means the profile was unavailable. Only CPU-sampling diagnostic captures report this profile value; sampled FPS is diagnostic-only, not clean performance evidence.

The appended `lua_new_game_ns`, `lua_input_events_ns`, `lua_menu_events_ns`, `lua_input_actions_ns`, `lua_menu_frame_ns`, `lua_player_frame_ns`, `lua_delayed_actions_ns`, and `lua_ui_mode_changed_ns` columns are CPU-sampling diagnostic timings, not clean performance evidence. Disabled or unmeasured phases use the source sentinel `-1`. These values include diagnostic overhead and are not GPU timings.

The package created by `tools/pack-openmw.py` includes `assets/benchmark/buildmeta.json` and example configuration/scenario files. Build metadata identifies available source revisions, worktree state, the dependency-lock hash, settings hashes, package options, packaging environment overrides, the driver receipt, the final executable hash, and a build ID. An extracted engine tree without its own Git metadata reports its revision as unknown; it does not inherit the port's revision. Packaging environment overrides are not a substitute for the driver's recorded build flags. Metadata contains no game data or save data.
