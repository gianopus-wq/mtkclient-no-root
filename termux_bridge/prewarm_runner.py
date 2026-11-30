#!/usr/bin/env python3
"""
Pre-warmed mtk.py runner for the Termux no-root bridge.

Why this exists: on this MT8163V, BROM/Preloader USB mode only lasts a
few seconds. Cold-starting python3 and importing mtkclient's entire
module tree (crypto, Exploit/*, Hardware/*, DA loaders...) *after* the
device is already detected was eating that whole window before
Port.handshake() ever got to send its first byte - confirmed by it
looping/timing out on real hardware.

This script does all of that heavy importing ONCE, up front, started by
run.sh in the background before the device poll loop even begins. By the
time run.sh's poll loop detects the device and termux-usb hands over a
raw fd, this process is already sitting in accept() with every module
already imported: the fd handoff (via socket.recv_fds - stdlib SCM_RIGHTS,
see https://docs.python.org/3/library/socket.html#socket.recv_fds) and the
connect()/handshake() that follow take milliseconds, not seconds.

Not a request/response server: this process handles exactly one fd
handoff, runs exactly one mtk.py command, then exits - same one-shot
lifecycle a normal `python3 mtk.py ...` invocation would have, just with
the expensive part moved earlier.
"""
import os
import socket
import sys
import tempfile
import time

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO_ROOT)

# The heavy import happens here, BEFORE we ever touch the socket or the
# device - this is the entire point of this script existing.
import mtk  # noqa: E402  (repo-root mtk.py, not a package submodule)

# tempfile.gettempdir() honors $TMPDIR (Termux sets this under its own
# prefix) and falls back sensibly elsewhere - more portable than hardcoding
# Termux's path, and run.sh exports the exact same value via $TMPDIR so
# both sides always agree without duplicating a path here.
SOCK_PATH = os.environ.get(
    "MTK_BRIDGE_SOCK", os.path.join(tempfile.gettempdir(), "mtk_bridge.sock")
)


def main():
    cmd_args = sys.argv[1:]
    if not cmd_args:
        print("Usage: prewarm_runner.py <mtk.py command and args...>", file=sys.stderr)
        return 1

    os.makedirs(os.path.dirname(SOCK_PATH) or ".", exist_ok=True)
    try:
        os.unlink(SOCK_PATH)
    except FileNotFoundError:
        pass

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(SOCK_PATH)
    srv.listen(1)
    # run.sh watches stdout for this exact line to know it can start polling
    # for the device - everything expensive is done by the time this prints.
    print("[prewarm] ready, waiting for USB fd", flush=True)

    conn, _addr = srv.accept()
    try:
        _msg, fds, _flags, _from = socket.recv_fds(conn, 64, 1)
    finally:
        conn.close()
        srv.close()
        try:
            os.unlink(SOCK_PATH)
        except FileNotFoundError:
            pass

    if not fds:
        print("[prewarm] no fd received from relay - aborting", file=sys.stderr)
        return 1

    usb_fd = fds[0]
    os.environ["MTK_TERMUX_USB_FD"] = str(usb_fd)
    # Diagnostic: compare against run.sh's "[timing] device detected at
    # ...ms" / "[timing] requesting permission at ...ms" lines to see how
    # much of BROM's measured ~2.6s window (see measure_brom_window.sh) the
    # popup round trip (render + physical tap) is actually eating.
    print(f"[timing] fd received at {int(time.time() * 1000)}ms", flush=True)
    print(f"[prewarm] got USB fd {usb_fd} - running: mtk.py {' '.join(cmd_args)}", flush=True)

    sys.argv = ["mtk.py"] + cmd_args
    return mtk.main() or 0


if __name__ == "__main__":
    sys.exit(main())
