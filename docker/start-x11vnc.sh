#!/bin/sh
if [ -f /tmp/vncpass ]; then
    AUTH="-rfbauth /tmp/vncpass"
else
    AUTH="-nopw"
fi
# -localhost: only websockify (noVNC) talks to VNC directly.
exec /opt/docker/wait-for-x.sh x11vnc -display :99 -forever -shared -localhost -rfbport 5900 -quiet $AUTH
