#!/bin/sh
# --no-sandbox: Chromium's sandbox needs privileges a default container lacks.
# --test-type hides the resulting "unsupported flag" infobar.
# DisableLoadExtensionCommandLineSwitch: keeps --load-extension working on
# newer Chromium builds.
# The backgrounding flags keep the Splitwise tab responsive while nobody is
# looking at it.
exec /opt/docker/wait-for-x.sh chromium \
    --no-sandbox \
    --test-type \
    --disable-dev-shm-usage \
    --disable-gpu \
    --no-first-run \
    --no-default-browser-check \
    --password-store=basic \
    --hide-crash-restore-bubble \
    --disable-background-timer-throttling \
    --disable-renderer-backgrounding \
    --disable-backgrounding-occluded-windows \
    --disable-features=DisableLoadExtensionCommandLineSwitch,Translate \
    --user-data-dir=/data/chrome-profile \
    --load-extension=/opt/splitwise-bridge \
    --window-position=0,0 \
    --window-size=1280,900 \
    https://secure.splitwise.com/
