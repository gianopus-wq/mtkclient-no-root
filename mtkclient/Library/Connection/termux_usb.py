#!/usr/bin/python3
# -*- coding: utf-8 -*-
# (c) 2026 - No-root Android/Termux USB backend for mtkclient
# Licensed under GPLv3 License, matching the rest of mtkclient.
"""
TermuxUsbClass - a USB backend that talks to libusb via ctypes using an
ALREADY-OPEN file descriptor, instead of opening the device itself.

Why this file exists
---------------------
mtkclient's normal backend (Connection/usblib.py, class UsbClass) opens the
MTK device itself: it calls pyusb's usb.core.find(), which under the hood
calls libusb_open() on a device libusb discovered by walking /dev/bus/usb.
That walk, and the open() call itself, need either root or a udev rule - both
unavailable in an unrooted Termux session.

Android instead grants raw USB access through Termux:API's `termux-usb`
helper: the user approves a system permission popup, and `termux-usb` then
hands our process a raw, already-open file descriptor for the exact device
node (see termux_bridge/README.md for the full flow and its timing quirks).

The one libusb API built to consume a fd like that, instead of opening the
device itself, is `libusb_wrap_sys_device()` (added in libusb 1.0.23, 2019;
Termux's `libusb` package is comfortably newer). pyusb does not expose this
call anywhere in its Python API - it's a raw libusb entry point - so this
backend talks to libusb directly via ctypes instead of going through pyusb
at all. That also means this file depends on nothing but a system libusb
.so: no pyusb required when running in Termux.

The call sequence below (libusb_wrap_sys_device -> get the device's config
descriptor -> claim an interface -> bulk/control transfers) was checked,
struct-field-by-struct-field, against a real libusb-1.0.so.0 (1.0.27) in a
throwaway ctypes smoke test during development: libusb_init, libusb_get_version
and libusb_wrap_sys_device(ctx, bad_fd) all returned clean, correctly-typed
results with no crash. What could NOT be exercised there is the actual
device path (claim_interface / bulk_transfer against a real wrapped MTK
device), because no MTK device and no Termux runtime exist in that
environment. Treat the descriptor-walking and transfer logic as reviewed
and structurally sound, not as field-tested - the first real test is the
`printgpt` read-only command on your actual device, same as the upstream
Port.py comment at the end of this file recommends.
"""
import ctypes
import ctypes.util
import logging
import os
import time

from mtkclient.Library.Connection.devicehandler import DeviceClass

# ---------------------------------------------------------------------------
# libusb error codes we check for explicitly (full list in libusb.h)
# ---------------------------------------------------------------------------
LIBUSB_SUCCESS = 0
LIBUSB_ERROR_TIMEOUT = -7
LIBUSB_ERROR_NO_DEVICE = -4
LIBUSB_ERROR_NOT_SUPPORTED = -12

# enum libusb_option (libusb.h). NO_DEVICE_DISCOVERY tells libusb's Linux
# backend not to probe /dev/bus/usb / udev for the device list at init time.
# On Android that probing fails outright (Termux has no permission for it)
# even though libusb_wrap_sys_device() never needs it - we already have the
# one fd we care about, handed to us directly by termux-usb. Without this,
# libusb_init() itself fails with LIBUSB_ERROR_IO before we ever get to
# wrap_sys_device. This is libusb's own documented fix for exactly this
# situation (see libusb.h's comment on LIBUSB_OPTION_NO_DEVICE_DISCOVERY and
# its "Android" usage note); confirmed via real on-device testing that
# libusb_init() fails here without it.
LIBUSB_OPTION_NO_DEVICE_DISCOVERY = 2

LIBUSB_ENDPOINT_IN = 0x80
LIBUSB_ENDPOINT_OUT = 0x00
LIBUSB_TRANSFER_TYPE_MASK = 0x03
LIBUSB_TRANSFER_TYPE_BULK = 0x02


