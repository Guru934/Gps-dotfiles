#!/usr/bin/env fish
# === Aetheric Shell: session-scoped startup orchestrator ===

set -g REPO_DIR (realpath (status dirname)/..)
set -g SESSION_CTL "$REPO_DIR/scripts/gps_session.py"

set -l gps_runtime_root "$XDG_RUNTIME_DIR"
if test -z "$gps_runtime_root" -o ! -d "$gps_runtime_root"
    set gps_runtime_root "/tmp/gps-"(id -u)
end

# Preserve concurrency-skip contract if a global lock is already held before
# session resolution (e.g. legacy lock contention callers).
if not set -q _GPS_STARTUP_LOCKED
    if not set -q HYPRLAND_INSTANCE_SIGNATURE; or test -z "$HYPRLAND_INSTANCE_SIGNATURE"
        set -l legacy_lock "$gps_runtime_root/gps/startup.lock"
        if test -f "$legacy_lock"; and command -v flock >/dev/null 2>&1
            if not flock -n "$legacy_lock" true 2>/dev/null
                printf '[%s] GPS startup: another startup pass is in progress (lock held at %s). Skipping duplicate.\n' (date '+%Y-%m-%d %H:%M:%S') "$legacy_lock" >>"$HOME/.config/quickshell/startup.log" 2>/dev/null; or true
                echo "GPS startup: another startup pass is in progress. Skipping duplicate." >&2
                exit 0
            end
        end
    end

    # Validate authoritative compositor session before acquiring session lock or
    # inspecting/signaling any processes. Missing or ambiguous identity fails closed.
    set -l session_vars (python3 "$SESSION_CTL" validate --wait 5.0 --fish-env 2>&1)
    set -l val_rc $status
    if test $val_rc -ne 0
        set -l val_err (string join " | " -- $session_vars)
        printf '[%s] ERROR: %s\n' (date '+%Y-%m-%d %H:%M:%S') "$val_err" >>"$HOME/.config/quickshell/startup.log" 2>/dev/null; or true
        echo "$val_err" >&2
        exit $val_rc
    end

    for kv in $session_vars
        set -l parts (string split -m 1 "=" -- "$kv")
        if test (count $parts) -eq 2
            set -gx $parts[1] $parts[2]
        end
    end

    if command -v flock >/dev/null 2>&1
        set -gx _GPS_STARTUP_LOCKED 1
        flock -o -n "$GPS_STARTUP_LOCK" fish (status filename) $argv
        set -l flock_rc $status
        if test $flock_rc -eq 1
            printf '[%s] GPS startup: another startup pass is in progress (lock held at %s). Skipping duplicate.\n' (date '+%Y-%m-%d %H:%M:%S') "$GPS_STARTUP_LOCK" >>"$HOME/.config/quickshell/startup.log" 2>/dev/null; or true
            echo "GPS startup: another startup pass is in progress. Skipping duplicate." >&2
            exit 0
        end
        exit $flock_rc
    else
        printf '[%s] WARN: flock not found; proceeding without startup concurrency lock\n' (date '+%Y-%m-%d %H:%M:%S') >>"$HOME/.config/quickshell/startup.log" 2>/dev/null; or true
    end
end

# Re-validate session inside the locked pass (covers direct _GPS_STARTUP_LOCKED invocations too).
set -l session_vars (python3 "$SESSION_CTL" validate --wait 5.0 --fish-env)
if test $status -ne 0
    echo "GPS startup aborted: compositor session identity is invalid or unavailable." >&2
    exit 2
end
for kv in $session_vars
    set -l parts (string split -m 1 "=" -- "$kv")
    if test (count $parts) -eq 2
        set -gx $parts[1] $parts[2]
    end
end

set -gx LC_CTYPE C.UTF-8
set -gx GPS_ROOT "$REPO_DIR"
set -gx QML2_IMPORT_PATH "$REPO_DIR"
set -gx QML_IMPORT_PATH "$REPO_DIR"
set -g __done_enabled 0

if command -v hyprctl >/dev/null 2>&1
    hyprctl setenv GPS_ROOT "$REPO_DIR" >/dev/null 2>&1; or true
