#!/usr/bin/env python3
"""
Minimal fd relay: connects to prewarm_runner.py's Unix socket and hands
over the USB file descriptor termux-usb gave us as argv[1].

Deliberately imports almost nothing beyond stdlib socket/os/sys - every
bit of latency here eats directly into the few-second BROM window. Do
not add heavier imports to this file; put them in prewarm_runner.py
instead, where they're paid for before the device is even connected.
"""
import os
import socket
import sys
import tempfile

SOCK_PATH = os.environ.get(
    "MTK_BRIDGE_SOCK", os.path.join(tempfile.gettempdir(), "mtk_bridge.sock")
)


def main():
    if len(sys.argv) < 2:
        print("Usage: fd_relay.py <fd>", file=sys.stderr)
        return 1
    fd = int(sys.argv[1])
    cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    cli.connect(SOCK_PATH)
    socket.send_fds(cli, [b"fd"], [fd])
    cli.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
