# Release validation

## v1.0.1

The user confirmed that loading a save and choosing Exit returns to the PS5 home screen without an error. This fixes a shutdown use-after-free in emulated thread-local storage and uses the PS5 system exit request after normal engine cleanup. The 16-thread regression test passes under AddressSanitizer and UndefinedBehaviorSanitizer; original cleanup timing fails the same test.

Executable SHA-256: `0efcffddf80584063d764e8f22383de0b2895d447a0262d33ba3a267b9daabbf`.

Selection artwork replaces the template background. The same artwork is used for the launch background. Both pass the native-title 4K BC7 DDS validator and are byte-identical. Console installation was verified by raw readback.

## v1.0.0

Tested on PS5 firmware 9.00 with kstuff and ShadowMount, installed on M.2 as `PPSA99630`.

The user confirmed:

- Normal New Game opening and Sony native keyboard name entry.
- The keyboard stays open, accepts the name, and allows continuing character creation.
- Race, face, hair and other appearance controls work with the controller layout.
- Basic save/load and normal visuals after loading the save.
- Larger dialogs at 150% interface scale.
- Visible left-stick pointer in Options and selection of the Controller sub-tab.
- Normal visuals with the separately installed Morrowind Optimization Patch 1.18 core.

Earlier console tests confirmed movement, camera controls, world rendering, inventory, interaction and audio. A complete playthrough, all quest/combat combinations, and other firmware/loader combinations have not been tested.

The executable SHA-256 is `e9daec8edc9402bd72c1df73e64e9358130ecc121b2293f086ede7f3c2d748c2`, matching the console-tested build. The release uses the same GUI settings, with original game data and no enabled optional-mod path in the default configuration.

## Automated checks

Native packaging and SELF integrity checks passed. The IME regression test runs with AddressSanitizer and UndefinedBehaviorSanitizer and SDL's real text conversion. It covers initialization/open failures, duplicate requests, Unicode across event boundaries, cancel/result failures, temporary focus loss and shutdown. These tests supplement console testing.

## Rendering and performance

Original textures, 1080p, 4096-unit view distance, VSync and a 60 FPS engine cap are the defaults. The v1.0.0 release used the beta.1 graphics driver: SHA-256 `be0d0c3a033043453ad1429d0baee174ebcd275024b863ddbee5097091f17dbb`. This hash does not identify the current optimized PS5 driver.

The current rollback removes OpenMW core performance optimizations, including loading preparation and navigation preloading, lighting caches and single-buffer `StateSetUpdater` changes, background scheduling, and Lua Flex, text, and Settings UI optimizations. The PS5 graphics, native, build and packaging changes remain. The benchmark, control, and profiling tools also remain. Earlier optimization captures are historical; they do not describe the rollback build.

The earlier measurements were approximately 30 FPS in a stationary exterior scene. A previous indoor/outdoor transition ran at about 20 FPS after returning outside; lighter interior views reached about 60 FPS. These historical results do not establish a locked 60 FPS result or a performance improvement from the optional mod.

### Core-optimization rollback verification

`patches/openmw-ps5.patch` matches the pre-optimization HEAD version byte for byte. The 32 retained graphics, benchmark, tool, configuration, and test files match their pre-rollback checksums. A fresh upstream tree with the canonical patches and overlays matches the generated OpenMW source tree.

The rollback passed 97 host tests, six benchmark runtime tests, the bounded stack-walker fixture, and the descriptor-flush fixture. The native title compiled and passed SELF integrity and presentation-asset checks.

The rollback was installed at `/data/etaHEN/games/PPSA99630`. Raw FTP readback verified executable SHA-256 `92c720a0febc5508966a29ca2026d2185e33af43c02535401cb1aa22dde34764`. The restored Settings Lua asset has SHA-256 `a595584b578269b6812ccdf6f7ada5d316b223ec42c97064f82337ae161ee72d`.

