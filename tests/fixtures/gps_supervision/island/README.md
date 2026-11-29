# Phase 3B disposable Island fixture

Run the combined Main and Island acceptance from the repository root.

```sh
python3 -B tests/fixtures/gps_supervision/run_island.py \
  --kernel /usr/lib/modules/6.18.60-2-cachyos-lts/vmlinuz \
  --quickshell-package .snapshots/quickshell-rebuild/quickshell-gps-guest.tar
```

See [the guest build procedure](build/README.md) for the package.

The runner boots the existing diskless SDDM fixture with 3,072 MiB RAM,
Bochs display, TCG and a private user bus. The named kernel and the
installed QuickShell and QtDBus inputs below are the qualified inputs.
The original Main runner remains available through `run_main.py`.
Guest-only staging uses the original `island/IslandProduction.qml` entry,
wraps the staged Island component in an admission gate, and disables
optional clipboard, privacy and alert feeds absent from this fixture.

## Service graph and control

```text
admitted direct Hyprland / UWSM envelope
    └─ gps-session@<ticket>.service
        ├─ gps-main@<ticket>.service       existing Wants from session
        └─ gps-island@<ticket>.service     explicit owner request
```

Island declares `Requisite`, `BindsTo` and `After` on its exact session unit.
Both foreground instances have individual unit cgroups inside
`session-gpsmain.slice`. The controller checks the existing compositor
and session admission, submits a one-use Island permit, and revokes it
before stop. Native MainPID, cgroup and InvocationID fence the launcher
and the QML verifier. The running Island process is the service MainPID.
systemd sends SIGTERM to the Island control group, with a three-second
stop timeout and `Restart=no`.

The fixture owner relay reserves a one-use permit with `prepare-island`.
The caller passes that permit back as the argument to `start-island`.
A successful `stop-island` revokes and drains the prior permit. The
controller checks that native jobs, the service cgroup and the old
foreground PID's bus connections have drained before returning success.
Explicit ownership retry requires another reservation after stop. A
lost manager acknowledgement leaves the ticket fenced until session
teardown and a new ticket. Mutating Island IPC requires the admitted owner
relay and the current Island InvocationID. QuickShell's guest IPC object uses that
InvocationID as part of its target, so a stale target cannot address a
new invocation. Guest Main can query the scoped read-only state,
including notification history. The staged legacy starts report a
tripwire and refuse activation. The original scripts remain available
in every regular checkout and the separate Main profile.

## Qualified Phase 3B.3 baseline

The `--legacy-elf-baseline` runner selector restores the Phase 3B.3
binary-edit path for historical comparison.

### Notification registration provenance

- QuickShell 0.3.2 AUR build, Git revision
  `9b0f339b19057f4731bf3b48293307d7ef241671`.
- Original binary SHA-256
  `3492ebc608458465ce48411a56a23d6dce3f969abbed0470384c1509f6765969`.
- QtDBus SHA-256
  `5642887aa744ecdc8c05422c7dfd1549c61698bd4a82042f6572c980014319ad`.
- Patched guest binary SHA-256
  `1e09edea4b9b82e9705edb4107119feb3abaf6a2aa57c0309662bbc88122c47a`.

The corresponding upstream source is
`src/services/notifications/server.cpp` at that revision. The constructor
registers the object and calls `tryRegister()` on Qt's session connection.
The unregistration callback's sole effect is a second call to
`tryRegister()`. In the reviewed x86-64 ELF, its entry is file offset
`0x398d00`. The guest patch leaves the four-byte branch landing pad intact
and places a return at `0x398d04`. It also corrects the conflict diagnostic.
It checks both full input hashes plus the expected entry bytes and
diagnostic. Qt's existing synchronous name claim uses no queue and no
replacement. The server object and name stay on the same connection.
The runner verifies the name's unique owner, sender PID and UID against
the service PID, executable, argv, cgroup and invocation.

Close the RAM-only guest to discard the staged patch. For a rollback
rehearsal with the original QuickShell and the established Main fixture,
run `run_main.py` with the same kernel. The integrated scenario also
logs into the standard packaged SDDM entry and compares the staged
descriptors byte for byte after teardown. The patch fixture is the only
system unit that creates the variant and it runs after the guest boots.

The independent private-bus negative control uses stock QuickShell.
A test-only preload releases the name through the patched probe
process's original Qt session connection. This verifies ownership loss
on a live bus. The real Island service receives no preload.

## Requalified R1 acceptance environment (`qt6-base 6.12.1-1.1`)

After the 2026-11-28 host upgrade, historical kernel `6.18.60-2-cachyos-lts` and
`qt6-base 6.12.0-5.1` (`QT_DBUS=5642887a...`, stock `ORIGINAL=3492ebc6...`) are
no longer installed on the host. R1 requalifies cleanly against:

- Guest & host kernel: `/usr/lib/modules/6.18.65-1-cachyos-lts/vmlinuz` (`9b87d03d1107d1e6c8336194d460796228beee482cce1e3f2a9dd99d172553af`)
- Upstream QuickShell revision (unchanged): `9b0f339b19057f4731bf3b48293307d7ef241671`
- Host stock `/usr/bin/quickshell`: `d48b179a21673274f42213ef7464c19698751c93ed10ebd9e92b7923b70333f1`
- Host `/usr/lib/libQt6DBus.so.6` (`qt6-base 6.12.1-1.1`): `988913acdda961131ab697ae03f21687af245d1c99a6484c8320b2e34fbff711`

```sh
python3 -B tests/fixtures/gps_supervision/run_bound_acceptance.py \
  --kernel /usr/lib/modules/6.18.65-1-cachyos-lts/vmlinuz \
  --quickshell-package .snapshots/quickshell-build-r1/quickshell-gps-guest.tar \
  --output .snapshots/combined-main-island-r1-remediation \
  --candidate "$(git rev-parse HEAD)"
```

The source manifests record the baseline, file hashes and modes, package
and binary digests, run ID, and runtime versions. The serial log ties the
same run ID to the QEMU command and initramfs digest. A difference between
the source manifests makes the runner return failure.

The scoped-launch adapter uses the installed UWSM 0.27.2 desktop-entry
resolver for field codes, actions, terminal selection and working directory.
It requires a scope in `app-graphical.slice` and explicitly disables
systemd argument expansion. Entries that require D-Bus activation are
refused because the activation target's cgroup is outside the adapter's
control. Command and web helpers also enter application scopes. An
existing browser can still handle a URL through its own activation path.
Calculator copy is a short-lived clipboard operation.

The guest opens the live Island launcher and invokes its activation
handler on two real desktop entries or actions. It verifies peer PID,
start time, argv, working directory and manager scope. The legacy negative
control uses the desktop entry's direct execution path and must disappear
on Island stop. The scoped applications must respond across Island stop
and restart, with Main still responsive. Graphical session logout retires
the graphical application slice.

The Main acceptance marker is unique to the verified native invocation.
Each layer observation also validates the native PID and Main IPC before
publishing its geometry. The host uses the original window for sampling
and the original 35-second deadline for F8. In the earlier contended
failure, Hyprland IPC was demonstrably stalled. The shared color and
post-diagnostic capture left timely rendering of the replacement
unverified. The two-second hardware startup target is still open.
