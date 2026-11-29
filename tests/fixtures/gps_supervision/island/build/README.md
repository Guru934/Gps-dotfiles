# Rebuild the guest QuickShell

The offline build VM starts from QuickShell 0.3.2, revision
`9b0f339b19057f4731bf3b48293307d7ef241671`, tree
`460cb7c95bc961b114fa97dd37211c09543859df`. The builder uses `git archive`
from a read-only local upstream mirror and verifies archive SHA-256
`7e66adbf57dc0d52348eb516cffd304505b5ebd07648ce1af968cc21c07268bd`.
The checkout does not need a working tree. The upstream URL is
[git.outfoxxed.me/quickshell/quickshell](https://git.outfoxxed.me/quickshell/quickshell).

The isolated toolchain image uses the explicit packages in
`run_build_vm.py` and their installed dependency closure. The runner
copies package-owned tools, libraries, headers, and build data into a new
worktree directory. It strips set-ID bits and records exact package
versions, file hashes, symlink targets, and resulting modes in
`toolchain.json`. It rejects a changed snapshot using `toolchain.sha256`.
Keep that full manifest and the staged `root/usr` together. A future host
can rebuild with `--toolchain-snapshot <preserved-build-output>`; the
runner checks each restored file and symlink against the same lock. The qualified kernel is
CachyOS LTS 6.18.60-2 with SHA-256
`c945f7e28e1824bf4fdefbdde244b007399969f18fb9971e3f7b2c90672b5b32`.
Use the frozen snapshot or qualify an updated toolchain after a distro update.
On the post-2026-11-28 host environment (`6.18.65-1-cachyos-lts`, `qt6-base 6.12.1-1.1`),
the historical `6.18.60-2-cachyos-lts` kernel (`c945f7e2...`) and Qt `6.12.0-5.1`
toolchain (`6ed3aabf...`) are no longer present; the requalified inputs pin kernel
`9b87d03d1107d1e6c8336194d460796228beee482cce1e3f2a9dd99d172553af` and toolchain
`99b13791c0e76bf4837fe73ff92bd81c5f0d9b724094ece037fe2ab348c8f8a7`.
The builder stages only the isolated build disk and gives the VM no host shares, devices, or network.

From the GPS candidate root, set `QS_SOURCE_GIT` to the path of the local
upstream mirror. Use a new output directory for each build.

```sh
python3 -B tests/fixtures/gps_supervision/island/build/run_build_vm.py \
  --kernel /usr/lib/modules/6.18.65-1-cachyos-lts/vmlinuz \
  --source-git "$QS_SOURCE_GIT" \
  --output .snapshots/quickshell-rebuild
```

The build verifies the source and `notification-registration.sha256`,
applies the patch without fuzz, and configures CMake with Ninja, Release
and `-O1 -DNDEBUG`. The build leaves upstream module defaults enabled,
uses the `/usr` install prefix and `lib/qt6/qml` QML prefix, and sets
the distributor to `GPS disposable guest`. It installs into a staging
tree, records the version and binary SHA-256, and produces an install
archive with normalized entry times and owners. The builder records the
source revision, patch, toolchain, binary and archive digests in a JSON
sidecar. Preserve both files. A successful clean build verifies recipe
repeatability with these inputs. The guest uses the same in-VM build path on each run. QuickShell embeds
source paths in its diagnostics, so a worktree cross-check in a different
absolute directory can produce a different binary hash. Compare artifacts
built with the same path and toolchain to verify byte identity.

```sh
python3 -B tests/fixtures/gps_supervision/run_island.py \
  --kernel /usr/lib/modules/6.18.60-2-cachyos-lts/vmlinuz \
  --quickshell-package .snapshots/quickshell-rebuild/quickshell-gps-guest.tar
```

Use `--notification-only` to run fresh installation, private-bus
registration and stock rollback without a graphical login.
`--lifecycle-only` repeats graphical lifecycle and rollback after a completed
cancellation matrix. `--teardown-only` starts a healthy Island and focuses
on the Main restart, manager ambiguity, logout, compositor failure and
packaged rollback. These profiles report distinct completion markers.
A missing Main framebuffer still fails the host graphical verdict.

The installer verifies the existing stock QuickShell and QtDBus hashes
in the fresh RAM-only acceptance guest. It installs the exact package's
executable under `/fixture/island/quickshell`. Main continues to use
`/usr/bin/quickshell`. The runner checks the new executable on a
separate private bus before opening the graphical session. Once all
admitted services have drained and packaged SDDM has been verified, the
guest disables future managed launches, verifies the native drain,
restores the pinned stock bytes at the same private path, checks both
hashes, and repeats the stock incumbent-release behavior there.
Booting without the Island profile also leaves the guest on the
unmodified stock entry.

## Source policy and updates

The QML singleton creates the C++ notification server once per process.
The guest source patch exports the notification object on
`QDBusConnection::sessionBus()` and makes one synchronous name request
on that same connection. Qt's `DontQueueService` and
`DontAllowReplacement` select D-Bus `DO_NOT_QUEUE` with replacement
bits clear. Conflict or error retracts the export. After acquisition,
the watcher retracts the export when the old owner is this connection's
unique name. It performs no name claim when any owner disappears.
[Qt D-Bus API](https://doc.qt.io/qt-6/qdbusconnectioninterface.html)
[D-Bus name request specification](https://dbus.freedesktop.org/doc/dbus-specification.html#bus-messages-request-name)

Porting requires reviewing the updated server and QML singleton,
confirming the object export and claim still share a connection, and
testing the native D-Bus flags, one-attempt lifecycle and disconnect
fence against the new Qt/broker inputs. Rebuild from a clean guest and
rerun private-bus, cancellation, graphical lifecycle, fresh install and
stock rollback checks. The integration should continue to pin the old
build until those gates pass. The optional ELF baseline in the fixture
preserves the Phase 3B.3 evidence path for comparison.

Upstreaming an explicit, opt-in one-attempt registration policy would let
supervised callers request this behavior while preserving the current
fallback behavior for existing shells. Until a suitable upstream API
ships and passes the same tests, the source patch and its qualified build
inputs are a custom-build maintenance cost.