end

mkdir -p "$HOME/.config/quickshell"

# Keep runtime diagnostics in a user-owned cache directory rather than shared
# /tmp paths, which may belong to another user or a previous sandbox session.
set -l gps_cache_root "$HOME/.cache"
if set -q XDG_CACHE_HOME; and test -n "$XDG_CACHE_HOME"
    set gps_cache_root "$XDG_CACHE_HOME"
end
set -l gps_log_dir "$gps_cache_root/gps/logs"
mkdir -p "$gps_log_dir"
set -l gps_shell_log "$gps_log_dir/qs-gps.log"

# Ensure repository-managed user fontconfig is installed
if not test -e "$HOME/.config/fontconfig/fonts.conf"
    "$REPO_DIR/scripts/setup-fonts.sh" --no-cache >/dev/null 2>&1; or true
end

# Ensure repository-managed UWSM environment configuration is installed
if not test -e "$HOME/.config/uwsm/env"
    "$REPO_DIR/scripts/setup-uwsm.sh" >/dev/null 2>&1; or true
end

# Ensure consistent cursor configuration across GTK, Qt, and XWayland
"$REPO_DIR/scripts/setup-cursor.sh" >/dev/null 2>&1; or true

# Visible startup log: every run appends here so a startup failure leaves a
# trace even after the previous QuickShell log is rotated by the next run.
function log --argument-names msg
    printf '[%s] %s\n' (date '+%Y-%m-%d %H:%M:%S') "$msg" >>"$HOME/.config/quickshell/startup.log"
end
log "run-gps.fish starting (user "(whoami)", session $GPS_SESSION_KEY)"

# 0. Wait until the compositor accepts Wayland clients.
set -l ready_tries 0
while not hyprctl version >/dev/null 2>&1
    set ready_tries (math $ready_tries + 1)
    if test $ready_tries -ge 200
        log "WARN: compositor not reachable after 10s - continuing anyway"
        break
    end
    sleep 0.05
end
if test $ready_tries -gt 0
    log "compositor ready after ~"(math "0.05 * $ready_tries")"s of waiting"
end

# 1. Stop only the stale GPS shell (and drain its owned watcher) and session-owned
#    auxiliary daemons belonging strictly to THIS verified compositor session.
#    GPS Island is left running if already alive in this session.
for entry in (python3 "$SESSION_CTL" stop-roles shell awww mpvpaper wallpaper_watcher clip_any 2>&1)
    set -l parts (string split -m 1 ":" -- "$entry")
    if test (count $parts) -eq 2
        if test "$parts[2]" = "graceful"
            log "stopped $parts[1] gracefully (session $GPS_SESSION_KEY)"
        else if test "$parts[2]" = "killed"
            log "force-killed $parts[1] after 1.5s timeout (session $GPS_SESSION_KEY)"
        end
    end
end
rm -f "$gps_shell_log" "$HOME/.config/quickshell/theme.log"

# 1b. Start Polkit authentication agent once per compositor session.
# Does not terminate on shell restart so elevation sessions are preserved.
set -l polkit_pat "hyprpolkitagent|polkit-kde-authentication-agent-1|polkit-gnome-authentication-agent-1|polkit-mate-authentication-agent-1|pantheon-polkit-agent|lxpolkit"
set -l existing_polkit (python3 "$SESSION_CTL" find polkit 2>/dev/null | head -1)
if test -z "$existing_polkit"
    set -l polkit_started 0
    if systemctl --user is-enabled hyprpolkitagent.service >/dev/null 2>&1
        if systemctl --user start hyprpolkitagent.service >/dev/null 2>&1
            log "started polkit agent via hyprpolkitagent.service"
            set polkit_started 1
        end
    end
    if test $polkit_started -eq 0
        set -l candidate_agents \
            "$POLKIT_AGENT_BIN" \
            /usr/lib/hyprpolkitagent/hyprpolkitagent \
            /usr/lib/hyprpolkitagent \
            (command -v hyprpolkitagent 2>/dev/null) \
            /usr/lib/polkit-kde-authentication-agent-1 \
            /usr/lib/polkit-gnome/polkit-gnome-authentication-agent-1 \
            /usr/libexec/polkit-gnome-authentication-agent-1 \
            /usr/lib/mate-polkit/polkit-mate-authentication-agent-1 \
            /usr/lib/pantheon-polkit-agent
        for agent in $candidate_agents
            if test -n "$agent" -a -f "$agent" -a -x "$agent"
                nohup "$agent" >"$gps_log_dir/polkit-agent.log" 2>&1 &
                disown
                set polkit_started 1
                python3 "$SESSION_CTL" record polkit >/dev/null 2>&1; or true
                log "started polkit agent: $agent"
                break
            end
        end
        if test $polkit_started -eq 0
            log "WARN: no polkit authentication agent binary found on system"
        end
    end
