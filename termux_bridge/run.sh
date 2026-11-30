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
RELAY="$SCRIPT_DIR/fd_relay.py"
PREWARM_LOG="$(mktemp "${TMPDIR:-/data/data/com.termux/files/usr/tmp}/mtk_prewarm.XXXXXX")"
PREWARM_PID=""
TERMUX_USB_PID=""

# Runs on every exit path (normal, early failure, or Ctrl+C/kill): kills
# anything still running, ALWAYS shows whatever prewarm_runner.py/mtk.py
# printed before cleaning up (a prior version of this script could delete
# the log before showing it on Ctrl+C, and didn't actually stop the script
# afterward - fixed here by explicitly re-exiting after cleanup).
cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    if [ -n "$TERMUX_USB_PID" ] && kill -0 "$TERMUX_USB_PID" 2>/dev/null; then
        kill "$TERMUX_USB_PID" 2>/dev/null
    fi
    if [ -n "$PREWARM_PID" ] && kill -0 "$PREWARM_PID" 2>/dev/null; then
        kill "$PREWARM_PID" 2>/dev/null
    fi
    if [ -f "$PREWARM_LOG" ] && [ -s "$PREWARM_LOG" ]; then
        echo
        echo "----- prewarm/mtk.py output -----"
        cat "$PREWARM_LOG"
    fi
    rm -f "$PREWARM_LOG"
    exit "$rc"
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

PYTHON3="$(command -v python3 || true)"
if [ -z "$PYTHON3" ]; then
    echo "python3 not found on PATH."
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
        echo "Pre-warm process exited early - see output below for why."
        exit 1
    fi
    sleep 1
    elapsed=$((elapsed + 1))
done

if [ "$ready" -ne 1 ]; then
    echo "Pre-warm process never signaled ready within ${READY_TIMEOUT}s."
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

# The detect -> request handoff below is a loop, not a single shot: this
# device's BROM window has been observed dropping out again within a
# fraction of a second of being detected (termux-usb -r -e then fails with
# "No such device."), likely because the volume buttons were released
# shortly after connecting rather than held continuously - MTK chips
# commonly resume booting the instant the button combo is released, which
# drops them off USB almost immediately. Keep holding both volume buttons
# the whole time this is polling/requesting, not just briefly after
# connecting. The loop also protects against a genuine one-off flicker:
# one failed request doesn't end the whole attempt, as long as the overall
# timeout budget below hasn't elapsed.
DEADLINE=$(( $(date +%s) + "${MTK_BRIDGE_TIMEOUT:-25}" ))
POPUP_TIMEOUT="${MTK_BRIDGE_POPUP_TIMEOUT:-15}"
echo "Polling for the device (timeout ${MTK_BRIDGE_TIMEOUT:-25}s)..."

GOT_FD=0
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
    # termux-usb -l prints a JSON-ish array, e.g. ["/dev/bus/usb/002/032"].
    # Strip brackets/quotes and take the first entry if several are listed.
    # Deliberately no sleep in this inner loop - every bit of delay here is
    # delay between the device appearing and us requesting it.
    RAW="$(termux-usb -l 2>/dev/null)"
    DEV="$(printf '%s' "$RAW" | tr -d '[]"' | cut -d',' -f1)"
    if [ -z "$DEV" ]; then
        continue
    fi

    echo "[timing] device detected at $(( $(date +%s%N) / 1000000 ))ms: $DEV"
    echo "Device detected at: $DEV - requesting permission now..."
    # Device path goes LAST, after -e <command>. The command string is split
    # on whitespace (not shell-interpreted, no $VARs), so it must be exactly
    # two words: an absolute python3 path and an absolute script path, both
    # with no spaces in them. termux-usb appends the granted fd as one more
    # argument when it actually execs this, which is exactly what
    # fd_relay.py expects as argv[1] - so this calls fd_relay.py DIRECTLY,
    # no intermediate shell wrapper (one less process fork+exec in the
    # critical window between the popup being approved and the fd arriving;
    # every bit of latency here eats into however long BROM mode stays up).
    # fd_relay.py itself is intentionally tiny - all the real work was
    # already done by the pre-warmed process above.
    #
    # Run it with our own watchdog timeout rather than waiting on it
    # forever: some Termux:API builds never return from this call if the
    # permission popup auto-dismisses instead of being explicitly
    # approved/denied.
    echo "[timing] requesting permission at $(( $(date +%s%N) / 1000000 ))ms"
    termux-usb -r -e "$PYTHON3 $RELAY" "$DEV" &
    TERMUX_USB_PID=$!

    watch_elapsed=0
    while kill -0 "$TERMUX_USB_PID" 2>/dev/null; do
        if [ "$watch_elapsed" -ge "$POPUP_TIMEOUT" ]; then
            echo "termux-usb hasn't returned after ${POPUP_TIMEOUT}s - killing it and retrying."
            kill "$TERMUX_USB_PID" 2>/dev/null
            break
        fi
        sleep 1
        watch_elapsed=$((watch_elapsed + 1))
    done
    wait "$TERMUX_USB_PID" 2>/dev/null
    RC=$?
    TERMUX_USB_PID=""

    if [ "$RC" -eq 0 ]; then
        GOT_FD=1
        break
    fi
    echo "termux-usb -r -e failed (exit $RC) - device likely dropped out of BROM"
    echo "mode already. Keep holding both volume buttons - retrying..."
done

if [ "$GOT_FD" -ne 1 ]; then
    echo
    echo "Gave up after ${MTK_BRIDGE_TIMEOUT:-25}s without a successful handoff."
    echo "Keep both volume buttons held continuously (not just briefly after"
    echo "connecting) through the whole poll/request cycle, then re-run this script."
    exit 1
fi

# The pre-warmed process receives the fd via the relay and runs the actual
# mtk.py command from here - wait for it; cleanup() above shows its output.
wait "$PREWARM_PID"
exit $?
