#!/data/data/com.termux/files/usr/bin/bash
# Pure diagnostic - NOT part of the bridge itself. Polls `termux-usb -l`
# as fast as the shell can manage and timestamps every change (device
# appears / disappears / changes path), so we can see objectively how long
# BROM actually stays enumerated instead of guessing from human reaction
# time. Read-only: never requests permission, never touches mtk.py.
#
# Usage: ./termux_bridge/measure_brom_window.sh [seconds_to_run]
# Then: power off the phone, hold the BROM button combo, plug in the
# cable, and keep holding through the whole run.

DURATION="${1:-15}"
START_NS=$(date +%s%N)
LAST=""

echo "Polling termux-usb -l for ${DURATION}s. Plug in / hold BROM buttons now."
echo "elapsed_ms  event"

while :; do
    NOW_NS=$(date +%s%N)
    ELAPSED_MS=$(( (NOW_NS - START_NS) / 1000000 ))
    if [ "$ELAPSED_MS" -ge $((DURATION * 1000)) ]; then
        break
    fi

    # Strip the known-harmless "Unsupported argument type: --el ..." noise
    # line termux-usb prints on stderr every call; keep only its real
    # stdout (the JSON device list).
    CUR="$(termux-usb -l 2>/dev/null | tr -d '[:space:]')"

    if [ "$CUR" != "$LAST" ]; then
        if [ -z "$CUR" ] || [ "$CUR" = "[]" ]; then
            echo "${ELAPSED_MS}  DEVICE GONE (list: ${CUR:-<empty>})"
        else
            echo "${ELAPSED_MS}  DEVICE PRESENT: ${CUR}"
        fi
        LAST="$CUR"
    fi
done

echo "Done. Re-run with a number of seconds as an argument for a longer window."
