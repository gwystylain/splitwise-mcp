#!/bin/sh
set -e

mkdir -p /data/chrome-profile
# Host datasets often start out root-owned; hand them to the app user.
if [ "$(stat -c %u /data)" != "$(id -u app)" ] || [ "$(stat -c %u /data/chrome-profile)" != "$(id -u app)" ]; then
    chown -R app:app /data
fi

# The previous container's Chromium can't still be running; clear its locks.
rm -f /data/chrome-profile/SingletonLock /data/chrome-profile/SingletonSocket /data/chrome-profile/SingletonCookie

rm -f /tmp/vncpass
if [ -n "$VNC_PASSWORD" ]; then
    x11vnc -storepasswd "$VNC_PASSWORD" /tmp/vncpass >/dev/null 2>&1
    chown app:app /tmp/vncpass
    chmod 600 /tmp/vncpass
else
    echo "WARNING: VNC_PASSWORD is not set; the noVNC page (port 6080) is open to anyone who can reach it." >&2
fi

exec /usr/bin/supervisord -c /opt/docker/supervisord.conf
