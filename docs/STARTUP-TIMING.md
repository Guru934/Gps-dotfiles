# Opt-in GPS startup timing

The recorder is disabled unless `GPS_STARTUP_TRACE=1` is present in the
startup process environment. These changes are isolated in this worktree and
are not installed in the active session. Enabling tracing does not install or
restart anything by itself.

For a future, separately approved test session using the reviewed code, supply
`GPS_STARTUP_TRACE=1` in the environment of the process that invokes
`scripts/gps-start-safe`. For example, in a disposable graphical test session,
not the active desktop:

```sh
env GPS_STARTUP_TRACE=1 /path/to/reviewed/gps/scripts/gps-start-safe
```

That command launches GPS and may stop or replace existing session processes;
do not run it in the current desktop. Startup initiated through a different
path may omit notification validation or run correlation. Capturing a real
login requires arranging for this environment variable to reach the login
startup process, which is outside this task and requires a separately reviewed
and reversible test plan.

To disable, omit or unset `GPS_STARTUP_TRACE` in the process environment before
the next startup. To remove previously recorded data, remove only the
user-owned `${XDG_CACHE_HOME:-$HOME/.cache}/gps/startup-timing.jsonl` file after
reviewing the path. No service or configuration is installed by this facility.

Each JSON line contains `event`, `monotonic_ns`, `boot_id`, `session_id`, and
`run_id`. The monotonic clock is shared between processes on a Linux boot;
compare events only when boot IDs match, grouping by session and run ID. Empty
session/run IDs mean correlation is incomplete. Event writes are best effort:
they may be dropped on contention, errors, or when the 256 KiB cap is reached.
Delete or archive the file explicitly before a later measurement if it is full.
The file is created with mode 0600 and refuses symlinks and non-private files.
Only fixed event names and sanitized identifiers are recorded.

Events labeled `*_process_validated` mean UID, executable and QML path matched;
they do not establish IPC readiness. `compositor_ipc_ready` records a
successful `hyprctl version` query, not Wayland presentation. Wallpaper restore
and theme extraction events indicate command completion, not visual readiness
or success. Launch events occur just before the launch call and are omitted if
the existing process was reused. Events after `startup_complete` can occur
because the watchdog gate runs asynchronously. The recorder currently measures
neither QuickShell IPC readiness, first presented frame, first interactive input,
nor assistant control socket readiness.

Recording uses one short-lived Python process per enabled event, with a 200 ms
timeout on synchronous startup events. Its startup and
scheduling overhead and its monotonic timestamp are part of the measurement;
compare repeated traces rather than claiming sub-millisecond precision. Disabled
tracing does not create a file or launch a recorder. No event failures block GPS.