else
    log "polkit agent already active (pid $existing_polkit) - not duplicating"
end

# 2. Start the wallpaper daemon before extracting the initial palette.
set -l awww_pid (python3 "$SESSION_CTL" find awww 2>/dev/null | head -1)
if test -z "$awww_pid"; and command -v awww-daemon >/dev/null 2>&1
    nohup awww-daemon >"$gps_log_dir/awww-daemon.log" 2>&1 &
    disown
    for i in (seq 1 30)
        if awww query >/dev/null 2>&1
            break
        end
        sleep 0.05
    end
    python3 "$SESSION_CTL" record awww >/dev/null 2>&1; or true
end

# 2b. Re-apply the last wallpaper: awww-daemon starts blank, so without this
# every shell restart would leave the background empty until a manual pick.
if test -x "$REPO_DIR/scripts/gps-wallpaper"
    "$REPO_DIR/scripts/gps-wallpaper" restore >/dev/null 2>&1
    log "wallpaper restored via gps-wallpaper"
else
    set -l last_wall_file "$HOME/.config/quickshell/gps-last-wall.txt"
    if test -f "$last_wall_file"
        set last_wall (cat "$last_wall_file")
        if test -f "$last_wall"
            awww img "$last_wall" --transition-type none >/dev/null 2>&1
            log "wallpaper re-applied: $last_wall"
        else
            log "WARN: last wallpaper file missing: $last_wall"
        end
    end
end

# 3. Extract the current wallpaper theme before launching UI surfaces.
"$REPO_DIR/scripts/extract-theme.py" >"$HOME/.config/quickshell/theme.log" 2>&1; or true

# 4. Start clipboard watchers using the GPS privacy-preserving clip-store wrapper.
set -l clip_store "$REPO_DIR/scripts/gps-clip-store"
if command -v wl-paste >/dev/null 2>&1
    set -l clip_text_pid (python3 "$SESSION_CTL" find clip_text 2>/dev/null | head -1)
    if test -z "$clip_text_pid"
        setsid wl-paste --type text --watch "$clip_store" </dev/null >"$gps_log_dir/cliphist-text.log" 2>&1 &
        disown
        python3 "$SESSION_CTL" record clip_text >/dev/null 2>&1; or true
    end
    set -l clip_image_pid (python3 "$SESSION_CTL" find clip_image 2>/dev/null | head -1)
    if test -z "$clip_image_pid"
        setsid wl-paste --type image --watch "$clip_store" </dev/null >"$gps_log_dir/cliphist-image.log" 2>&1 &
        disown
        python3 "$SESSION_CTL" record clip_image >/dev/null 2>&1; or true
    end
end

# 5. Keep this session's GPS island untouched; start it only if absent in this session.
#    GPS Island is the sole top-center island and D-Bus notification owner.
set -l gps_path "$REPO_DIR/island/IslandProduction.qml"
set -l island_pid (python3 "$SESSION_CTL" find island 2>/dev/null | head -1)
set -l island_label "GPS island"
if test -z "$island_pid"
    nohup /usr/bin/quickshell --no-duplicate -p "$gps_path" >"$HOME/.config/quickshell/island.log" 2>&1 &
    disown
    set island_pid (python3 "$SESSION_CTL" wait-role island --timeout 3.0 2>/dev/null | head -1)