Run `newgame-core-rollback-ps5-graphics-01` captured 123 successful presentations in 5.017592280 seconds: 24.514 FPS. First-presentation latency and the maximum gap were 813.365 ms. The p99 gap was 150.149 ms. Presentation errors were zero. CPU sampling was disabled. The unchanged 60 FPS acceptance gate failed; the capture completed and retained its artifacts.

Remote startup, New Game capture, screenshots, normal shutdown, and the restored Scripts settings page were exercised on the console. Screenshots showed the opening Name dialog and the populated Scripts page. An immediate launch after shutdown returned native error `0x80020010`; a later launch succeeded after capture inspection and a process-state check. This check does not establish immediate-restart reliability.

The artifacts are under `/root/ps5-build-inputs/fps-runs/newgame-core-rollback-ps5-graphics-01/`. Presentation timing measures successful EGL/native completion, not independent physical scanout.

## Scanout color-order correction

The native runtime now registers the RGBA scanout buffers with VideoOut format `0x8000000022000000`. The source evidence and its limits are in [SCANOUT-COLOR-ORDER.md](SCANOUT-COLOR-ORDER.md). This correction has not been tested on a PS5.

To rebuild the release, follow the full compile and package sequence in [BUILDING.md](BUILDING.md), including `python3 tools/build-draw-batching-driver.py`, `python3 tools/compile-openmw.py`, and `python3 tools/pack-openmw.py --out build/package`. Deploy the rebuilt title to the console and launch it.

Use the same game data and settings for the old and rebuilt titles. Prefer original textures without optional mods.

1. Test on firmware 13.60 if available. Record the firmware, loader, display mode, and title build.
2. Start a new game. Compare character skin and the fire and candles in the first building after leaving the boat.
3. Check the menus, an exterior scene, and a loaded save. Confirm that red and blue are not exchanged.
4. Check neutral white and gray areas. Confirm that lighting and transparency have no new artifacts.
5. Move the camera and change rooms. Check for alternating colors across buffer swaps.

For a separate graphics check, package the existing probe with `python3 tools/pack-openmw.py --probe --out build/color-probe` after rebuilding the driver. The probe replaces the game executable in that package. Its triangle has red at the lower left, green at the lower right, and blue at the top. Compare the display with `/download0/graphics-probe.log`. Readback alone cannot verify VideoOut colors.

Record the results before marking this correction as console-verified. Host checks do not verify the scanout format on PS5 hardware.

## Network benchmark build

The benchmark implementation includes the merged scanout color correction. Capture and network control remain disabled until a valid benchmark config enables them.

The native benchmark title compiles, links, and passes the packager's SELF integrity and presentation-asset checks. The host runtime passes socket scenarios for authentication, capture completion, buffer overflow, replay timing, input release, and normal quit. An AddressSanitizer and UndefinedBehaviorSanitizer smoke run completed both normal and overflow captures without sanitizer reports.

A separate host smoke run used a real FTP server, the compiled C++ runtime, and the production runner. It completed prepare, attach, save-load control, capture, checksum validation, collection, and analysis. It preserved the normal settings and left the manually started runtime running. Its game callbacks were host fixtures, not a PS5 engine execution.

Console lifecycle validation used the installed title and the standalone ELF helper. The production `console-game.py` commands bootstrapped the helper through TCP 9021, launched `PPSA99630` to the main menu, requested normal game quit, confirmed process absence, and launched it again. Authenticated game status confirmed the final main-menu state. No PS5Upload, pairing, forced kill, or ShellUI injection was used.

The helper's process query uses the title ID at app-info offset 16, verified by a read-only probe on this console. A live non-app process returned success with an empty title. A missing PID returned `0x80020003`. Other query failures remain errors rather than evidence that the game is stopped.

