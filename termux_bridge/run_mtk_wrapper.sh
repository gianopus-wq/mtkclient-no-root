#!/data/data/com.termux/files/usr/bin/bash
# Invoked by `termux-usb -r -e "bash <this-script-absolute-path>" "$DEV"`.
#
# IMPORTANT (learned the hard way, see ../3a8fef30-mtk-noroot-termux-handoff.md):
# the `-e <command>` callback is NOT run through a shell - it's exec'd directly
# with the string split on whitespace. That means:
#   - $0 here is reliably this script's own absolute path (we required that
#     when building the command string in run.sh), so dirname "$0" is safe.
#   - The USB file descriptor arrives as $1, not as $TERMUX_USB_FD - we export
#     it ourselves below for mtk.py to read.
set -u

FD="$1"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

export PYTHONPATH="$REPO_ROOT"
export MTK_TERMUX_USB_FD="$FD"
# Uncomment and set if your device needs a non-default interface claimed
# (see mtkclient/config/usb_ids.py for the interface numbers mtkclient
# normally expects per VID/PID - almost never needed for BROM/Preloader):
# export MTK_TERMUX_USB_INTERFACE=0

ARGS=()
if [ -n "${MTK_ARGS_FILE:-}" ] && [ -f "$MTK_ARGS_FILE" ]; then
    while IFS= read -r line; do
        ARGS+=("$line")
    done < "$MTK_ARGS_FILE"
fi

if [ "${#ARGS[@]}" -eq 0 ]; then
    echo "No mtk.py command/args found (MTK_ARGS_FILE missing or empty)."
    echo "Run this through run.sh, not directly."
    exit 1
fi

echo "FD received from termux-usb: $FD"
echo "Running: python3 $REPO_ROOT/mtk.py ${ARGS[*]}"
cd "$REPO_ROOT" || exit 1
exec python3 mtk.py "${ARGS[@]}"