# ---------------------------------------------------------------------------
# ctypes struct mirrors of the relevant bits of <libusb-1.0/libusb.h>.
# Only the fields we actually read are filled in with their real type;
# layout-sensitive fields that come before something we need are still
# declared (so offsets line up), even if we never touch them.
# ---------------------------------------------------------------------------
class LibusbEndpointDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bEndpointAddress", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("wMaxPacketSize", ctypes.c_uint16),
        ("bInterval", ctypes.c_uint8),
        ("bRefresh", ctypes.c_uint8),
        ("bSynchAddress", ctypes.c_uint8),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class LibusbInterfaceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bInterfaceNumber", ctypes.c_uint8),
        ("bAlternateSetting", ctypes.c_uint8),
        ("bNumEndpoints", ctypes.c_uint8),
        ("bInterfaceClass", ctypes.c_uint8),
        ("bInterfaceSubClass", ctypes.c_uint8),
        ("bInterfaceProtocol", ctypes.c_uint8),
        ("iInterface", ctypes.c_uint8),
        ("endpoint", ctypes.POINTER(LibusbEndpointDescriptor)),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class LibusbInterface(ctypes.Structure):
    _fields_ = [
        ("altsetting", ctypes.POINTER(LibusbInterfaceDescriptor)),
        ("num_altsetting", ctypes.c_int),
    ]


class LibusbConfigDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("wTotalLength", ctypes.c_uint16),
        ("bNumInterfaces", ctypes.c_uint8),
        ("bConfigurationValue", ctypes.c_uint8),
        ("iConfiguration", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("MaxPower", ctypes.c_uint8),
        ("interface", ctypes.POINTER(LibusbInterface)),
        ("extra", ctypes.c_void_p),
        ("extra_length", ctypes.c_int),
    ]


class LibusbDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


def _load_libusb():
    """
    Locate libusb-1.0 on either a normal Linux box or inside Termux.
    Termux installs it at $PREFIX/lib/libusb-1.0.so (PREFIX defaults to
    /data/data/com.termux/files/usr).
    """
    candidates = []
    found = ctypes.util.find_library("usb-1.0")
    if found:
        candidates.append(found)
    prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
    candidates += [
        os.path.join(prefix, "lib", "libusb-1.0.so"),
        os.path.join(prefix, "lib", "libusb-1.0.so.0"),
        "libusb-1.0.so.0",
        "libusb-1.0.so",
    ]
    last_err = None
    for name in candidates:
        try:
            return ctypes.CDLL(name)
        except OSError as err:
            last_err = err
            continue
    raise OSError(
        "Could not load libusb-1.0. In Termux, install it with: "
        "pkg install libusb"
    ) from last_err


class LibusbError(Exception):
    def __init__(self, rc, where):
        self.rc = rc
        try:
            msg = _LIB.libusb_strerror(rc).decode(errors="replace")
        except Exception:
            msg = f"error {rc}"
        super().__init__(f"{where}: {msg} ({rc})")


_LIB = _load_libusb()

# --- function prototypes we actually call ---
_LIB.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
_LIB.libusb_init.restype = ctypes.c_int

_LIB.libusb_exit.argtypes = [ctypes.c_void_p]
_LIB.libusb_exit.restype = None

# libusb_set_option is technically variadic (some options take an extra
# arg), but NO_DEVICE_DISCOVERY takes none - this is the same ctypes
# calling convention Connection/usblib.py already uses elsewhere in this
# codebase for a different libusb_set_option call (Windows UsbDk), so it's
# a precedented pattern here, not a new risk.
_LIB.libusb_set_option.argtypes = [ctypes.c_void_p, ctypes.c_int]
_LIB.libusb_set_option.restype = ctypes.c_int

_LIB.libusb_wrap_sys_device.argtypes = [
    ctypes.c_void_p, ctypes.c_ssize_t, ctypes.POINTER(ctypes.c_void_p)
]
_LIB.libusb_wrap_sys_device.restype = ctypes.c_int

_LIB.libusb_get_device.argtypes = [ctypes.c_void_p]
_LIB.libusb_get_device.restype = ctypes.c_void_p

_LIB.libusb_get_device_descriptor.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(LibusbDeviceDescriptor)
]
_LIB.libusb_get_device_descriptor.restype = ctypes.c_int

_LIB.libusb_get_active_config_descriptor.argtypes = [
    ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(LibusbConfigDescriptor))
]
_LIB.libusb_get_active_config_descriptor.restype = ctypes.c_int

