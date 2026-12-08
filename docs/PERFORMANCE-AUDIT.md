# GPS performance audit

**Date:** 2026-11-10  
**Scope:** QuickShell/QML source, `shell.qml` and `island/IslandProduction.qml` instance topology, GPU evidence visible from this session.  
**Mode:** Read-only audit. No app, file, or desktop state was changed; no process was restarted.  
**Source revision:** `209b020` (`feature/toolbox-integration`). Worktree was clean before this document was added.

## Executive summary

The two reported QuickShell PIDs are expected to be two separate top-level instances, not a parent and child pair: `shell.qml` is the GPS master shell and `island/IslandProduction.qml` is GPS Island. `scripts/run-gps.fish` launches them separately; the Island is started with `--no-duplicate -d -p`, and the shell with `--no-duplicate --daemonize --path`. Hyprland starts the script on `hyprland.start` (`dots/hypr/hyprland.lua:484-486`). The source explicitly warns not to kill all QuickShell PIDs because Island is a distinct instance (`scripts/run-gps.fish:200-202`). **The actual PPIDs, command lines, and mapping of PIDs 3653/3659 to these paths could not be observed in this audit environment**: `/proc/3653` and `/proc/3659` were absent, as were QuickShell processes in the visible `ps` namespace. The parent/child relationship therefore remains unverified, though source architecture strongly indicates two independent instances.

The reported 24% is a long-term `ps` average, not a controlled idle sample. The requested 30-second measurements (all closed, Toolbox, Media Hub, Island expanded) could not be collected: this session cannot see the desktop processes or windows, and opening/closing UI would alter the live desktop. `pidstat` and `perf` were unavailable; `top` exists but sees only this session's process namespace. No CPU percentages or per-state comparisons are fabricated below.

Source review did not identify an unconditional one-second loop that repeatedly spawns `python`, `nmcli`, or `playerctl` in the normal closed state. The strongest recurring subprocess candidate is Toolbox's 10-second device poll after Toolbox has been loaded once: the window content remains alive after close, and its backend timer stays `running: true`. Persistent Island services (privacy detector, clipboard watchers, alert tail) are resident subprocesses, but source does not show them being respawned on a polling tick. Busy media visualizers and 250 ms media position timers are gated on playback/visibility/expanded state.

## Live measurement results

| Requested state | 30 s CPU/RSS result | Status |
| --- | --- | --- |
| Everything closed | Not measurable here | QuickShell PIDs and `/proc` unavailable in this tool's PID namespace |
| Toolbox open | Not measured | Would require changing the user's visible UI state; no accessible window control in this environment |
| Media Hub open | Not measured | Same limitation |
| Island expanded | Not measured | Same limitation |

`pidstat` and `perf` were not installed. `top` was installed, but it did not expose either reported PID. To obtain comparable data, sample the same two PIDs for 30 seconds in the actual session, in each state, without restarting QuickShell. Record per-process CPU (and summed CPU) plus RSS; keep playback and other system activity consistent. `ps %CPU` over 1.5 hours cannot isolate idle behavior.

## Process topology and launch path

1. Hyprland's `hyprland.start` hook invokes `scripts/run-gps.fish` (`dots/hypr/hyprland.lua:484-486`).
2. The script checks for `quickshell.*IslandProduction.qml`, then launches `/usr/bin/quickshell --no-duplicate -d -p <repo>/island/IslandProduction.qml` if absent (`scripts/run-gps.fish:316-330`).
3. It separately checks for `quickshell.*shell.qml`, then launches `/usr/bin/quickshell --no-duplicate --daemonize --path <repo>/shell.qml` if absent (`scripts/run-gps.fish:344-349`).
4. Thus two QuickShell instances and their separate QML engines are intentional. Source alone cannot prove that PIDs 3653 and 3659 are the current pair, or whether a wrapper process is their parent. **Unverified live:** `ps -o pid,ppid,args -p 3653,3659`, `/proc/<pid>/cmdline`, and process start times.

## Static audit

### Timers and polling