The original benchmark save check failed on this console because `canonical()` returned `EPERM` for the sandbox saves directory. Direct entry-status checks now reject symlinks without requiring canonicalization. The socket regression reproduces denied `realpath` and passes with the correction. Console save loading was deferred at the operator's request.

The corrected native title passed SELF integrity checks and full raw FTP readback. Its executable SHA-256 is `aea3d7b0a0bec8bf47ba34b34caa28cf32770bbed8123f0c3642af1abd63586a`. FTP SELF decoding must be disabled on the verification connection to compare stored executable bytes.

All 44 host tests and the C++ socket regression passed after the direct lifecycle migration.

Remaining PS5 validation:

1. Run one idle capture with a benchmark save. Check the frame CSV, manifest, hashes, and collected logs.
2. Run a movement scenario. Check the camera, actions, checkpoints, and input release after disconnect.
3. Run automatic benchmark repeats through the direct helper.
4. Disable the benchmark config and restart. Check that normal saves, settings, and controls remain unchanged.

Host results do not establish PS5 controller correctness, console lifecycle compatibility, GPU timing, or a performance improvement.

## Historical new-game FPS measurements from prior builds

The following captures and diagnostic-build results document prior builds, including builds with OpenMW core optimizations that have since been reverted. They are historical evidence, not results for the current rollback state. No post-rollback measurements are available here.

The configured PS5 completed these normal new-game captures without loading a save. All runs used five requested wall-clock seconds, zero warmup, the existing 1080p settings, and the release driver with detailed profiling disabled. The capture starts before the first ready world update and render. The normal Main Menu removal runs before `newGame(false)`; the snapshot reads the engine's pause state instead of forcing it false.

| Run | Measured seconds | Successful presentations | Presentations/second | First-present latency, ms |
| --- | ---: | ---: | ---: | ---: |
| `newgame-baseline-03` | 5.017784 | 15 | 2.989 | 1264.016 |
| `newgame-baseline-04` | 5.051265 | 15 | 2.970 | 1264.149 |
| `newgame-scanout-release-01` | 5.017956 | 120 | 23.914 | 847.111 |
| `newgame-loading-release-01` | 5.003952 | 132 | 26.379 | 249.215 |
| `newgame-mrt-release-01` | 5.003975 | 132 | 26.379 | 249.221 |
| `newgame-loading-prep-release-01` | 5.004017 | 145 | 28.977 | 32.363 |
| `newgame-light-state-reuse-release-01` | 5.003987 | 290 | 57.954 | 32.343 |
| `newgame-background-scheduling-release-01` | 5.004070 | 289 | 57.753 | 32.420 |
| `newgame-stable-light-parents-release-01` | 5.004107 | 293 | 58.552 | 32.464 |

The loading-preparation release capture used no CPU sampling and reported no presentation errors. It still fails the 60 FPS target. Initial frames and later stalls remain in the result.

The light-state-reuse release also used no CPU sampling and reported no presentation errors. Its p99 presentation gap was 33.382 ms; its maximum gap was 50.065 ms. It still fails the first-five-second target.

The background-scheduling release used no CPU sampling and reported no presentation errors. Its p99 gap was 33.374 ms; its maximum gap was 50.044 ms. It still fails the target.

The stable-light-parent release used no CPU sampling and reported no presentation errors. Its p99 gap was 33.380 ms; its maximum gap was 50.058 ms. It still fails the target.

The baseline does not meet the 60 FPS target. After the first frame, CPU update time is about 2–3 ms and rendering time is about 248–265 ms. Limiter time is negligible. The frame CSV, manifest, summary, and redacted diagnostics are retained in the operator's `fps-runs` evidence directory.

These counters record successful EGL/native completion, not independent physical display capture. Driver profiling builds are diagnostic tools, not release performance results.

The scanout candidate keeps the same resolution and settings. It enables the existing CPU-dirty cache-flush check for ordinary presentation, not only optional GPU-batched presentation. CPU writes still invalidate the clean state. A different display pool or insufficient registered capacity still requires a flush. The registered capacity can include the render arena, so a larger capacity is not a reason to flush again.

