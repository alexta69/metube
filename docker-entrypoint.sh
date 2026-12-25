#!/bin/sh

PUID="${UID:-$PUID}"
PGID="${GID:-$PGID}"
AUDIO_DOWNLOAD_DIR="${AUDIO_DOWNLOAD_DIR:-$DOWNLOAD_DIR}"

echo "Setting umask to ${UMASK}"
umask ${UMASK}
echo "Creating download directory (${DOWNLOAD_DIR}), audio download directory (${AUDIO_DOWNLOAD_DIR}), state directory (${STATE_DIR}), and temp dir (${TEMP_DIR})"
mkdir -p "${DOWNLOAD_DIR}" "${AUDIO_DOWNLOAD_DIR}" "${STATE_DIR}" "${TEMP_DIR}"

do_upgrade() {
    echo "Upgrading yt-dlp to nightly channel..."
    if ! python3 -m pip --version >/dev/null 2>&1; then
        echo "pip not found; attempting ensurepip"
        python3 -m ensurepip --upgrade >/dev/null 2>&1 || true
    fi
    if ! python3 -m pip install -U --pre "yt-dlp[default,curl-cffi,deno]"; then
        echo "Warning: yt-dlp nightly upgrade failed; continuing with existing installation"
        return 1
    fi
    echo "yt-dlp nightly upgrade complete"
    return 0
}

# Run MeTube, and again after each yt-dlp update it asks for (exit 42).
#
# A signal to stop is passed on to MeTube, once: tini signals this script
# only, not its process group (see the Dockerfile), so MeTube hears of a stop
# from here and from nowhere else. The script then ends with MeTube's own
# exit status, so a container that stopped cleanly says so.
run_supervised() {
    while true; do
        "$@" &
        child_pid=$!
        trap 'kill -TERM "$child_pid" 2>/dev/null' TERM INT
        wait "$child_pid"
        exit_code=$?
        # A trapped signal ends the wait at once, with MeTube still shutting
        # down: wait until it is gone, and take its status, not the signal's.
        while kill -0 "$child_pid" 2>/dev/null; do
            wait "$child_pid"
            exit_code=$?
        done
        trap - TERM INT
        if [ "$exit_code" -eq 42 ]; then
            echo "MeTube requested yt-dlp update restart (exit 42)"
            do_upgrade || true
            continue
        fi
        return "$exit_code"
    done
}

# chown -R each of the given directories, once. By default three of the four
# are the same directory and the fourth is inside it; given to one chown -R as
# they are, the whole library was walked three times at every start.
chown_dirs() {
    owner=$1
    shift
    position=0
    for dir in "$@"; do
        position=$((position + 1))
        covered=false
        other_position=0
        for other in "$@"; do
            other_position=$((other_position + 1))
            # Named earlier in the list, or inside another of the directories.
            if [ "$other_position" -lt "$position" ] && [ "$other" = "$dir" ]; then
                covered=true
            fi
            case "$dir" in
                "$other"/*) covered=true ;;
            esac
        done
        if [ "$covered" = false ]; then
            chown -R "$owner" "$dir"
        fi
    done
}

nightly_enabled() {
    [ -n "${YTDL_NIGHTLY_UPDATE_TIME}" ]
}

disable_nightly_for_non_root() {
    if nightly_enabled; then
        echo "YTDL_NIGHTLY_UPDATE_TIME is set but this container runs as a non-root user; nightly yt-dlp updates are not supported. Ignoring YTDL_NIGHTLY_UPDATE_TIME."
        unset YTDL_NIGHTLY_UPDATE_TIME
    fi
}

if [ $(id -u) -eq 0 ] && [ $(id -g) -eq 0 ]; then
    if [ "${PUID}" -eq 0 ]; then
        echo "Warning: it is not recommended to run as root user, please check your setting of the PUID/PGID (or legacy UID/GID) environment variables"
    fi
    if [ "${CHOWN_DIRS:-true}" != "false" ]; then
        echo "Changing ownership of download and state directories to ${PUID}:${PGID}"
        # Not /app: it holds MeTube's code and this script, which runs as root.
        # Owned by the user MeTube runs as, anything able to write a file as
        # that user could have root run its code. MeTube only reads it.
        chown_dirs "${PUID}":"${PGID}" "${DOWNLOAD_DIR}" "${AUDIO_DOWNLOAD_DIR}" "${STATE_DIR}" "${TEMP_DIR}"
    fi
    if nightly_enabled; then
        echo "YTDL_NIGHTLY_UPDATE_TIME is set to ${YTDL_NIGHTLY_UPDATE_TIME}; upgrading yt-dlp on startup"
        do_upgrade || true
    fi
    echo "Starting BgUtils POT Provider"
    gosu "${PUID}":"${PGID}" bgutil-pot server >/tmp/bgutil-pot.log 2>&1 &
    echo "Running MeTube as user ${PUID}:${PGID}"
    run_supervised gosu "${PUID}":"${PGID}" python3 app/main.py
    exit $?
else
    echo "User set by docker; running MeTube as $(id -u):$(id -g)"
    disable_nightly_for_non_root
    echo "Starting BgUtils POT Provider"
    bgutil-pot server >/tmp/bgutil-pot.log 2>&1 &
    run_supervised python3 app/main.py
    exit $?
fi