Inventory below covers production QML used by the shell/Island, plus `settings.qml` and shared config QML. `repeat` is marked only where set; QML's default is one-shot. A timer without an explicit `running` is not automatically assumed to be continuously active: it may be started in code. Line numbers point to the Timer declaration.

| File:line | Interval | Repeat | Running / activation condition |
| --- | --- | --- | --- |
| `shell.qml:297` | 1000 ms | yes | `root.pomoRunning` |
| `shell.qml:460` | 4000 ms | yes | `root.dashboardOpen` |
| `shell.qml:475` | 7500/36000 ms | no | default; Wi-Fi pending timeout |
| `shell.qml:488` | 7500/20000 ms | no | default; Bluetooth pending timeout |
| `shell.qml:501,508,515` | 1500, 4500, 180 ms | no | one-shot operation/retry timers |
| `components/AIChat.qml:451,456,1428` | 3200, 5000, 1400 ms | 5000 ms repeats | 5000 ms timer explicitly stopped until needed; others one-shot |
| `components/ClipboardPicker.qml:167` | 3500 ms | no | one-shot |
| `components/MediaHub.qml:115,122,163,218,1890,1934,1941` | 450, 500, 3600, 500, 250, 450, 500 ms | repeats at 122 and 1890 | 500 ms local player poll only for `local:` player; 250 ms timer only Music page + active playing MPRIS; remaining one-shots |
| `components/MediaHubCatalogue.qml:197` | 500 ms | no | one-shot |
| `components/MediaHubDownloads.qml:114,125` | 900, 160 ms | no | one-shot debounce/feedback |
| `components/NotifToast.qml:21` | 8000 ms | no | `root.toastOpen` |
| `components/Toolbox.qml:1367` | 3400/5600 ms | no | running toast expiry timer per toast |
| `components/BatteryPopup.qml:210,218` | 350 ms | repeat at 218 | startup one-shot and popup refresh (see runtime activation in code) |
| `components/BluetoothPopup.qml:53`, `WifiPopup.qml:53`, `TrayPopup.qml:91` | 350 ms each | no | one-shot delayed refresh |
| `components/NotifCenter.qml:110,415,428` | 15000, 1000, 1200 ms | repeat at 110 and 415 | 15 s timer explicitly `running: true`; 1 s timer activation is set by notification-center logic; 1200 ms one-shot |
| `components/DashboardHost.qml:157,187` | `autoHideDelay`, `closeDuration + 60` | no | one-shot hide/close timers |
| `components/LeftRail.qml:247,1019,1302` | 140, 420, 450 ms | no | one-shot; `:260` is 1000 ms, repeating, always running |
| `components/EventsService.qml:29,44` | configured restart delay, 60000 ms | no | recovery/stability one-shots |
| `components/ToolboxBackend.qml:392` | 10000 ms | yes | always running once backend instantiated; calls `reloadDevices()` |
| `config/Brightness.qml:195,204` | 2500, 100 ms | 2500 ms repeats | 2500 ms timer always running; 100 ms one-shot |
| `config/MediaNowPlaying.qml:97` | 1000 ms | yes | `root.sharedLocalState !== null` |
| `island/Island.qml:334,672,903,928,1109,1710,1803,1806,1826` | 125, 250, 10000, 5000, 1000, 1000, 5000, 1000, 110 ms | all repeat | Conditions: pet animation; focus active/unpaused; always running; active reminders; queued notifications; alerts present; temperature shown in idle; playing+hovered music; playing fallback visualizer |
| `island/Island.qml:651,661,667,1558,1709,1754,1790` | 3000, 100, 40, 3000, 2000, 5000, 5000 ms | no | startup/visibility/retry one-shots; restart timers run after feed exit |
| `island/states/Charge.qml:84`, `Osd.qml:77` | 2000, 800 ms | yes | declared `running: false`; started by state logic |
| `island/states/FaceLock.qml:184`, `Launcher.qml:52` | 3500, 90 ms | no | one-shot |
| `island/states/Music.qml:83` | 250 ms | yes | wants synced track + playing + player present |
| `island/states/Control.qml:416,472,483,492,500` | 250, 1500, 2500, 350, 3000 ms | repeat at 416/472/483 | media active+expanded; telemetry active+expanded; telemetry active; remaining explicitly stopped one-shots |
| `components/dashboard/AudioSpectrum.qml:58` | 1000 ms | yes | `root.active` |
| `components/dashboard/SysProbe.qml:207,270,297` | configured `tickMs`, 30000, max(3000, tickMs) | yes | `root.active`; storage `root.active`; GPU `root.active && root.gpuAvailable` |
| `components/dashboard/FocusCard.qml:151,159` | 1000, 200 ms | repeat at 151 | `root.isOpen`; one-shot at 159 |
| `components/dashboard/HomeTab.qml:107,195` | 450, 160 ms | no | one-shots |
| `components/dashboard/MediaTab.qml:90,130,184,191,198,282,291,304` | 250, 700, 160, 320, 2000, 5000, 900, 700 ms | repeat at 90/198/282 | 250 ms playing+open; 2 s and 5 s polls while open; remaining one-shots |
| `components/dashboard/NowPlayingCard.qml:61` | 250 ms | yes | open + player + playing |
| `components/dashboard/ScreenTimeCard.qml:94` | 60000 ms | yes | `root.isOpen` |
| `components/dashboard/SystemTab.qml:133,164,185,306,328` | 5000, 160, 80, 900, 8000 ms | repeat at 133/306/328 | 5 s and 8 s gated by open; 900 ms timer has no explicit `running` (inspect its start/stop calls); rest one-shots |
| `components/dashboard/ToolsTab.qml:98,181,272` | configured confirm delay, 8000, 450 ms | repeat at 181 | 8 s gated by open; other timers one-shots |
| `settings.qml:191,252,343,359,435,496` | default, 600, 3000, 350, 8000, 5000 ms | repeats at 343/435/496 | 3 s while window visible; 8 s Wi-Fi page; 5 s AI page; others one-shot or activation set in code |