end
if test -n "$island_pid"
    python3 "$SESSION_CTL" record island $island_pid >/dev/null 2>&1; or true
    log "$island_label up (pid $island_pid)"
else
    log "ERROR: $island_label is not running"
    if test -f "$HOME/.config/quickshell/island.log"
        set -l err_tail (tail -n 3 "$HOME/.config/quickshell/island.log" 2>/dev/null | string join " | ")
        if test -n "$err_tail"
            log "  island.log: $err_tail"
        end
    end
end

# 6. Launch the QuickShell master shell for this session.
set -l shell_pid (python3 "$SESSION_CTL" find shell 2>/dev/null | head -1)
if test -z "$shell_pid"
    /usr/bin/quickshell --no-duplicate --daemonize --path "$GPS_ROOT/shell.qml"
    if test $status -eq 0
        set shell_pid (python3 "$SESSION_CTL" wait-role shell --timeout 5.0 2>/dev/null | head -1)
    else
        set shell_pid (python3 "$SESSION_CTL" wait-role shell --timeout 0.5 2>/dev/null | head -1)
    end
end
if test -n "$shell_pid"
    python3 "$SESSION_CTL" record shell $shell_pid >/dev/null 2>&1; or true
    log "GPS shell up (pid $shell_pid)"
else
    log "ERROR: GPS shell exited during startup - see $gps_shell_log"
    if test -f "$gps_shell_log"
        set -l err_tail (tail -n 3 "$gps_shell_log" 2>/dev/null | string join " | ")
        if test -n "$err_tail"
            log "  qs-gps.log: $err_tail"
        end
    end
end

# 7. Start the local screen-time tracker (ActivityWatch-compatible awatcher
# bundle) if it is not already running in this session. Server binds 127.0.0.1:5600 only.
set -l awatcher_pid (python3 "$SESSION_CTL" find awatcher 2>/dev/null | head -1)
if test -z "$awatcher_pid"; and test -x "$HOME/.local/opt/awatcher/awatcher"
    nohup "$HOME/.local/opt/awatcher/awatcher" --no-tray >"$gps_log_dir/awatcher.log" 2>&1 &
    disown
    python3 "$SESSION_CTL" record awatcher >/dev/null 2>&1; or true
end

# 8. Start external GPS watchdog in observation mode for this session.
# Starts only after Island and main shell are confirmed ready.
# Explicitly uses --mode observe. Never blocks startup.
if test -n "$island_pid" -a -n "$shell_pid" -a -d "/proc/$island_pid" -a -d "/proc/$shell_pid"
    set -l w_pid (python3 "$SESSION_CTL" find watchdog 2>/dev/null | head -1)
    set -l watchdog_running 0
    if test -n "$w_pid"
        set watchdog_running 1
        log "GPS watchdog already active (pid $w_pid) - not duplicating"
    end
    if test $watchdog_running -eq 0
        set -l target_mode "observe"
        set -l flag_file "$HOME/.config/quickshell/gps-watchdog-auto"
        if test -f "$flag_file"
            set -l flag_content (cat "$flag_file" 2>/dev/null | string trim | string lower)
            if test $status -eq 0
                if test -z "$flag_content" -o "$flag_content" = "auto" -o "$flag_content" = "1" -o "$flag_content" = "true" -o "$flag_content" = "enabled"
                    set target_mode "auto"
                else
                    log "WARN: gps-watchdog-auto contains '$flag_content'; falling back to observe mode"
                end
            else
                log "WARN: gps-watchdog-auto is unreadable; falling back to observe mode"
            end
        end
        if test "$target_mode" = "auto"
            setsid python3 "$REPO_DIR/scripts/gps-watchdog" --mode auto </dev/null >/dev/null 2>&1 &
        else
            setsid python3 "$REPO_DIR/scripts/gps-watchdog" --mode observe </dev/null >/dev/null 2>&1 &
        end
        disown
        python3 "$SESSION_CTL" record watchdog >/dev/null 2>&1; or true
        log "GPS watchdog launched in $target_mode mode"
    end
else
    log "WARN: skipping watchdog startup; Island or main shell is not ready"
end

log "startup pass complete"
