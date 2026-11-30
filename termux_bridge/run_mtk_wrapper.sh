#!/data/data/com.termux/files/usr/bin/bash
# Invoked by `termux-usb -r -e "bash <this-script-absolute-path>" "$DEV"`.
#
# This is deliberately as close to a no-op as possible: it does NOT run
# mtk.py (that already happened - prewarm_runner.py has been sitting warm
# and waiting since before the device was even connected, see run.sh and
# prewarm_runner.py). All this does is hand the USB fd across to that
# already-running process, as fast as possible, since every bit of
# latency here eats into the BROM mode's few-second window.
#
# IMPORTANT (learned the hard way, see ../3a8fef30-mtk-noroot-termux-handoff.md):
# the `-e <command>` callback is NOT run through a shell - it's exec'd
# directly with the string split on whitespace. That means $0 here is
# reliably this script's own absolute path (required when run.sh built the
# command string), so dirname "$0" is safe; and the fd arrives as $1, not
# as $TERMUX_USB_FD.
set -u

FD="$1"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$SCRIPT_DIR/fd_relay.py" "$FD"