Additional one-second refresh: `components/LeftRail.qml:260-263` is an always-running clock timer. Shared `config/Brightness.qml:195` runs a 2.5 s refresh; `MediaNowPlaying.qml:97` polls local player state once per second when local shared state exists.

### Processes, sockets, and subprocesses

- No `SocketServer` declaration was found in the production QML scan. Inter-process communication is primarily QuickShell IPC handlers and service integrations, not an in-QML socket server.
- `shell.qml:318-450` has startup/operation `Process` objects for Wi-Fi listing/actions, Bluetooth, and power profile reads. `wifiListProc` and `powerProfile` read processes have `running: true` at declaration (`shell.qml:321,451`); source shows these as initial reads rather than repeating timer launches. `shell.qml:460` starts a `hyprctl cursorpos` check every 4 seconds only while the dashboard is open.
- `components/EventsService.qml:82-85` runs a persistent watcher process. It is event-driven and restarts after exit; it is not a periodic shell-out loop.
- `island/Island.qml:1541-1551` runs `python3 scripts/privacy_detector.py` persistently. The source comment says it polls V4L2 file descriptors every 1.5 s. It may account for some ongoing Island CPU; **actual CPU was not measured**.
- `island/Island.qml:1702-1707` runs a persistent `tail -F` alert feed; `:1727-1752` and `:1758-1788` run persistent text/image `wl-paste --watch` listeners. These are resident event watchers, not one process spawned every tick.
- `island/Island.qml:1683-1685` runs `fc-list` at startup; `:1803` invokes the thermal read process no more than every 5 s while temperature is displayed in idle. `:1814-1824` runs `cava` while music is playing; fallback bars update at 110 ms while music mode is active.
- Dashboard `SysProbe.qml` launches a process for telemetry on `root.active`, plus `df` every 30 s and optional `nvidia-smi` at max(3 s, `tickMs`). Dashboard is lazily loaded and panes are loader-gated; dashboard closes unload pane content according to `Dashboard.qml:135-189` comments and Loader conditions.
- Toolbox's backend declares many command `Process` objects, but most default to `running: false` and are called on demand. The device poll at `components/ToolboxBackend.qml:391-398` is a recurring background exception.
- Static search found no `playerctl`/`nmcli` loop firing every second. `playerctl` calls in `shell.qml:1082-1092` are user actions. Some active-page MPRIS timers update position from service properties without spawning a new process.

