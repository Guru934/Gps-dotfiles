# Phase 3B.1 SDDM launch fixture

This fixture qualifies a login boundary with a real SDDM greeter, PAM,
logind and UWSM. GPS ownership is represented by the inert Phase 3A.3
role and its child. The worktree starts at
`05865fce206361849fc793b7c33f0051ea0a037d`. It imports the reviewed
Phase 3A.3 patch SHA-256
`be0015b09bb8b968e65eb2565f53f8ca8e98bdf45ab34290561fd9f6ffbcb6f8`.
The source and import were compared file by file. The manifest in
`.snapshots/phase3b1-imports.sha256` lists the exact earlier A.2 and
A.3 file content hashes and modes.

```sh
python3 tests/fixtures/gps_supervision/run_sddm.py --kernel /path/to/vmlinuz --proof-only
python3 tests/fixtures/gps_supervision/run_sddm.py --kernel /path/to/vmlinuz
```

The runner stages installed package code into a temporary initramfs.
There are no block devices, filesystem shares, forwarded buses, GPU
passthrough or network adapter. The test uses QEMU TCG with emulated
Bochs DRM. Serial logging and QMP use separate inherited pipes to the
runner's own QEMU process. QMP only sends the three fixture keys after
the guest's isolation check. The proof-only run has no keyboard
monitor or SDDM activation path. In the full run, the guest user
manager, both D-Bus scopes, logind, the runtime directory and absence of
an active SDDM are checked before activating SDDM. The guest retains
its own UID-4242 manager through logout using fixture-only linger, so
the test can observe teardown and retry. The guest drives a real Xorg
SDDM greeter and registers a real Wayland login with logind.

The guest-only PAM configuration requires password verification with
`pam_unix` and session creation with `pam_systemd`. A random disposable
password is generated during staging. The greeter's A/B/X choices send
the correct or deliberately incorrect guest credential through SDDM's
normal login API. No credentials are echoed. The test uses the guest
PAM stack and its actual failure/session signals. Host credential
stores and authentication configuration are never staged.

SDDM offers a separate `gps-direct-uwsm.desktop` entry. It executes
`/fixture/sddm/select-direct`, which scopes `XDG_DATA_DIRS` to
`/fixture/share:/usr/local/share:/usr/share` and executes
`uwsm start -F -e -D Hyprland hyprland.desktop`. The fixture-only
descriptor selected in that directory has `Exec=/usr/bin/Hyprland`.
The packaged SDDM entry and its packaged inner Hyprland descriptor
are retained verbatim for rollback. UWSM retains the exact
`wayland-wm@hyprland.desktop.service` and
`wayland-session-envelope@hyprland.desktop.target` in both paths.
The driver verifies the actual native exec and environment rather
than assuming the unit name distinguishes the paths.

The direct hook captures its invocation at startup. A request to
prepare automatically carries that captured invocation. A durable
guest slot allows a first automatic offer only while the slot is
clean. Whole-owner stop leaves a tombstone and rotates its ticket.
This intentionally requires deliberate admission for later guest
logins. The static controller remains a fixture. A losing guessed
context, different kernel cgroup, old invocation or old ticket
cannot install a role. The wrapper's MainPID cannot pass the verified
Hyprland executable check, even when its child owns legitimate
Wayland and Hyprland sockets. The account holder's direct authority
over same-UID processes remains outside this cooperating-caller test.

The acceptance waits for real logind sessions, UWSM bind jobs, usable
Wayland/IPC, and native cgroup drain. Guest fault injection uses a
pidfd pinned to an exact verified compositor child. The runner
terminates only its own QEMU process. A/B selection and crash tests
never invoke the GPS desktop or host services.

Guest staging uses UWSM's supported `UWSM_WAIT_VARNAMES_TIMEOUT=90`
for both entries to accommodate software-emulated startup. Package
entry contents remain unchanged. If an emulated DRM output stalls
before Hyprland's real startup event, the driver can request a
headless output via the IPC socket of an already verified guest
compositor. The actual Lua callback still starts the fixture relay.

Wrapper characterization checks the replacement's process start
time, parent/cgroup and inherited invocation while it exists. Its
socket peers are diagnostic. A short-lived safe-mode child can fail
on emulated DRM. Functional rollback is checked separately through
a fresh packaged login with both IPC and Wayland ready, followed by
orderly UWSM logout. The delayed request cases model deferred
dispatch with the old captured invocation. They do not simulate a
partially delivered D-Bus RPC.
