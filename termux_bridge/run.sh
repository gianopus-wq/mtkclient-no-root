#!/data/data/com.termux/files/usr/bin/bash
# No-root Termux bridge entry point for bkerler/mtkclient.
#
# Usage:
#   ./termux_bridge/run.sh printgpt
#   ./termux_bridge/run.sh r boot boot.img
#   ./termux_bridge/run.sh w boot patched_boot.img
#
# Architecture (see README.md "How it works" for the full why): a
# pre-warmed python3 process is started FIRST, in the background, and does
# all of mtkclient's heavy module importing before you even touch the
# phone. Only once it signals readiness do we start polling for the
# device and prompt you to do the physical connect sequence. When
# termux-usb hands over a raw fd, a near-instant relay script passes it
# straight to that already-warm process - so the time between "device
# detected" and "first handshake byte sent" is milliseconds, not the
# several seconds a cold Python start + full import tree would cost,
# which is more than this phone's BROM window stays open for.
set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
WRAPPER="$SCRIPT_DIR/run_mtk_wrapper.sh"
PREWARM_LOG="$(mktemp "${TMPDIR:-/data/data/com.termux/files/usr/tmp}/mtk_prewarm.XXXXXX")"
PREWARM_PID=""

cleanup() {
    if [ -n "$PREWARM_PID" ] && kill -0 "$PREWARM_PID" 2>/dev/null; then
        kill "$PREWARM_PID" 2>/dev/null
    fi
    rm -f "$PREWARM_LOG"
}
trap cleanup EXIT INT TERM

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

echo "=============================================================="
echo " mtkclient no-root Termux bridge"
echo "=============================================================="
echo "Command to run once the device is detected: mtk.py $*"
echo
echo "Pre-warming Python (importing mtkclient) before touching the phone..."

python3 "$SCRIPT_DIR/prewarm_runner.py" "$@" > "$PREWARM_LOG" 2>&1 &
PREWARM_PID=$!

READY_TIMEOUT="${MTK_BRIDGE_PREWARM_TIMEOUT:-30}"
elapsed=0
ready=0
while [ "$elapsed" -lt "$READY_TIMEOUT" ]; do
    if grep -q "\[prewarm\] ready" "$PREWARM_LOG" 2>/dev/null; then
        ready=1
        break
    fi
    if ! kill -0 "$PREWARM_PID" 2>/dev/null; then
        echo "Pre-warm process exited early - something failed during import/setup:"
        cat "$PREWARM_LOG"
        exit 1
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done

if [ "$ready" -ne 1 ]; then
    echo "Pre-warm process never signaled ready within ${READY_TIMEOUT}s. Output so far:"
    cat "$PREWARM_LOG"
    exit 1
fi

echo "Ready. Now, in this order:"
echo "  1. Power OFF the target phone completely."
echo "  2. Hold BOTH volume-up and volume-down."
echo "  3. Connect the USB cable while still holding them."
echo "  4. Keep holding for a couple seconds after connecting."
echo "  (OTG adapter, if needed, goes on THIS phone, not the target.)"
echo
echo "Polling for the device (timeout ${MTK_BRIDGE_TIMEOUT:-25}s)..."

TIMEOUT_SECONDS="${MTK_BRIDGE_TIMEOUT:-25}"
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
# "bash" and an absolute path with no spaces in it. The relay this invokes
# is intentionally tiny (see run_mtk_wrapper.sh) - all the real work was
# already done by the pre-warmed process above.
termux-usb -r -e "bash $WRAPPER" "$DEV"

# The pre-warmed process receives the fd via the relay and runs the actual
# mtk.py command from here - wait for it and surface its output/exit code.
wait "$PREWARM_PID"
RC=$?
cat "$PREWARM_LOG"
exit "$RC"
