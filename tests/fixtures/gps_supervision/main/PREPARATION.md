# Phase 3B.2 preparation evidence

Antigravity prepared the read-only handoff for the baseline `gps-bridge-v1`
(`05865fce206361849fc793b7c33f0051ea0a037d`). Its source inventory and proposed
checks covered Main, the Phase 3A.1 parent-owned watcher, the Phase 3B.1 SDDM
fixture, legacy startup bypass, independent app cgroups, and compositor evidence.

The preparation identified the Tools Reload Shell call to `run-gps.fish`,
interactive helpers that inherit Main's cgroup, the need to verify watcher
parentage, and the distinction between IPC and visible rail output. Its
suggested acceptance covered first frame, foreground execution, owned child,
stop/start, independent app survival, logout, Main crash and packaged rollback.
The implementation brief adds a real launch from Main, compositor crash,
stale-start rejection, teardown evidence, and a runtime UWSM graph audit.

The original handoff is in the task conversation. Codex independently verified
both source patch digests, all 30 source paths and modes, patch applicability to
the baseline, and the imported bytes and modes. The import manifest records the
source branches, paths, baseline and hashes, including the four pre-integration
watcher files and the complete 26-file Phase 3B.1 snapshot. Intentional
candidate edits follow that import.

Corrections from source inspection are significant for the trial.

- `gps-start-safe` permits an unowned notification name. It rejects conflicting
  ownership and fails closed if it cannot verify ownership or encounters
  Caelestia's startup race. The guest bypasses the wrapper.
- UWSM's envelope and session targets have distinct positions. The previously
  qualified envelope stop binding is preserved pending examination of the
  live guest graph.
- A mapped layer and a working IPC endpoint each give separate milestones.
  The pixel evidence must come from compositor screencopy or presentation
  feedback.
- SIGTERM and cgroup drain are checked independently of QML destruction.
- QuickShell 0.3.2 metadata declares `Quickshell.processId` read-only. The
  runtime PID is independently checked through watcher parentage.