_LIB.libusb_free_config_descriptor.argtypes = [ctypes.POINTER(LibusbConfigDescriptor)]
_LIB.libusb_free_config_descriptor.restype = None

_LIB.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
_LIB.libusb_claim_interface.restype = ctypes.c_int

_LIB.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
_LIB.libusb_release_interface.restype = ctypes.c_int

_LIB.libusb_set_auto_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
_LIB.libusb_set_auto_detach_kernel_driver.restype = ctypes.c_int

_LIB.libusb_bulk_transfer.argtypes = [
    ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_void_p,
    ctypes.c_int, ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
]
_LIB.libusb_bulk_transfer.restype = ctypes.c_int

_LIB.libusb_control_transfer.argtypes = [
    ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8,
    ctypes.c_uint16, ctypes.c_uint16, ctypes.c_void_p,
    ctypes.c_uint16, ctypes.c_uint,
]
_LIB.libusb_control_transfer.restype = ctypes.c_int

_LIB.libusb_close.argtypes = [ctypes.c_void_p]
_LIB.libusb_close.restype = None

_LIB.libusb_strerror.argtypes = [ctypes.c_int]
_LIB.libusb_strerror.restype = ctypes.c_char_p


class _Endpoint:
    """
    Small shim so Port.py's direct use of `self.cdc.EP_OUT.write` /
    `self.cdc.EP_IN.read` (see run_handshake / run_serial_handshake in
    Library/Port.py) keeps working unmodified against this backend, just
    like it does against pyusb's Endpoint objects in usblib.py.
    """

    def __init__(self, backend: "TermuxUsbClass", address: int, w_max_packet_size: int):
        self._backend = backend
        self.bEndpointAddress = address
        self.wMaxPacketSize = w_max_packet_size

    def write(self, data, timeout=None):
        return self._backend._bulk_write(self.bEndpointAddress, data, timeout)

    def read(self, length, timeout=None):
        return self._backend._bulk_read(self.bEndpointAddress, length, timeout)