Detailed diagnostic builds identified and confirmed the repeated-flush cost:

| Diagnostic run | Scanout preparation flush time per frame, ms |
| --- | ---: |
| `newgame-profile-02`, steady interval ending at presentation 4920 | 229.903 |
| `newgame-scanout-02`, steady interval ending at presentation 7560 | 0.588 |

The profiling-free scanout candidate still does not meet the target. Its first frame takes about 847 ms, and later frames usually take about 33.37 ms. A further startup stall occurs in frame 6. These frames remain in the verdict; no warmup or initial-frame exclusion is used.

The loading candidate prepares the initial render resources behind an opaque cover before the new game becomes ready. It does not advance gameplay scripts, physics, or simulation time. Setup took 58.526 seconds, including the normal intro. The first playable frame fell to 249 ms, but the candidate still fails the target. The first update takes about 151 ms, and steady presentation remains near 30 FPS. A post-capture screenshot showed the boat interior, Jiub, and the name dialog at 1920 × 1080; it did not show a persistent loading cover.

The MRT candidate indexes register lookups within each native render-target update. It preserves the first-match behavior for duplicate registers and uses the original search above the indexed capacity. In the 1.0–4.5 second interval, median render time excluding swap fell from 26.224 ms to 25.318 ms. This measure includes GPU waits; it is not pure CPU time. The improvement did not change the presentation cadence or meet the target. A console screenshot showed the normal opening scene and name dialog.

The console also accepted a screenshot request and rejected the immediately following new-game request with `screenshot_active`. The completed run ID remained unchanged. This verifies that pending screenshot work cannot silently delay the next capture past its first playable frame.

The native coalescing and presentation-completion checks passed. The console captures provide the cache-flush performance evidence; the host checks do not measure console FPS or physical image correctness.

The host suite passed 97 tests. The C++ socket suite passed six tests, including normal new-game capture, initialization failure, successful/failed presentation accounting, swap-duration accumulation, pending-screenshot rejection, interrupted control-socket calls, and guarded UI commands. The bounded caller-walk fixture passed its boundary checks. Host checks also cover incomplete screenshot transfers, output cleanup, sampled-artifact validation, frame attribution, rejection of excessive or untrusted caller chains, module-range attribution, stale command acknowledgments, capture completion after another control command, and unverified artifact retention after connection loss.

The production restart command completed a running-title quit, process-absence check, relaunch, and authenticated main-menu check. One immediate relaunch was explicitly rejected by the native application manager; later launch and restart attempts succeeded. The host preserves the native numeric error code and does not blindly retry launch.


## CPU sampling capability

A standalone ELF payload tested the actual sampler module on the configured PS5. Two consecutive start/stop cycles each recorded 250 valid instruction pointers over a 250 ms workload. Neither cycle dropped samples or reported an invalid context. The running game remained present after the probe.

The exact probe ELF resolved 219 of the first cycle's 250 samples to its CPU workload. The other 31 samples were outside that ELF; the report did not assign them to a nearby symbol.

The first in-game sampling run exposed an interrupted control-socket wait. The game remained running and finalized an incomplete capture with `control_disconnected`. The corrected runtime retries `EINTR` without extending its read deadline and bounds interrupted writes. The next in-game run completed five seconds and retained 4,744 valid samples, with no dropped samples or invalid contexts. The exact title ELF classified 2,203 samples; 2,503 were outside that image and 38 lacked a bounded symbol match. These unresolved samples remain explicit. The sampled FPS result is diagnostic-only, not a target pass.

The module-attribution run, `newgame-cpu-modules-02`, retained 4,648 valid samples. It reported no dropped samples, invalid contexts, module-query errors, or query-limit exhaustion. The exact title ELF classified 2,061 samples. Another 36 lacked a bounded symbol match. All 2,551 samples outside the title image matched reported executable module segments:

| Module | Samples |
| --- | ---: |
| `libkernel.sprx` | 1,508 |
| `libSceLibcInternal.sprx` | 987 |
| `libSceAgc.sprx` | 51 |
| `libSceAgcDriver.sprx` | 4 |
| `libSceVideoOut.sprx` | 1 |

The module query runs after capture. Its structure follows [AnyPS5's module types](https://github.com/boykopovar/AnyPS5/blob/main/core/libs/SceTypes.hpp) and [module-query implementation](https://github.com/boykopovar/AnyPS5/blob/main/core/libs/prx/libkernel/Module/src/ModuleInfo.cpp). A separate ELF-loader probe verified the structure size, guard bytes, and executable-range result on this console before title integration.

Local analysis used module files read from the same console. Export addresses and sizes placed 441 samples inside `memcpy` and 196 inside `memset`. Disassembly placed 680 samples at the return from syscall 202 (`__sysctl`) and 507 at the return from syscall 454 (`_umtx_op`). The SDK syscall header supplies these names. These counts do not measure elapsed CPU time or establish the callers. Process-wide profiling signals can interrupt waiting threads.

An ordinary pthread probe verified `pthread_attr_init`, `pthread_attr_get_np`, `pthread_attr_getstack`, and `pthread_attr_destroy`. All returned zero. The reported 2 MiB stack contained a local variable. This verifies the stack-bound API, not a signal-handler stack walk.

The bounded-caller run, `newgame-cpu-callers-01`, retained 4,696 samples with no drops or invalid contexts. Stack bounds were available, and 3,924 samples matched the sampling thread's stack. Candidate return addresses linked 654 matching-thread samples at the `__sysctl` return to the per-draw `sceAgcGetRegisterDefaults` call. The exact linked title ELF supplied the call-site addresses.

The native title now retains the successful AGC defaults pointer for the process lifetime. It still rebuilds target registers for each draw and reads current default values. Non-title builds do not retain the pointer across module unloads. The sampled comparison below includes driver waits; render time minus swap time is not pure CPU time.

| Diagnostic capture | Median render minus swap, 1–4.5 s (ms) | Samples at the `__sysctl` return on the sampling thread |
| --- | ---: | ---: |
| `newgame-cpu-callers-01` | 25.289 | 654 |
| `newgame-default-cache-sampled-01` | 19.574 | 0 |

The cache run completed with no presentation errors and retained 3,855 samples without drops or invalid contexts. A real 1920×1080 screenshot showed the ship interior, Jiub, and the name-entry dialog. This is diagnostic evidence, not a clean 60 FPS result.

The loading-preparation capture includes stationary cell preloading and required navigation work before game readiness. Its existing loading traversal compiles queued render resources. The Lua flex layout avoids a duplicate child traversal when its own coordinates do not change. Eligible native draws retain only live inline-uniform copies in their private descriptor storage. These changes do not advance gameplay scripts, physics, or simulation time during loading.

| Diagnostic capture | First Lua update, ms | First world update, ms | Median render minus swap, 1–4.5 s (ms) |
| --- | ---: | ---: | ---: |
| `newgame-text-descriptors-sampled-01` | 34.160 | 60.935 | 18.030 |
| `newgame-loading-prep-sampled-01` | 6.808 | 0.052 | 15.912 |

The loading-preparation diagnostic capture retained 2,913 samples without drops or invalid contexts. Its console screenshots showed the ship interior, Jiub, the name-entry dialog, and the native Options Menu. These screenshots do not establish that every Lua settings layout is correct.

The private-descriptor diagnostic capture retained 2,899 samples across 144 recorded frames. No sample lacked a frame ID. Filtering the exact build's symbols selected 45 samples for frame 1 and 187 for frame 3. The third frame took 150.154 ms; its main-thread samples include allocation-related kernel synchronization and scene-state maintenance. This evidence identifies the next investigation, not a completed performance fix.

The same candidate displayed the ship interior, Jiub, and the name-entry dialog without visible descriptor corruption. Both menu and script-settings commands returned `ui_action_failed` while the dialog blocked them. The host did not accept an older successful acknowledgment as the result of either command.

The light-state-reuse candidate combines a bounded PS5 lighting-state cache, non-temporal clearing of the full native draw-state block, and caption-last Lua text layout. Its executable SHA-256 is `6da41e0d0735cfb48a2bc8149ad7a34fd83ed4a25865dda0fa66393fd06ba185`. The cache preserves current- and previous-frame uniforms across cameras. It updates older entries in place instead of rebuilding their StateSets. It allocates a separate state if all 64 slots remain in use.

The sampled capture recorded 287 presentations and 4,516 samples without drops or invalid contexts. Median update time was 1.866 ms; median render-minus-swap time was 13.278 ms between simulation seconds 1 and 4.5. Its live Scripts tab displayed the OpenMW Camera page, wrapped descriptions, and editable values. This screenshot verifies the layout, not the remote command's menu/pause semantics.

A separate scheduling probe reported the FIFO and RR priority range as 256 through 767. A new worker changed from FIFO 700 to FIFO 767 and restored 700 successfully. In a same-CPU trial, a worker at 700 preempted a worker at 767 after 5.129 ms. The lower-priority worker resumed after the higher-priority worker finished its work window. All worker priorities and affinity masks were restored. The native idle scheduling class was rejected with `EINVAL`; it is not a valid substitute on this console.

The background-scheduling candidate has executable SHA-256 `3e74c9449f3cf8ee4452e6c043bcf82feae3cf5199b35936f1d0e27235878190`. Its startup log confirms successful lowest-priority setup for three background threads. Its Lua settings resource was installed separately and verified by readback.

The sampled capture retained 4,405 samples across 281 frames, with no drops or invalid contexts. The first Lua synchronization took 6.800 ms. Delayed actions accounted for 6.586 ms; the new-game callback took 0.001 ms. First-frame rendering minus swap took 19.678 ms. From frame 20 onward, mean update time was 1.902 ms and mean rendering minus swap was 13.563 ms.

Frame 7 took 50.048 ms. Its main-thread samples include allocation-related kernel waits in `StateGraph::find_or_insert`, `StateGraph::prune`, and intersection traversal. The same frame includes background NIF destruction. These samples identify allocation and state-tree work; they do not measure each function's elapsed time.

Remote `settings_scripts` entered the paused state and displayed the OpenMW Camera page correctly. After a ten-second hold, `close_settings` returned to the paused main menu. The next `menu` command resumed the game. The normal Name dialog then appeared, and another `menu` command was correctly rejected. Screenshots verified the Scripts page, main menu, and Name dialog.

The stable-light-parent candidate has executable SHA-256 `4b62b2c79e47ee75823e528e9eb335af9873dc04fc11d5dcb81da29ce9fff89a`. It retains enclosing lighting StateSets per camera and reuses completed-frame per-object states. Current-frame requests remain protected. The PS5 viewer completes CPU draw traversal before the next frame; native draws retain copied uniform data.

Built-in Lua settings groups and pages now opt into native widget creation on attachment. Lua layout construction and custom renderer calls keep their existing order. The ordinary `ui.create` default is unchanged. The diagnostic capture measured 0.040 ms in first-frame Lua delayed actions. First-open and reopen screenshots both showed the complete OpenMW Camera page. Closing the page returned to the paused main menu, and normal shutdown completed.

## Known limits

- HD texture replacements produced flickering and remain disabled by default.
- Native block-compressed texture sampling remains unresolved; expanded texture data increases memory use.
- The known pre-context `glGetString` warning remains.
- Game data and optional mods must be supplied separately.
