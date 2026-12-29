#!/bin/sh
# Dedicated process. Does not read settings, secrets, routes or other services.
set -eu
umask 077
access_dir=${NEON_ACCESS_DIR:-/data/opt/jarvisd/neon-access}
port_file=${NEON_PORT_FILE:-/tmp/jarvisd/port}
pid_file=${NEON_PID_FILE:-/tmp/jarvisd/jarvisd.pid}
ready_file=${NEON_READY_FILE:-/tmp/jarvisd/rust.ready}
proc_dir=${NEON_PROC_DIR:-/proc}
lock_dir=${NEON_LOCK_DIR:-/tmp/jarvisd/neon-access.lock}
service_pid_file=${NEON_SERVICE_PID_FILE:-${lock_dir%.lock}.pid}
ssh_bin=${NEON_SSH_BIN:-ssh}
ssh_kit=${NEON_SSH_KIT:-}
core_bin=${NEON_CORE_BIN:-/data/opt/jarvisd/jarvisd}
poll_seconds=${NEON_POLL_SECONDS:-5}
child=
child_stamp=
reaper=
lock_mode=directory
if command -v flock >/dev/null 2>&1; then
    exec 9>"$lock_dir.flock"
    flock -n 9 || exit 1
    lock_mode=flock
else
    if ! mkdir "$lock_dir" 2>/dev/null; then
        owner=$(cat "$lock_dir/pid" 2>/dev/null) || exit 1
        case "$owner" in ''|*[!0-9]*|0|1) exit 1;; esac
        kill -0 "$owner" 2>/dev/null && exit 1
        rm -f "$lock_dir/pid"
        rmdir "$lock_dir" 2>/dev/null || exit 1
        mkdir "$lock_dir" 2>/dev/null || exit 1
    fi
    printf '%s\n' "$$" >"$lock_dir/pid"
fi
printf '%s\n' "$$" >"$service_pid_file"
process_stamp() {
    if [ -r "/proc/$1/stat" ]; then
        awk '{sub(/.*\) /, ""); print $20}' "/proc/$1/stat" 2>/dev/null
    else
        # Development hosts without /proc. The station always uses start ticks above.
        ps -p "$1" -o lstart= 2>/dev/null
    fi
}
kill_owned_child() {
    [ -n "$2" ] && [ "$(process_stamp "$1")" = "$2" ] || return 0
    kill "$1" 2>/dev/null || true
}
cleanup() {
    if [ -n "$reaper" ]; then
        kill "$reaper" 2>/dev/null || true
        wait "$reaper" 2>/dev/null || true
    fi
    if [ -n "$child" ]; then
        kill_owned_child "$child" "$child_stamp"
        wait "$child" 2>/dev/null || true
    fi
    if [ "$(cat "$service_pid_file" 2>/dev/null)" = "$$" ]; then
        rm -f "$service_pid_file"
    fi
    if [ "$lock_mode" = directory ] && [ "$(cat "$lock_dir/pid" 2>/dev/null)" = "$$" ]; then
        rm -f "$lock_dir/pid"
        rmdir "$lock_dir" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 0' HUP INT TERM
pause() {
    sleep "$poll_seconds" 9>&- &
    wait $! || true
}
listener_owned() {
    # BusyBox netstat -p works as root. If unavailable, inspect socket inodes directly.
    if netstat -lntp 2>/dev/null | awk -v port="$candidate" -v owner="$core_pid/" '
        $4 ~ (":" port "$") && $6 == "LISTEN" && index($7, owner) == 1 { found = 1 }
        END { exit !found }'; then
        return 0
    fi
    hex_port=$(printf '%04X' "$candidate")
    for table in "$proc_dir/net/tcp" "$proc_dir/net/tcp6"; do
        [ -r "$table" ] || continue
        inodes=$(awk -v port="$hex_port" '$2 ~ (":" port "$") && $4 == "0A" {print $10}' "$table")
        for inode in $inodes; do
            for fd in "$proc_dir/$core_pid/fd/"*; do
                target=$(readlink "$fd" 2>/dev/null) || continue
                [ "$target" = "socket:[$inode]" ] && return 0
            done
        done
    done
    return 1
}
read_endpoint() {
    candidate=$(cat "$port_file" 2>/dev/null) || return 1
    case "$candidate" in ''|*[!0-9]*|0*) return 1;; esac
    [ "${#candidate}" -le 5 ] && [ "$candidate" -ge 1 ] && [ "$candidate" -le 65535 ] || return 1
    core_pid=$(cat "$pid_file" 2>/dev/null) || return 1
    case "$core_pid" in ''|*[!0-9]*|0|1) return 1;; esac
    kill -0 "$core_pid" 2>/dev/null || return 1
    ready=$(cat "$ready_file" 2>/dev/null) || return 1
    case "$ready" in "$core_pid "?*) ;; *) return 1;; esac
    exe=$(readlink "$proc_dir/$core_pid/exe" 2>/dev/null) || return 1
    [ "$exe" = "$core_bin" ] || [ "$exe" = "$core_bin (deleted)" ] || return 1
    listener_owned || return 1
    printf '%s:%s' "$core_pid" "$candidate"
}
if [ -z "$ssh_kit" ] && [ -x "$access_dir/runtime/lib/ld-musl-aarch64.so.1" ]; then
    ssh_kit=$access_dir/runtime
fi
while :; do
    if ! endpoint=$(read_endpoint 9>&-); then
        pause
        continue
    fi
    port=${endpoint#*:}
    # Explicit loader keeps the portable client's libraries local to this process.
    if [ -n "$ssh_kit" ]; then
        "$ssh_kit/lib/ld-musl-aarch64.so.1" --library-path "$ssh_kit/lib" \
            "$ssh_kit/bin/ssh" -F "$access_dir/ssh_config" -N -T \
            -R "127.0.0.1:18081:127.0.0.1:$port" neon-midi-tunnel 9>&- &
    else
        "$ssh_bin" -F "$access_dir/ssh_config" -N -T \
            -R "127.0.0.1:18081:127.0.0.1:$port" neon-midi-tunnel 9>&- &
    fi
    child=$!
    child_stamp=$(process_stamp "$child") || child_stamp=
    # A SIGKILL cannot run the shell trap. A separate watcher closes this exact
    # child if the wrapper disappears, so an orphan cannot keep forwarding a stale port.
    parent=$$
    parent_stamp=$(process_stamp "$parent") || parent_stamp=
    watched_child=$child
    watched_stamp=$child_stamp
    (
        exec 9>&-
        trap 'exit 0' HUP INT TERM
        while kill -0 "$parent" 2>/dev/null && [ "$(process_stamp "$parent")" = "$parent_stamp" ]; do
            sleep "$poll_seconds" &
            wait $! || true
        done
        kill_owned_child "$watched_child" "$watched_stamp"
    ) &
    reaper=$!
    while kill -0 "$child" 2>/dev/null; do
        pause
        current=$(read_endpoint 9>&-) || current=
        if [ "$current" != "$endpoint" ]; then
            kill_owned_child "$child" "$child_stamp"
            break
        fi
    done
    wait "$child" 2>/dev/null || true
    child=
    kill "$reaper" 2>/dev/null || true
    wait "$reaper" 2>/dev/null || true
    reaper=
    pause
done