### Windows, loaders, effects, repeaters, bindings

- The main shell constructs a number of window objects unconditionally at `shell.qml:1161-1180` (notification center/toast, dashboard host, carousel, AI Chat, Media Hub, Toolbox, radio popups, clipboard picker, and EventsService). Some are hidden when closed but their root object and window wrapper remain allocated. This is a plausible fixed RSS cost; per-window and scene-graph memory could not be attributed.
- The large Toolbox and Media Hub content is already first-open lazy-loaded: `ToolboxWindow.qml:13-15,43,84-87`; `MediaHubWindow.qml:13-15,43` and its `hubLoader` at about line 130. Both keep loaded content after close, preserving page state and any active backend timers. Dashboard lazily creates its panes via `components/Dashboard.qml:135-189`; Island state views are loaded through a Repeater of `Loader`s (`island/Island.qml:1906-1912`).
- No production declaration of `LazyLoader` was found. Standard `Loader` is used. Some root window wrappers are always instantiated, but large inner content is already lazy. Further laziness should be considered per component only after measuring RSS and checking service ownership.
- GPU effects are limited in the scan to targeted `layer.enabled`/`MultiEffect` uses: Island glow blur (`island/Island.qml:1870-1871`), notification/avatar and music artwork masks (`island/states/Notify.qml:100-113`, `Priority.qml:107-127`, `Music.qml:131-143`), a music artwork layer (`Music.qml:242`), selected wallpaper card effect (`components/WallpaperCarousel.qml:226-227`), and the brand mark (`components/BrandMark.qml:55`). They are not broadly applied to whole windows. Actual compositor cost is unverified.
- Repeater use is widespread, but most models are short UI arrays, workspace/state lists, media lists, or bounded result sets. No clear unbounded large Repeater affecting the closed idle shell was proven from source. `MediaHub.qml` is very large and contains many page-specific Repeaters; pages are created as visited by loader logic. A large loaded page may add RSS; this was not live sampled.
- No specific pathological JS-heavy binding loop was established. Candidate work to profile when panes are open: `SysProbe.qml` parses telemetry and maps per-core values each active tick; Island mode/visibility logic repeatedly filters small event/alert lists; Media Hub exposes derived list filters and JSON save keys over arrays. These execute on changing inputs or active views, not established as unconditional idle hotspots.
- No clear repeating animation with `running: true` under a permanently `visible: false` item was proven. The recurring animation found on hidden-capable music UI is gated with `st.visible` in `island/states/Music.qml:168,240`; animated dock indicators are gated on media/recording state (`components/LeftRail.qml:498,588`). Static visibility relationships can be indirect, so this finding remains a source-level check, not a runtime rendering trace.

## GPU / dGPU status

- This session reports Wayland (`XDG_SESSION_TYPE=wayland`, `WAYLAND_DISPLAY=wayland-1`), `QT_QPA_PLATFORM=wayland;xcb`, and no visible `__NV_PRIME_RENDER_OFFLOAD`/`__GLX_VENDOR_LIBRARY_NAME` override in its environment.
- PCI enumeration in this environment shows Intel UHD 770 (`i915`) and NVIDIA RTX 4050 Mobile (`nvidia`). `/proc/driver/nvidia/version` reports driver 615.78.08, but `nvidia-smi` fails with “couldn't communicate with the NVIDIA driver.”
- **Unverified:** which GPU Hyprland/QuickShell selected, whether QuickShell has NVIDIA device file descriptors, whether the NVIDIA GPU is runtime suspended, and whether GPS wakes it. Process environment and `/proc/<pid>/fd` could not be read because the reported PIDs are not visible. The environment variables visible to this audit tool are not necessarily those inherited by the desktop process, so their absence does not establish Intel rendering. No `nvidia-smi` utilization evidence is available.

