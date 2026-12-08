# Watchdog lifecycle

**Review status — NOT READY.** Same-session startup and recovery serialize
even when their XDG runtime directories differ. Two compositor signatures
under one UID still have different startup locks, while Fish cleanup
can target processes across the UID. Fixture recovery entered while the
other signature's Fish process held its lock. The watchdog also rejects
an owned mode-0755 `gps` child inside a private XDG runtime, which existing
GPS helpers can create with umask 022.

Fish captures a stop generation for its detached startup gate. Manual starts,
the gate, and mode changes all register launches through the same lifecycle
lock and session record. Previously a manual start could detach before
registering. Stop could then return before that child published its PID. An
earlier repair had a second window where a controller could publish active
after expiry and die before retracting the write.

## Activation and cancellation

The session record is atomically replaced. The lifecycle lock protects each
state transition and the generation fences detached gate requests.

- **Idle → pending.** The controller registers the mode, generation, random
  token and monotonic deadline before spawning. It binds the PID, kernel
  start time and expected executable inode under the same lock.
- **Pending → ready.** The worker proves its process lifetime, UID, executable,
  compositor signature, exact invocation and token. This publication conveys
  process identity.
- **Ready → offered.** The controller validates the bound worker using a pidfd
  and publishes an offer carrying the same deadline and identity. An offer
  carries no authority to monitor or recover. A controller that dies before
  the offer is published leaves pending or ready state, which expires.
- **Offered → active.** The worker acquires the lifecycle lock, verifies the
  current offer, and samples the monotonic clock. A sample strictly before the
  deadline is the acceptance point for a successful activation. The worker
  publishes active before releasing the lock or doing any monitoring or
  recovery. A pause during the write leaves other lifecycle commands unable
  to change the generation until the lock is released. A worker crash before
  publication leaves the offer, and a crash after publication leaves a record
  bound to a dead process. A late offer from a stalled or crashed controller
  still expires before the worker can accept it. The controller reports
  success only after seeing a published active worker and checking its pidfd.
- **Stop.** Stop increments the generation under the lifecycle lock. It clears
  pending, ready and offered requests. For an active worker, it publishes
  stopping, signals the verified pidfd and waits for exit. The worker can
  exit without taking the lock. Stop confirms exit before reporting stopped.
  A timeout retains stopping state.
- **Mode change.** Mode selection fences earlier requests and stops the previous
  worker under the same lock. If replacement is needed, it registers the new
  request before releasing that lock. The CLI reports an active mode only
  after worker acceptance. The persistent auto flag supplies the initial
  preference. Explicit selection takes precedence for the current session.

Dead workers and expired requests are reconciled under the lock. Workers
leave record cleanup to the controller. A fresh token distinguishes separate
launches within one generation.

## Startup and recovery lock

The lifecycle state and startup lock use the same private UID directory under
the root-owned sticky `/tmp`. The boot ID and Hyprland instance signature select
the lifecycle directory. This location remains stable if logind's runtime
directory appears or disappears. `XDG_RUNTIME_DIR` still supplies the
compositor context, subject to ownership and socket checks, and cannot
redirect the coordination lock. A conflicting compositor context prevents
watchdog operation. Fish can coordinate startup before the compositor socket
is available and can proceed if the generation snapshot is unreadable.

Bash uses the shared resolver for a nonblocking preflight. Fish acquires the
actual lock and holds the descriptor through the startup pass, with the
descriptor closed for commands launched by Fish. Recovery takes the lifecycle
lock first and tries the same startup lock without waiting. It rechecks the
active auto token and component identity before directly executing QuickShell.
The descriptors close on exec. An executed QuickShell is a desktop component
and remains running when the watchdog stops.

Missing or unsafe coordination metadata yields an explicit error before a
conflicting startup pass or recovery can proceed. This is independent of the
watchdog's readiness and the compositor's authentication and session startup.
