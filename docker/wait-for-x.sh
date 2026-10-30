#!/bin/sh
# Usage: wait-for-x.sh <command...>  — runs the command once Xvfb is up.
i=0
while [ ! -e /tmp/.X11-unix/X99 ] && [ $i -lt 100 ]; do
    sleep 0.1
    i=$((i + 1))
done
exec "$@"