class TermuxUsbClass(DeviceClass):
    """
    Drop-in replacement for Connection.usblib.UsbClass, usable wherever
    Port.py does `self.cdc = UsbClass(...)`, except it is constructed with
    an already-open fd (from `termux-usb`) rather than discovering the
    device itself.

    Usage (see mtkclient/Library/Port.py's TERMUX_USB_FD branch):
        cdc = TermuxUsbClass(fd=int(os.environ["MTK_TERMUX_USB_FD"]),
                              loglevel=loglevel, interface=portconfig_interface)
        cdc.connected = cdc.connect()
    """

    def __init__(self, fd: int, loglevel=logging.INFO, interface: int = None,
                 portconfig=None, devclass=-1):
        super().__init__(loglevel=loglevel, portconfig=portconfig, devclass=devclass)
        self.fd = fd
        self.forced_interface = interface
        self.ctx = ctypes.c_void_p()
        self.handle = ctypes.c_void_p()
        self.interface = -1
        self.EP_IN = None
        self.EP_OUT = None
        self.fast = False
        self.buffer = bytearray(1048576)
        self._ctx_inited = False
        # Separate from self.connected (inherited from DeviceClass, and used
        # by Port.py as the per-handshake-round bookkeeping flag): this
        # tracks whether libusb_wrap_sys_device + claim_interface has ever
        # actually succeeded on our one and only fd. See connect()/close()
        # below for why the two must not be conflated.
        self._wrapped = False

    def set_fast_mode(self, enabled):
        self.fast = bool(enabled)

    def flush(self):
        return

    # -- connection lifecycle -------------------------------------------------
    #
    # Why self._wrapped and self.connected are kept separate (read this before
    # touching connect()/close()): unlike the real UsbClass (pyusb/root),
    # which can freely re-open /dev/bus/usb/BBB/DDD as many times as it
    # likes, we only ever get ONE fd for the whole script run - termux-usb's
    # permission grant is a one-shot handoff, and there is no mechanism here
    # to ask it for a second fd mid-process.
    #
    # mtkclient's own retry logic treats "connected" as a per-handshake-round
    # flag, not "do we still hold a valid USB handle": Port.wait_for_device()
    # calls self.cdc.connect() again every time it starts a new handshake
    # phase, and - this is the part that actually bit us on real hardware -
    # mtk_preloader.py's init() calls self.mtk.port.close() DIRECTLY (not
    # through connect()) every time a handshake attempt fails, as part of its
    # own "ask the user to reconnect" retry loop:
    #     while not res and tries < 1000:
    #         res = self.mtk.port.handshake(maxtries=maxtries)
    #         if not res:
    #             self.mtk.port.close()   # <-- reaches TermuxUsbClass.close()
    #             tries += 1
    # On the real backend that close()+reconnect is harmless: the OS device
    # node persists and pyusb/libusb can just reopen it by vid/pid. For us it
    # is fatal if close() actually tears down the libusb handle:
    # libusb_wrap_sys_device() hands libusb ownership of the fd, and
    # libusb_close() on that handle closes the underlying OS descriptor along
    # with it - permanently. There is no second fd to fall back on, so once
    # that happens every later connect() attempt fails with "fd not
    # valid/claimable" forever, which looks exactly like the device vanishing
    # but is actually us destroying our only handle on command.
    #
    # The fix: self._wrapped tracks the ACTUAL one-time libusb resource (did
    # wrap_sys_device + claim_interface ever succeed) and is never reset once
    # True. self.connected stays Port.py's per-round bookkeeping flag, free
    # to flip False/True on every handshake attempt exactly as upstream
    # expects, WITHOUT touching the underlying handle:
    #   - connect(): if already _wrapped, just set connected=True and return
    #     - no re-wrap, ever, after the first success.
    #   - close(): never calls into libusb at all; just sets connected=False
    #     so Port.py's retry/loop bookkeeping behaves normally. The handle
    #     stays claimed and alive until the whole script process exits
    #     (normal OS/process teardown releases it then, same as it would for
    #     any other open fd).
    # If the device really has physically disappeared, that surfaces as an
    # ordinary I/O error on the next bulk/control transfer, which mtkclient's
    # handshake/retry loops already handle - same as a transfer failing
    # mid-stream on any other backend.
    def connect(self, ep_in=-1, ep_out=-1):
        if self._wrapped:
            self.connected = True
            return True

        # Must be set BEFORE libusb_init(), on a NULL context, to apply as
        # the default for the context init() is about to create - this is
        # libusb's own documented Android usage pattern (see the constant's
        # definition above for why). Calling it with our own ctx afterward
        # would be too late: the Linux backend's device-discovery probing
        # (what fails on Android) happens as part of init itself.
        rc = _LIB.libusb_set_option(None, LIBUSB_OPTION_NO_DEVICE_DISCOVERY)
        if rc != LIBUSB_SUCCESS:
            self.warning(
                f"libusb_set_option(NO_DEVICE_DISCOVERY) failed ({rc}) - "
                "continuing anyway, but libusb_init may now fail on Android."
            )

        rc = _LIB.libusb_init(ctypes.byref(self.ctx))
        if rc != LIBUSB_SUCCESS:
            raise LibusbError(rc, "libusb_init")
        self._ctx_inited = True

        # Real-device testing showed wrap_sys_device sometimes failing on the
        # very first attempt even though termux-usb delivered a genuine fd
        # (popup approved, fd received) - possibly the kernel/USB stack not
        # having fully finished settling the device at the exact instant we
        # try to claim it. A handful of quick retries on the SAME fd and the
        # SAME already-initialized context (no need to reinit libusb for
        # this - only the wrap call itself is retried) costs almost nothing
        # if the fd is genuinely dead, and might bridge a brief settling-time
        # race if it isn't. This is NOT a substitute for a fresh fd - if the
        # device has truly disappeared, every one of these will fail exactly
        # like the first, and connect() returns False as before.
        rc = LIBUSB_SUCCESS - 1  # any non-zero sentinel to enter the loop
        # Widened from 5x200ms (1s total) after real-device testing showed
        # even that was sometimes not enough margin - this device's BROM USB
        # window is evidently tighter/more variable than first assumed.
        # 25x200ms = 5s total still costs nothing if the fd is genuinely
        # dead (every attempt just fails fast and we move on), and gives a
        # real settling-time race much more room to resolve itself.
        wrap_attempts = 25
        for attempt in range(wrap_attempts):
            rc = _LIB.libusb_wrap_sys_device(self.ctx, ctypes.c_ssize_t(self.fd), ctypes.byref(self.handle))
            if rc == LIBUSB_SUCCESS:
                if attempt > 0:
                    self.info(f"libusb_wrap_sys_device succeeded on retry {attempt + 1}/{wrap_attempts}")
                break
            self.debug(
                f"libusb_wrap_sys_device attempt {attempt + 1}/{wrap_attempts} failed: "
                f"rc={rc} ({_LIB.libusb_strerror(rc).decode(errors='replace')})"
            )
            if attempt < wrap_attempts - 1:
                time.sleep(0.2)
        if rc != LIBUSB_SUCCESS:
            self.error(
                "libusb_wrap_sys_device failed - fd not valid/claimable. "
                "Did termux-usb hand us a real fd, and was this run within "
                "the ~3s permission-popup window? "
                f"({_LIB.libusb_strerror(rc).decode(errors='replace')})"
            )
            self._cleanup_ctx()
            return False

        device = _LIB.libusb_get_device(self.handle)

        desc = LibusbDeviceDescriptor()
        rc = _LIB.libusb_get_device_descriptor(device, ctypes.byref(desc))
        if rc == LIBUSB_SUCCESS:
            self.vid = desc.idVendor
            self.pid = desc.idProduct
            self.info(f"Wrapped device: VID={self.vid:04x} PID={self.pid:04x}")

        try:
            _LIB.libusb_set_auto_detach_kernel_driver(self.handle, 1)
        except Exception:
            pass  # not meaningful/available under Android's USB stack; harmless either way

        if not self._claim_and_find_endpoints(device, ep_in, ep_out):
            self._cleanup_ctx()
            return False

        self._wrapped = True
        self.connected = True
        return True

    def _claim_and_find_endpoints(self, device, ep_in, ep_out):
        config = ctypes.POINTER(LibusbConfigDescriptor)()
        rc = _LIB.libusb_get_active_config_descriptor(device, ctypes.byref(config))
        if rc != LIBUSB_SUCCESS:
            self.error(f"libusb_get_active_config_descriptor failed: {rc}")
            return False
        try:
            candidates = []  # (interface_num, bulk_in_addr, bulk_in_mps, bulk_out_addr, bulk_out_mps)
            cfg = config.contents
            for i in range(cfg.bNumInterfaces):
                itf = cfg.interface[i]
                if itf.num_altsetting == 0:
                    continue
                alt = itf.altsetting[0]  # altsetting 0, matching upstream usblib.py's own assumption
                in_ep = out_ep = None
                for e in range(alt.bNumEndpoints):
                    ep = alt.endpoint[e]
                    if (ep.bmAttributes & LIBUSB_TRANSFER_TYPE_MASK) != LIBUSB_TRANSFER_TYPE_BULK:
                        continue
                    if ep.bEndpointAddress & LIBUSB_ENDPOINT_IN:
                        in_ep = (ep.bEndpointAddress, ep.wMaxPacketSize)
                    else:
                        out_ep = (ep.bEndpointAddress, ep.wMaxPacketSize)
                if in_ep and out_ep:
                    candidates.append((alt.bInterfaceNumber, in_ep, out_ep))

            if not candidates:
                self.error("No interface with a bulk IN+OUT pair found on this device.")
                return False

            chosen = None
            want_itf = self.forced_interface
            if want_itf is None:
                # mirror usblib.py: portconfig[vid][pid] stores the interface number.
                # portconfig is usually {vid: {pid: interface}} (config/usb_ids.py), but
                # mtk_class.py's explicit --vid/--pid path builds a plain list instead -
                # tolerate that (and anything else unexpected) by falling back to
                # auto-detection rather than crashing the connect() call.
                try:
                    want_itf = self.portconfig[self.vid].get(self.pid)
                except (TypeError, KeyError, AttributeError):
                    want_itf = None
            if want_itf is not None and want_itf != -1:
                for c in candidates:
                    if c[0] == want_itf:
                        chosen = c
                        break
            if chosen is None:
                chosen = candidates[0]  # BROM/Preloader/DA vendor interfaces: first (usually only) match

            self.interface = chosen[0]
            rc = _LIB.libusb_claim_interface(self.handle, self.interface)
            if rc != LIBUSB_SUCCESS:
                self.error(f"libusb_claim_interface({self.interface}) failed: {rc}")
                return False

            in_addr, in_mps = chosen[1]
            out_addr, out_mps = chosen[2]
            self.EP_IN = _Endpoint(self, in_addr if ep_in == -1 else ep_in, in_mps)
            self.EP_OUT = _Endpoint(self, out_addr if ep_out == -1 else ep_out, out_mps)
            return True
        finally:
            _LIB.libusb_free_config_descriptor(config)

    def _cleanup_ctx(self):
        if self.handle:
            _LIB.libusb_close(self.handle)
            self.handle = ctypes.c_void_p()
        if self._ctx_inited:
            _LIB.libusb_exit(self.ctx)
            self._ctx_inited = False

    def close(self, reset=False):
        # Deliberately does NOT touch the underlying libusb handle/interface
        # claim - see the long comment above connect() for the full why.
        # Short version: this fd is the only one we will ever get for the
        # whole script run. mtkclient calls Port.close() (which reaches
        # here) from two very different kinds of place - mid-process retry
        # loops that expect to reconnect a moment later (e.g.
        # mtk_preloader.py's handshake retry) as well as end-of-command
        # cleanup that's genuinely done with the device - and there is no
        # reliable way to tell those apart from inside close() itself.
        # Actually releasing the handle here is only ever safe for the
        # second kind and fatal for the first (it destroys the one fd we
        # have, permanently, with no way to get another). So we never do it:
        # leaving the handle open a little longer than strictly necessary
        # costs nothing - normal OS process-exit cleanup releases it anyway
        # once mtk.py finishes - while tearing it down even some of the time
        # reintroduces the exact "destroyed our only fd" bug this backend
        # exists to avoid.
        #
        # `reset` (a real USB bus reset some callers request at the very end
        # of a command) is intentionally not implemented here either -
        # issuing one on a termux-usb-wrapped fd is unexplored territory and
        # not needed for read-only commands like printgpt; revisit if/when a
        # command that actually needs it is attempted.
        self.connected = False

    # -- raw transfers ---------------------------------------------------------
    def _bulk_write(self, endpoint, data, timeout=None):
        if isinstance(data, str):
            data = data.encode()
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(bytes(data))
        transferred = ctypes.c_int(0)
        rc = _LIB.libusb_bulk_transfer(
            self.handle, endpoint, ctypes.cast(buf, ctypes.c_void_p),
            len(data), ctypes.byref(transferred),
            ctypes.c_uint(timeout if timeout else self.timeout),
        )
        if rc != LIBUSB_SUCCESS and rc != LIBUSB_ERROR_TIMEOUT:
            raise LibusbError(rc, f"libusb_bulk_transfer(write, ep={endpoint:#x})")
        return transferred.value

    def _bulk_read(self, endpoint, length, timeout=None):
        buf = (ctypes.c_ubyte * length)()
        transferred = ctypes.c_int(0)
        rc = _LIB.libusb_bulk_transfer(
            self.handle, endpoint, ctypes.cast(buf, ctypes.c_void_p),
            length, ctypes.byref(transferred),
            ctypes.c_uint(timeout if timeout else self.timeout),
        )
        if rc == LIBUSB_ERROR_TIMEOUT:
            return bytes(buf[:transferred.value])
        if rc != LIBUSB_SUCCESS:
            raise LibusbError(rc, f"libusb_bulk_transfer(read, ep={endpoint:#x})")
        return bytes(buf[:transferred.value])

    def get_read_packetsize(self):
        return self.EP_IN.wMaxPacketSize

    def get_write_packetsize(self):
        return self.EP_OUT.wMaxPacketSize

    def write(self, command, pktsize=None):
        if pktsize is None:
            pktsize = self.EP_OUT.wMaxPacketSize
        if isinstance(command, str):
            command = command.encode()
        pos = 0
        if command == b"":
            self.EP_OUT.write(b"")
            return True
        while pos < len(command):
            try:
                ctr = self.EP_OUT.write(command[pos:pos + pktsize])
                if ctr <= 0:
                    self.info(ctr)
                    return False
                pos += ctr
            except LibusbError as err:
                self.debug(str(err))
                return False
        return True

    def usbwrite(self, data, pktsize=None):
        if pktsize is None:
            pktsize = len(data)
        return self.write(data, pktsize)

    def usbread(self, resplen=None, maxtimeout=100, w_max_packet_size=None):
        if resplen is None:
            resplen = self.maxsize
        if w_max_packet_size is None:
            w_max_packet_size = self.EP_IN.wMaxPacketSize
        res = bytearray()
        timeout = 0
        while len(res) < resplen:
            sz = min(w_max_packet_size, resplen - len(res))
            try:
                chunk = self.EP_IN.read(sz)
            except LibusbError as err:
                self.info(repr(err))
                return bytes(res)
            if not chunk:
                if timeout == maxtimeout:
                    return bytes(res)
                timeout += 1
                continue
            res.extend(chunk)
        return bytes(res[:resplen])

    def usbxmlread(self, maxtimeout=100):
        # Same cap used by usblib.py's own usbxmlread - not Termux-specific.
        from mtkclient.Library.DA.xmlflash.xml_param import max_xml_data_length
        res = bytearray()
        while len(res) < max_xml_data_length:
            chunk = self.usbread(self.EP_IN.wMaxPacketSize, maxtimeout=maxtimeout)
            if not chunk:
                break
            res.extend(chunk)
            if res[-1:] == b"\x00":
                break
        return bytes(res)

    def ctrl_transfer(self, bm_request_type, b_request, w_value=0, w_index=0, data_or_w_length=None):
        is_in = bool(bm_request_type & LIBUSB_ENDPOINT_IN)
        if is_in:
            length = data_or_w_length if isinstance(data_or_w_length, int) else 0
            buf = (ctypes.c_ubyte * max(length, 1))()
            rc = _LIB.libusb_control_transfer(
                self.handle, bm_request_type, b_request, w_value, w_index,
                ctypes.cast(buf, ctypes.c_void_p), length, ctypes.c_uint(self.timeout),
            )
            if rc < 0:
                raise LibusbError(rc, "libusb_control_transfer(in)")
            return bytes(buf[:rc])
        else:
            data = data_or_w_length if data_or_w_length else b""
            if isinstance(data, int):
                data = b""
            buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(bytes(data)) if data else None
            rc = _LIB.libusb_control_transfer(
                self.handle, bm_request_type, b_request, w_value, w_index,
                ctypes.cast(buf, ctypes.c_void_p) if buf else None,
                len(data), ctypes.c_uint(self.timeout),
            )
            if rc < 0:
                raise LibusbError(rc, "libusb_control_transfer(out)")
            return rc

    def usbreadwrite(self, data, resplen):
        self.usbwrite(data)
        return self.usbread(resplen)

    def detectdevices(self):
        # We only ever have the one fd Android handed us - nothing to enumerate.
        if self.vid is not None:
            return [self.DeviceClass(self.vid, self.pid)]
        return []

    # CDC-ACM class-specific control requests (bRequest values), kept as
    # plain local constants that mirror usblib.py's CdcCmds class rather
    # than importing it, so this backend still doesn't require pyusb to be
    # installed (see the module docstring).
    _CDC_SET_LINE_CODING = 0x20
    _CDC_SET_CONTROL_LINE_STATE = 0x22

    def set_line_coding(self, baudrate=None, parity=0, databits=8, stopbits=1, isFtdi=False):
        # IMPORTANT: this was a no-op in an earlier version of this file,
        # on the assumption that Preloader/BROM's handshake doesn't need CDC
        # line coding set up. Real-device testing showed that assumption was
        # wrong: with this as a no-op, the device enumerated fine, the
        # handle was claimed fine, bulk transfers technically went through,
        # but run_handshake() never got a correct echo back - run after run,
        # with a valid USB connection the whole time. MTK's Preloader/BROM
        # VCOM firmware emulates a CDC-ACM virtual serial port, and (like a
        # real one) appears to only start answering on the bulk endpoints
        # once it has seen a genuine SET_LINE_CODING control transfer - the
        # real (pyusb-based) UsbClass backend always sends one unconditionally
        # before the handshake, which this backend was skipping. Mirrors
        # usblib.py's set_line_coding() bit-for-bit (same request-type bits,
        # same 7-byte line-coding structure), just issued through our own
        # ctrl_transfer() instead of pyusb's.
        sbits = {1: 0, 1.5: 1, 2: 2}
        stopbits_code = sbits.get(stopbits, 0)
        baudrate = baudrate or 0
        linecode = bytes([
            baudrate & 0xff,
            (baudrate >> 8) & 0xff,
            (baudrate >> 16) & 0xff,
            (baudrate >> 24) & 0xff,
            stopbits_code,
            parity or 0,
            databits or 0,
        ])
        txdir = 0  # 0:OUT, 1:IN
        req_type = 1  # 0:std, 1:class, 2:vendor
        recipient = 1  # 0:device, 1:interface, 2:endpoint, 3:other
        bm_request_type = (txdir << 7) + (req_type << 5) + recipient
        w_index = 1 if isFtdi else 0
        try:
            self.ctrl_transfer(bm_request_type, self._CDC_SET_LINE_CODING,
                                w_value=0, w_index=w_index, data_or_w_length=linecode)
        except Exception as e:
            self._log_cdc_failure(f"set_line_coding failed (continuing): {e}")

    def setcontrollinestate(self, rts=None, dtr=None, is_ftdi=False):
        # Same story as set_line_coding() above - a real SET_CONTROL_LINE_STATE
        # (asserting RTS) is what the real UsbClass backend always sends
        # right before the handshake, and was missing here.
        ctrlstate = (2 if rts else 0) + (1 if dtr else 0)
        if is_ftdi:
            ctrlstate += (1 << 8) if dtr is not None else 0
            ctrlstate += (2 << 8) if rts is not None else 0
        txdir = 0  # 0:OUT, 1:IN
        req_type = 2 if is_ftdi else 1  # 0:std, 1:class, 2:vendor
        recipient = 0 if is_ftdi else 1  # 0:device, 1:interface, 2:endpoint, 3:other
        bm_request_type = (txdir << 7) + (req_type << 5) + recipient
        b_request = 1 if is_ftdi else self._CDC_SET_CONTROL_LINE_STATE
        w_index = 1 if is_ftdi else 0
        try:
            self.ctrl_transfer(bm_request_type, b_request, w_value=ctrlstate,
                                w_index=w_index, data_or_w_length=0)
        except Exception as e:
            self._log_cdc_failure(f"setcontrollinestate failed (continuing): {e}")

    # Port.py's run_handshake() calls set_line_coding()/setcontrollinestate()
    # on EVERY single handshake attempt - that can be up to ~5000 times
    # across mtk_preloader.py's retry loop (1000 outer tries x 5 inner
    # attempts each). A real, persistent CDC control-transfer failure is
    # exactly the kind of bug that's easy to miss because self.debug(...) is
    # invisible without --debugmode, but logging every single failure at
    # self.info/.warning would flood the terminal into uselessness long
    # before anyone could read it. Compromise: surface the first few
    # failures loudly (enough to diagnose), then drop back to silent debug
    # logging for the rest of the run.
    _cdc_failure_log_budget = 3

    def _log_cdc_failure(self, message):
        if self._cdc_failure_log_budget > 0:
            self._cdc_failure_log_budget -= 1
            self.warning(message)
            if self._cdc_failure_log_budget == 0:
                self.warning(
                    "(further set_line_coding/setcontrollinestate failures "
                    "this run will be logged quietly - rerun with "
                    "--debugmode to see all of them)"
                )
        else:
            self.debug(message)

    class DeviceClass:
        vid = 0
        pid = 0

        def __init__(self, vid, pid):
            self.vid = vid
            self.pid = pid
