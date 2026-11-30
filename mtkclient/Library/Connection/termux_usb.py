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

    def set_fast_mode(self, enabled):
        self.fast = bool(enabled)

    def flush(self):
        return

    # -- connection lifecycle -------------------------------------------------
    def connect(self, ep_in=-1, ep_out=-1):
        # IMPORTANT: unlike the real UsbClass (pyusb/root), which can freely
        # re-open /dev/bus/usb/BBB/DDD as many times as it likes, we only
        # ever get ONE fd for the whole script run - termux-usb's permission
        # grant is a one-shot handoff, and there is no mechanism here to ask
        # it for a second fd mid-process. mtkclient's own retry logic (e.g.
        # Port.wait_for_device) calls connect() again every time it starts a
        # new handshake phase (BROM -> Preloader, a retry after a failed
        # handshake, etc.) even though the device was never actually
        # unplugged - on real USB that's a harmless no-op reopen. Here it is
        # NOT harmless: libusb_wrap_sys_device() hands libusb ownership of
        # the fd, and libusb_close() on that handle closes the underlying OS
        # descriptor along with it. A naive "close() then re-wrap the same
        # fd" on a second connect() call therefore destroys our only fd and
        # makes every subsequent attempt fail with "fd not valid" - not
        # because the device went away, but because WE closed it.
        #
        # So: once we're already connected, treat connect() as a no-op
        # success rather than tearing anything down. If the device really
        # has disappeared, that will surface as I/O errors on the next
        # bulk/control transfer (usbread/usbwrite/ctrl_transfer), which
        # mtkclient's handshake/retry loops already handle - exactly as it
        # would if a transfer failed mid-stream on any other backend.
        if self.connected:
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

        rc = _LIB.libusb_wrap_sys_device(self.ctx, ctypes.c_ssize_t(self.fd), ctypes.byref(self.handle))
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
        if self.connected:
            try:
                if self.interface != -1:
                    _LIB.libusb_release_interface(self.handle, self.interface)
            except Exception:
                pass
            self._cleanup_ctx()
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

    def set_line_coding(self, baudrate=None, parity=0, databits=8, stopbits=1, isFtdi=False):
        # Preloader/BROM modes used by this bridge don't negotiate CDC line
        # coding the way a real serial port does; no-op kept only so that
        # Port.run_handshake()'s unconditional call doesn't blow up.
        return

    def setcontrollinestate(self, rts=None, dtr=None, is_ftdi=False):
        return

    class DeviceClass:
        vid = 0
        pid = 0

        def __init__(self, vid, pid):
            self.vid = vid
            self.pid = pid
