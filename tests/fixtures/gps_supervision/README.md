# GPS Phase 3A.2 supervision fixture

This prototype has one managed foreground role, two fake same-UID compositors,
and an independent application fixture. A short-lived controller admits and
stops the role. Systemd owns the job graph and all service processes.

## Run

Use the existing Arch-family host tools and a compatible readable kernel.
The first command stages zero fixture user units.

```sh
python3 tests/fixtures/gps_supervision/run_vm.py --kernel /path/to/vmlinuz --proof-only
python3 tests/fixtures/gps_supervision/run_vm.py --kernel /path/to/vmlinuz
```

QEMU TCG boots a temporary initramfs with serial I/O, no host shares, no
disks, and no network interface. Before issuing jobs, the guest driver
checks its boot ID against the host boot ID and verifies the private runtime,
loopback-only network, and user manager's kernel socket peer and cgroup.
The controller checks the guest boot flag, UID 4242, and runtime metadata
before invoking systemctl with a fixed environment. The host runner only
terminates its own QEMU process.

## Ownership and ordering

```mermaid
stateDiagram-v2
    [*] --> Idle
    Idle --> Prepared: verified designated compositor, drained GPS slice
    Prepared --> Open: publish ticket, submit start
    Open --> Open: repeat request, inspect native job or anchor
    Open --> Closing: authorized stop revokes ticket
    Prepared --> Closing: authorized stop revokes staged ticket
    Closing --> Closing: unknown or failed stop, keep fence
    Closing --> Idle: native stop completed, jobs and slice drained
    Open --> NativeDrain: designated compositor exits
    NativeDrain --> Prepared: fresh verified invocation and confirmed drain
```

The controller compares the caller's kernel cgroup to the manager's exact
compositor unit. The manager provides MainPID, InvocationID and ControlGroup.
The kernel provides the exact PID's start time and the Wayland and command
socket peers. The controller verifies both socket inodes across connection.
The manager-started anchor and role validate the ticket, actor and compositor
again at dispatch. B receives A's display environment in the test and still
fails the cgroup check. Status remains addressable without its sockets. An
authorized live owner can stop without reconnecting. The guest operator
endpoint can drain a dead owner only.

The login UID is the Linux trust boundary. This controller protects
cooperating entry points against stale requests and accidental cross-session
operations. Deliberate same-UID access to the manager or writable state can
bypass the protocol. The fake compositor's test relay accepts only kernel
peers attributed to the guest system test driver's cgroup.

- **Start.** One private slot and a short flock serialize updates. The
  controller publishes an open ticket bound to the verified invocation and
  submits one asynchronous native start graph. A submitted result confirms
  acceptance of the job. Readiness requires the role's own READY=1. The
  anchor and role unit names include the ticket, so a late native request
  for one generation cannot consume another generation's handoff.
- **Stop.** The first step publishes closing, revoking that ticket. A
  synchronous, irreversible stop of its exact anchor propagates to the
  role. The controller returns stopped only after the native call completes
  and inspection confirms no relevant jobs, active units, or populated GPS
  cgroup descendants. It then rotates the ticket. Unknown and failed
  results leave the fence in place. The dispatch checks never take the
  controller lock, so they cannot deadlock a synchronous stop.
- **Loss.** Compositor death triggers an inert equivalent of UWSM logout.
  The anchor uses Requisite, After, and StopPropagatedFrom with the
  designated envelope. With only a missing socket path, status reports
  degraded context and new starts fail validation. Explicit owner stop
  cancels pending work. Dispatch and readiness also revalidate the endpoint.

## Interfaces and limits

The host had systemd 262.2 and UWSM 0.27.2. A read-only query found the active
wayland-wm@hyprland.desktop.service and
wayland-session-envelope@hyprland.desktop.target. The installed compositor
template uses Type=notify and triggers UWSM shutdown on success or failure.
The shared graphical-session.target supplies no compositor identity.

