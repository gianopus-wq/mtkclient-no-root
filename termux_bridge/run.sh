#!/data/data/com.termux/files/usr/bin/bash
# No-root Termux bridge entry point for bkerler/mtkclient.
#
# Usage:
#   ./termux_bridge/run.sh printgpt
#   ./termux_bridge/run.sh r boot boot.img
#   ./termux_bridge/run.sh w boot patched_boot.img
#
# Run this FIRST, then do the physical connect sequence (see README.md) -
# BROM/Preloader mode only lasts a few seconds, so the poll loop below must
# already be running before you plug the cable in, not started after.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/run_mtk_wrapper.sh"

if [ "$#" -lt 1 ]; then
    echo "Usage: $0 <mtk.py command and args...>"
    echo "Examples:"
    echo "  $0 printgpt"
    echo "  $0 r boot boot.img"
    exit 1
fi

if ! command -v termux-usb >/dev/null 2>&1; then
    echo "termux-usb not found. Install Termux:API (the app) and the Termux:API"
    echo "package: pkg install termux-api"
    exit 1
fi

ARGS_FILE="$(mktemp "${TMPDIR:-/data/data/com.termux/files/usr/tmp}/mtk_args.XXXXXX")"
trap 'rm -f "$ARGS_FILE"' EXIT
printf '%s\n' "$@" > "$ARGS_FILE"
export MTK_ARGS_FILE="$ARGS_FILE"

TIMEOUT_SECONDS="${MTK_BRIDGE_TIMEOUT:-25}"

echo "=============================================================="
echo " mtkclient no-root Termux bridge"
echo "=============================================================="
echo "Command to run once the device is detected: mtk.py $*"
echo
echo "Now, in this order:"
echo "  1. Power OFF the target phone completely."
echo "  2. Hold BOTH volume-up and volume-down."
echo "  3. Connect the USB cable while still holding them."
echo "  4. Keep holding for a couple seconds after connecting."
echo "  (OTG adapter, if needed, goes on THIS phone, not the target.)"
echo
echo "Polling for the device (timeout ${TIMEOUT_SECONDS}s)..."

elapsed=0
DEV=""
while [ "$elapsed" -lt "$TIMEOUT_SECONDS" ]; do
    # termux-usb -l prints a JSON-ish array, e.g. ["/dev/bus/usb/002/032"].
    # Strip brackets/quotes and take the first entry if several are listed.
    RAW="$(termux-usb -l 2>/dev/null)"
    CANDIDATE="$(printf '%s' "$RAW" | tr -d '[]"' | cut -d',' -f1)"
    if [ -n "$CANDIDATE" ]; then
        DEV="$CANDIDATE"
        break
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done

if [ -z "$DEV" ]; then
    echo
    echo "Timed out waiting for a device."
    echo "The BROM/Preloader window only lasts a few seconds - if the popup"
    echo "didn't appear in time, just re-run this script and try the connect"
    echo "sequence again; nothing here needs to be reset between attempts."
    exit 1
fi

echo "Device detected at: $DEV"
echo "A permission popup should appear now - approve it within ~3 seconds."
# Device path goes LAST, after -e <command>. The command string is split on
# whitespace (not shell-interpreted), so it must be exactly two words:
# "bash" and an absolute path with no spaces in it.
termux-usb -r -e "bash $WRAPPER" "$DEV"
