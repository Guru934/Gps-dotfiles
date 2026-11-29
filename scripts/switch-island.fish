#!/usr/bin/env fish
# Switch between the installed Tide Island and the GPS project island.
# Scoped strictly to the verified compositor session.

set -l REPO_DIR (realpath (status dirname)/..)
set -l SESSION_CTL "$REPO_DIR/scripts/gps_session.py"
set -gx GPS_ROOT "$REPO_DIR"
set -gx QML2_IMPORT_PATH "$REPO_DIR"
set -gx QML_IMPORT_PATH "$REPO_DIR"
set -l mode $argv[1]
set -l gps_path "$REPO_DIR/island/IslandProduction.qml"
set -l backend_file "$HOME/.config/quickshell/gps-island-backend"

if test "$mode" != gps; and test "$mode" != tide
    echo "usage: switch-island.fish gps|tide" >&2
    exit 2
end

if test "$mode" = tide
    echo "Tide Island has been retired; GPS Island is the sole island interface in GPS." >&2
    exit 1
end

set -l session_vars (python3 "$SESSION_CTL" validate --fish-env 2>&1)
if test $status -ne 0
    echo (string join " | " -- $session_vars) >&2
    exit 2
end
for kv in $session_vars
    set -l parts (string split -m 1 "=" -- "$kv")
    if test (count $parts) -eq 2
        set -gx $parts[1] $parts[2]
    end
end

# Stop only Tide's exact QuickShell command line in this session; never use UID-wide pgrep.
python3 "$SESSION_CTL" stop tide_island --timeout 2.0 >/dev/null 2>&1; or true

set -l island_pid (python3 "$SESSION_CTL" find island 2>/dev/null | head -1)
if test -z "$island_pid"
    nohup /usr/bin/quickshell --no-duplicate -p "$gps_path" >"$HOME/.config/quickshell/island.log" 2>&1 &
    disown
    set island_pid (python3 "$SESSION_CTL" wait-role island --timeout 0.8 2>/dev/null | head -1)
end
if test -z "$island_pid"
    echo "GPS island failed to start; check $HOME/.config/quickshell/island.log" >&2
    exit 1
end
python3 "$SESSION_CTL" record island $island_pid >/dev/null 2>&1; or true

mkdir -p (dirname "$backend_file")
printf '%s\n' "gps" >"$backend_file"
echo "GPS island is running"
