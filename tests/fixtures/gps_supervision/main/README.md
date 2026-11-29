# Phase 3B.2 Main-only guest

Run from the candidate worktree with the installed kernel and its matching
Bochs module. The runners build a disposable initramfs from installed runtime
files and use QEMU TCG. The guest has its own kernel, user manager, system and
session buses, logind, SDDM, and Wayland sockets.

```sh
python3 -B tests/fixtures/gps_supervision/run_main.py --kernel /path/to/vmlinuz --proof-only
python3 -B tests/fixtures/gps_supervision/run_main.py --kernel /path/to/vmlinuz
```

The proof boot checks isolation and runs the genuine watcher D-Bus dry run
before any graphical activation. The complete run also checks the guest unit
definitions, enters SDDM's direct Hyprland session, and prints evidence to
serial. QMP accepts the fixture's SDDM keys and the rail probe's F8 key
only after the isolation marker. The host runner owns its QEMU process and
uses no disk, filesystem share, bridged bus, display socket, or network adapter.

## Ownership and dependencies

The active guest envelope binds and orders itself before the Hyprland unit
and propagates stops to it. The separate UWSM session target requires and
follows the Hyprland unit and binds the graphical session target. The
Hyprland unit wants the envelope and binds to the session target. The candidate
preserves the admitted anchor's `Requisite=` and `After=` on the compositor
and envelope, with `StopPropagatedFrom=` on the envelope. Main binds to and
follows the exact ticket anchor. The owner relay also checks the compositor PID,
exec, invocation, start time, cgroup and both socket peers.

The guest anchor authorizes one foreground native start per permit. Its
`Type=exec` launcher runs QuickShell in the same PID after ticket validation.
Its stop path targets the ticketed service only. A small native stop helper gives the
verified QuickShell PID a bounded opportunity to quit and retains systemd's
control-group cleanup. Component stop revokes the permit. A deliberate owner
start issues a fresh permit while retaining the session ticket. Whole-owner
stop rotates the ticket only after jobs and the dedicated GPS slice drain.
No controller operation searches for processes by name.

## Candidate-only controls

The guest set of scripts includes the owned device watcher and a harmless
legacy launcher tripwire. Main's PATH denies direct power calls to
`systemctl`. The Tools tab disables Reload Shell, broad Wine cleanup, and
power actions in supervised mode. The reload probe visits the actual Tools
instance and exercises the guarded handler. The dashboard retains its
ordinary reload behavior outside supervised mode.

The color-changing rail probe is a guest-only control on the real rail
layer. The guest F8 binding invokes the same action as the rail button.
The action launches one fixture app by a fixed argv through an independent
transient `app.slice` scope. It does not accept a command from IPC or the
caller. The remaining application-launch routes, including tools, browser,
media and wallpaper actions, still require production migration.

## Evidence

The acceptance driver records the owner receipt, context validation, ticket
and permit preparation, submission, and returned native acceptance. The
Main unit's `Type=exec` active timestamp records service activation. It
stands for completed activation of the wrapper and does not record a
D-Bus `JobRemoved` signal. The launcher records when dispatch validation
completes and when it requests the in-place payload exec. Native unit, guest
Python and journald console observations use the guest monotonic clock.
Journald timestamps include forwarding latency.

The host records serial marker receipt and QMP completion using its own
monotonic clock. The host mapping-to-image interval starts at receipt of the
mapping record. Each evidence record identifies the run and its clock. The
first-rail target is two seconds. Host observation includes measurement
latency, and this fixture has no physical scanout probe or matched hardware
baseline.

For the F8 test the host captures fresh magenta at the verified position on
`Virtual-1`, issues F8, waits for Main's PID-tagged QML acknowledgment, and
polls that same position for green. The visual fixture uses monitor-level
damage tracking on Bochs. The startup profiles keep the default damage
tracking. The two 9×9 PPM crops are embedded in the serial log. The guest independently verifies the app's socket response,
exact argv and native scope.

## Startup comparison

```sh
python3 -B tests/fixtures/gps_supervision/run_main.py --kernel /path/to/vmlinuz --profile inert
python3 -B tests/fixtures/gps_supervision/run_main.py --kernel /path/to/vmlinuz --profile minimal
python3 -B tests/fixtures/gps_supervision/run_main.py --kernel /path/to/vmlinuz --profile real
```

Each invocation boots a fresh VM and exercises the same ticketed native
unit, slice, wrapper and dispatch validation for a first start and warm
restart. The inert payload runs foreground `sleep infinity`, the minimal
payload loads just a QuickShell layer and rectangle, and the real profile
loads `shell.qml`. The warm marker uses a distinct color to reject a
framebuffer retained from the previous invocation. Repeat each command
under the same kernel, host CPU allocation, guest RAM and vCPU count. The
full acceptance command exercises Main behavior and lifecycle separately.
