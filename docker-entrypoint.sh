#!/bin/sh
# Start as root only long enough to make mounted volumes (e.g. Railway /data, which is
# mounted root-owned) writable by the app user, then drop privileges for good.
# Already non-root (e.g. a platform that forces a user): just run.
set -eu
APP_UID="${APP_UID:-65532}"
APP_GID="${APP_GID:-65532}"
PY="${PYTHON_BIN:-/usr/local/bin/python3.12}"

if [ "$(id -u)" = "0" ]; then
  for d in /data "${STATE_DIR:-}" "${DATA_DIR:-}" "${OUTPUT_DIR:-}" "${BROWSER_PROFILE_ROOT:-}"; do
    [ -n "$d" ] && [ -d "$d" ] || continue
    # Only walk the tree when the top directory is not already ours (cheap on later boots).
    if [ "$(stat -c %u "$d")" != "$APP_UID" ]; then
      chown -R "$APP_UID:$APP_GID" "$d" || echo "entrypoint: WARN chown $d failed" >&2
    fi
    chmod u+rwx "$d" 2>/dev/null || true
  done
  exec setpriv --reuid="$APP_UID" --regid="$APP_GID" --clear-groups --no-new-privs "$PY" "$@"
fi
exec "$PY" "$@"