## Ranked findings and safe follow-up

Savings are ranked qualitatively because no controlled baseline exists. No percentage or MiB promise is supportable from source alone.

| Rank | Finding and evidence | Estimated savings | Safe fix to consider | Risk |
| --- | --- | --- | --- | --- |
| 1 | Persistent Island privacy detector polls V4L2 every 1.5 s: `island/Island.qml:1539-1551`; process remains running when Island is otherwise idle. | **CPU: medium potential**, RAM: low-to-medium; actual contribution unverified | Profile the detector process and its polling loop first. If idle cost is material, reduce cadence or suspend while no capture device/activity exists, retaining event responsiveness. | Medium: delayed camera/mic activity detection or missed events. |
| 2 | Toolbox backend keeps a 10 s connected-device poll alive after first opening; Toolbox content is retained after close: `components/ToolboxBackend.qml:391-398`, `components/ToolboxWindow.qml:13-15,43,84-87`. | **CPU: low-to-medium**, RAM: medium after Toolbox has been opened; unmeasured | Gate device polling on Toolbox visibility, or stop/unload the backend on close if state persistence is not required. | Low-to-medium: stale device list until open/refresh; unloading may reset page state. |
| 3 | Several hidden window wrappers and services are created with the shell at `shell.qml:1161-1180`; Toolbox/Media Hub content then remains cached after first use. | **RAM: medium potential**, CPU: low in closed state; attribution unverified | Measure per-window RSS first; lazy-create only wrappers with demonstrated material cost and preserve singleton IPC/service ownership. | Medium: startup ordering, IPC references, window focus, or service behavior can regress. |
| 4 | Multiple constant service processes and timers in Island: privacy detector, clipboard watchers, alert tail; always-running 10 s timer at `island/Island.qml:903-922`; ongoing 2.5 s Brightness refresh and 1 s local media refresh at `config/Brightness.qml:195`, `config/MediaNowPlaying.qml:97`. | **CPU: low-to-medium combined**, RAM: medium combined; no per-process sample | Use `pidstat -C`/`top -H` and process tree to isolate each, then gate only services that are confirmed unnecessary in idle. | Medium-to-high for clipboard, notifications, privacy, and live status if disabled incorrectly. |
| 5 | High-frequency visual work occurs during active states: Island fallback spectrum at 110 ms (`island/Island.qml:1826`), active media position timers at 250 ms (`island/states/Music.qml:83`, `MediaHub.qml:1890`, dashboard cards), and animated spectrum bars. | **CPU/GPU: low at idle; medium while playing/expanded**, unverified | Keep current activity gates; profile fallback visualizer and reduce update rate only if active-state measurements show material cost. | Low-to-medium: less fluid visual feedback. |

There is no defensible estimate that these sources explain the reported 24% long-term average. The first next diagnostic should be per-PID and per-thread sampling in the real desktop across the requested four states, with child process CPU captured at the same time. If the shell is genuinely near 24% with everything closed, use `perf top -p <pid>` or `perf record -g -p <pid> -- sleep 30` on the live session to distinguish QML/scene graph work from a resident helper; do not restart the shell for this audit.

## Evidence gaps / unverified items

- No live read of PIDs 3653/3659, their PPIDs, argv, thread CPU, RSS, open GPU FDs, or cgroups.
- No 30-second scenario sampling; `pidstat`/`perf` absent and `top` sees only this tool's isolated process namespace.
- No live window inventory to confirm whether Toolbox, Media Hub, or Island expanded state was active at audit time.
- `nvidia-smi` unavailable despite NVIDIA PCI device and kernel module files; renderer selection and dGPU wake state are unknown.
- Static QML review can identify timer gates, processes, loaders, and effects but cannot prove which bindings are hot or how much RSS/scene-graph/GPU memory they consume at runtime.