Systemd 262 exposes GetUnitByPIDFD, StartUnit, StopUnit and native job
tracking. A D-Bus client can subscribe to JobRemoved before submitting and
match the returned job path. The fixture instead uses systemctl's synchronous
stop and independently confirms job and cgroup drain. JobRemoved reports
results such as done, canceled, failed, dependency, or timeout. Service
Result, ExecMainCode, and ExecMainStatus describe service exit. The recursive
cgroup population check separately establishes whether descendants remain.
Cancelling a job does not necessarily undo work already started. [Systemd 262 manager API](https://www.freedesktop.org/software/systemd/man/262/org.freedesktop.systemd1.html) · [Unit dependencies](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html) · [Kernel cgroup v2](https://docs.kernel.org/6.4/admin-guide/cgroup-v2.html) · [UWSM lifecycle](https://github.com/Vladimir-csp/uwsm)

The VM exercises native systemd with fake sockets and a fake logout graph.
Actual Hyprland/UWSM runtime attribution, real graphical logout, manager
reexec or cold restart, and a byte-level cut during an in-flight RPC are
outside this fixture. The controller crash cases bracket native calls, and
the delayed RPC case submits a real obsolete unit job after a confirmed stop.
Status groups deactivation with a terminated compositor. The native graph
and cgroup checks still gate release during deactivation. Socket loss by
itself does not install a background monitor.

## Phase 3A.3 real UWSM acceptance

The Phase 3A.3 branch starts at `gps-bridge-v1`
(`05865fce206361849fc793b7c33f0051ea0a037d`). The original fixture was
carried over from the reviewed Phase 3A.2 patch, SHA-256
`736e9d7fe2a1e039da9659048b6ea1386e441e2a15d50a1d4adcc68dffafc351`.
The fake-compositor runner keeps its original unit graph and scenario
suite. No launcher, production unit, or production Lua config is staged.

```sh
python3 tests/fixtures/gps_supervision/run_graphical.py --kernel /path/to/vmlinuz --proof-only
python3 tests/fixtures/gps_supervision/run_graphical.py --kernel /path/to/vmlinuz
```

The original seatd runner remains useful for testing the synthetic seat
and standalone UWSM launcher. To exercise the same regression assertions
with the SDDM/PAM/logind seat on hosts where Bochs stalls across a seatd
relogin, run the following command.

```sh
python3 -B tests/fixtures/gps_supervision/run_sddm.py --graphical-regression --kernel /path/to/vmlinuz
```

Both runners execute `graphical/accept.py` for native invocation and
startup-hook admission, the real Wayland roundtrip and IPC, conflicting
session rejection, socket loss and peer verification, pending-stop fencing,
manager reexec, exact-envelope logout, compositor crash and fresh owner
admission. Both require native signal and `OnFailure` journal evidence.
In the SDDM path, the guest verifies logind session removal and greeter
return in place of collecting the standalone launcher's exit status.

This host's QEMU build exposes `bochs-display`. The runner stages the
matching installed `bochs.ko` from beside the selected kernel. Aquamarine
opens the emulated DRM device through guest seatd and renders with Mesa
llvmpipe. No host GPU, accelerated graphics backend, nested Wayland
socket, host disk, filesystem share, network, or guest shell is forwarded.
The guest runtime starts at UID 4242. The driver verifies its mount and
device topology, generated boot ID, private manager socket peer, and the
D-Bus PID of `org.freedesktop.systemd1` before requesting guest seatd and
starting a graphical session. The harness reports crash journal events
only after its verified pidfd signal.

The guest entry uses the supported `uwsm start … hyprland.desktop`
interface, with a fixture entry executing the installed Hyprland binary
directly. This avoids the installed `start-hyprland` crash-restart
wrapper. The guest uses a synthetic tty seat/session environment and
no display manager. The native UWSM service templates and generated
relationships are used. The startup hook is the same Lua
`hyprland.start`/`hl.exec_cmd` mechanism as the production checkpoint,
with an explicit `uwsm finalize` before the test call. It records
the hook's process ancestry and actual cgroup. The fixture relay is
accessible only to the test driver's kernel cgroup.

The guest controller selects the exact `wayland-wm@hyprland.desktop.service`.
Its inert session anchor is bound to the corresponding
`wayland-session-envelope@hyprland.desktop.target`. The controller
verifies the manager's MainPID, InvocationID and cgroup, the running
executable's inode, and the kernel process start time. Endpoint names
from the hook select candidates. Both Wayland and Hyprland IPC peers
must belong to the verified compositor PID. The socket identities
and selected names are saved for later dispatch and status. Endpoint
loss still allows the live owner to stop its own role. During native
deactivation the controller keeps the ticket addressable and leaves
stop ordering to the native graph. It reports revocation only once
the former owner is gone and the GPS slice is drained.

The assertions distinguish submitted jobs, role readiness, native
compositor failure, and completion of the whole teardown. The guest
tests a real competing UWSM start. UWSM 0.27.2's shared graphical-session
guard rejects it in this topology. The earlier fake-compositor race
continues to cover parallel invocations. The UID remains the trust
boundary. Deliberate same-UID use of the manager or a request to
Hyprland IPC to launch new code in its own service cgroup is outside
the guard's threat model.

The exercised path leaves the stock Hyprland restart wrapper, logind and
display-manager launch, a second simultaneous real compositor, physical
GPU scanout, user-manager cold restart, and interruption at an arbitrary
byte inside a manager RPC for later validation. Disappearance of an
endpoint does not trigger background supervision.
