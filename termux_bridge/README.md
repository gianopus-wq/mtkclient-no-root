# No-root Termux bridge for mtkclient

Lets `bkerler/mtkclient` talk to a MediaTek device's BROM/Preloader USB mode
from an **unrooted** Android phone running Termux, to work on a *different*
Android phone (the MTK target - here an **MT8163V**). The host phone (running
Termux) needs no root. The target phone is the one being unlocked/rooted.

This replaces an earlier attempt that patched a broken third-party fork
(`sameenataj427-collab/MTKClient-NoRoot-Termux`) piecemeal; that fork had a
corrupted `mtk_class.py` and missing `Library/Exploit/` files baked into the
published repo itself. This bridge instead sits entirely on top of the real,
clean, actively-maintained upstream project with no changes to its
flashing/exploit logic - see "How it works" below.

## Requirements (on the Termux host phone)

```bash
pkg install python termux-api libusb
pip install pyusb pycryptodome pycryptodomex pyserial colorama
```

Also install the **Termux:API app** itself from F-Droid or the Play Store
(the `termux-api` package above is only the command-line half of it - both
are required for `termux-usb` to work).

**`pyusb` is required even though this bridge never uses it to talk to the
device.** `Port.py` (and a few of the `Exploit/kamakiri*.py` modules) import
`Connection/usblib.py` unconditionally at module load time - before Port.py
ever gets a chance to pick this bridge's backend - and `usblib.py` does
`import usb.core` at its own top level. So the import has to succeed even
though `UsbClass` itself is never instantiated in Termux mode. It's a pure-Python
package with no compiled extension, so it installs via `pip` with no fuss
regardless.

Not required: `unicorn`, `capstone`, `keystone-engine` (disassembly tooling,
not imported by the core flashing/exploit path), `shiboken6`/`pyside6` (GUI
only), `mfusepy` (FUSE-mount command only).

## Usage

```bash
cd ~/mtkclient-no-root        # wherever you cloned this fork
./termux_bridge/run.sh printgpt
```

Run that command **first** - it starts polling immediately - and only then do
the physical connect:

1. Power OFF the target phone completely.
2. Hold **both** volume-up and volume-down.
3. Connect the USB cable while still holding them.
4. Keep holding for a couple of seconds after connecting.
5. A system popup asks for USB permission - **approve it within ~3 seconds**,
   or the BROM window closes and you'll need to retry.

If an OTG adapter is needed for the cable, it goes on the **host** phone (the
one running Termux), not the target.

Once you've confirmed the device responds (start with `printgpt` - read-only,
no risk), you can run any other `mtk.py` command the same way, e.g.:

```bash
./termux_bridge/run.sh r boot boot.img
./termux_bridge/run.sh r vbmeta vbmeta.img
```

## How it works

This device's BROM/Preloader USB mode only stays enumerated for a few
seconds. The first version of this bridge cold-started `python3 mtk.py`
*after* the device was already detected, which meant importing mtkclient's
entire module tree (crypto, `Exploit/*`, `Hardware/*`, DA loaders...) was
competing with that window and usually lost - confirmed on real hardware,
not just suspected. The fix is to do all of that heavy importing *before*
the device is even connected, in a background process that's already
warm and waiting by the time a fd needs handing over:

```
termux_bridge/run.sh
  -> launches termux_bridge/prewarm_runner.py in the background FIRST,
     before touching the phone at all - it imports mtk.py (and therefore
     all of mtkclient) immediately, opens a Unix domain socket, and
     prints "[prewarm] ready" once listening
  -> waits for that "ready" line (whole-second polling - Termux's shell
     doesn't reliably support `sleep 0.1`), THEN tells you to do the
     physical connect, THEN polls `termux-usb -l` for a device path
  -> termux-usb -r -e "<absolute-path>/python3 <absolute-path>/fd_relay.py" "$DEV"
       (device path LAST, after -e <command> - putting it earlier gives
       "termux-usb: too many arguments"; the command string is split on
       whitespace by termux-usb's own callback binary, NOT run through a
       shell - so it must be exactly two absolute paths, no quoting
       tricks, no inline env vars. This invokes fd_relay.py DIRECTLY -
       no intermediate shell wrapper script - since every process
       fork+exec in this window eats into however long BROM mode stays
       up; termux-usb appends the granted fd as one more argument when
       it execs this, landing exactly where fd_relay.py expects it)
termux_bridge/fd_relay.py   (receives the USB fd as argv[1])
  -> connects to the pre-warmed process's Unix socket and hands the fd
     across via socket.send_fds() (stdlib SCM_RIGHTS) - imports almost
     nothing itself, so this step costs milliseconds
termux_bridge/prewarm_runner.py   (already running, already warm)
  -> receives the fd via socket.recv_fds(), sets MTK_TERMUX_USB_FD, and
     immediately calls mtk.py's own main() in-process - Port()/handshake()
     get reached in milliseconds instead of several seconds
mtkclient/Library/Port.py
  -> sees MTK_TERMUX_USB_FD set, constructs TermuxUsbClass(fd=...) instead
     of the normal UsbClass (upstream's pyusb-based backend)
mtkclient/Library/Connection/termux_usb.py
  -> wraps that already-open, already-permitted fd with libusb's
     libusb_wrap_sys_device() (via raw ctypes against libusb-1.0.so, no
     pyusb involved), claims the interface, and drives bulk/control
     transfers directly - everything upstream's flashing/exploit code
     calls on self.port still works unmodified, since this backend
     implements the same usbread/usbwrite/ctrl_transfer surface.
```

The key fact this whole bridge rests on: Termux's `termux-usb` can hand a
process a raw file descriptor for a USB device once the user approves a
permission popup, but Termux has no raw `/dev/bus/usb` access of its own to
open devices by VID/PID the normal way (what pyusb/libusb would do on
desktop Linux). `libusb_wrap_sys_device()` (libusb >= 1.0.23) is the one
libusb entry point built to consume an already-open fd instead of opening
the device itself, which is exactly what this situation needs.

**One upstream behavior worth knowing, not a bug in this bridge:**
`Port.handshake()` retries forever with no timeout if the handshake byte
exchange doesn't get a valid echo back - that's how `mtk.py` is written
upstream, not something this bridge changed. If BROM mode is lost mid-attempt
(buttons released too early, device rebooted) you'll see it repeat a "Hint:
power off the phone..." message indefinitely rather than fail fast - Ctrl+C
and re-run `run.sh` is the correct response, same as it would be on desktop
Linux mtkclient.

## What's been verified vs. what hasn't

Verified in a non-Android sandbox against a real `libusb-1.0.so.0` (1.0.27):
`libusb_init`, `libusb_get_version`, and `libusb_wrap_sys_device` all have
correct ctypes signatures and return clean, well-formed error codes (not
crashes) when called with invalid/non-USB file descriptors. The full
`Port.connect()` code path (env var -> `TermuxUsbClass` construction ->
`libusb_wrap_sys_device` -> clean failure handling) was exercised end-to-end
this way too.

Also verified, by actually running `termux_bridge/run.sh` with a stand-in
`termux-usb` shell stub and stand-in pyusb/pyserial/pycryptodome(x)/colorama
packages (real device access unavailable in that sandbox, so this can't
replace a real-device test, but it does exercise every other moving part):
`prewarm_runner.py` importing cleanly and signaling readiness, `run.sh`'s
readiness-wait and device-poll loops, the whole-process `termux-usb -r -e`
hand-off, `fd_relay.py` connecting and sending the fd over the Unix socket,
and `prewarm_runner.py` receiving it and immediately invoking `mtk.main()`
in-process - end to end, in milliseconds. Also separately confirmed on
*real* hardware (first run of the bridge, before this pre-warming rework):
the device enumerates, `termux-usb` hands over a working fd, and the whole
import chain now completes without error.

**Confirmed on real hardware** (MT8163V): the full fd handoff -
`termux-usb` permission popup approved, `fd_relay.py` passing the fd to
the pre-warmed process, `libusb_wrap_sys_device` wrapping it,
`libusb_claim_interface`/the config-descriptor walk succeeding - all work
end-to-end. The device enumerates correctly as `VID=0e8d PID=1299` (a
genuine MediaTek BROM/Preloader ID) and mtkclient's BROM handshake
succeeds. This is the furthest the bridge has gotten so far.

What that same run also surfaced, and what was fixed as a result: once
mtkclient moves past the initial BROM handshake into Preloader
initialization, `mtk_preloader.py`'s own retry loop calls
`self.mtk.port.close()` **directly** every time a handshake attempt fails
(not through `connect()` at all) - harmless on the real (root) USB
backend, where re-opening `/dev/bus/usb/BBB/DDD` by vid/pid is always
possible, but fatal here: this backend only ever gets **one** fd for the
whole script run (termux-usb's permission grant is a one-shot handoff),
and the old `close()` tore down the libusb handle every time it was
called. `libusb_close()` on a `libusb_wrap_sys_device`-created handle also
closes the underlying OS fd, so that very first retry-triggered `close()`
destroyed the only fd we had, and every `connect()` attempt after that
failed with "fd not valid" - not because the device had gone anywhere,
but because the bridge had just closed its own only handle to it on
upstream's own instruction. (An earlier fix attempt only guarded
`connect()`'s own redundant self-close and missed this direct `close()`
call entirely - real hardware testing caught that the first fix didn't
actually change the symptom.)

Fixed properly this time by splitting the bookkeeping: a new `_wrapped`
flag tracks the one-time libusb resource and is set once and never reset;
`self.connected` stays Port.py's per-handshake-round flag, free to flip
on every retry exactly as upstream expects. `connect()` only ever does
the real wrap once (`if self._wrapped: return True` short-circuits every
later call); `close()` no longer touches libusb at all - it just clears
`connected` so Port.py's loop bookkeeping behaves normally, leaving the
handle alive until the whole script process exits (normal OS cleanup
releases it then). Verified in the sandbox against a scripted libusb stub
that replays the exact real-device sequence (wrap once, then `close()`
called directly several times the way `mtk_preloader.py`'s retry loop
does, each followed by another `connect()`) and asserts the real wrap/
close calls only ever happen once. A transfer against a device that's
genuinely gone will still surface as an ordinary I/O error on the next
read/write, which mtkclient's existing retry loops already handle. Not
yet re-tested on real hardware since this
fix - that's the next thing to try.

**Also confirmed on real hardware, and fixed**: after the close()/connect()
fix above, the next run got past the fd/libusb layer cleanly (no wrap
errors at all) but then looped forever on `Preloader - [LIB]: Status:
Handshake failed, retrying...` - hundreds of attempts, same valid USB
handle the whole time, never succeeding. Root cause: `set_line_coding()`
and `setcontrollinestate()` were no-ops in this backend, on the assumption
that Preloader/BROM's handshake didn't need real CDC line-coding setup.
Wrong - the real (pyusb-based) `UsbClass` backend always sends a genuine
`SET_LINE_CODING` (921600 8N1) and `SET_CONTROL_LINE_STATE` (RTS asserted)
control transfer right before the handshake bytes, and MTK's Preloader/
BROM VCOM firmware apparently needs to see those before it'll answer on
the bulk endpoints at all - explaining a device that enumerates, claims,
and accepts bulk transfers at the USB layer while never actually
responding to the handshake protocol itself. Fixed by implementing both
as real CDC control transfers through this backend's own
`libusb_control_transfer` binding, matching `usblib.py`'s request-type
bits and line-coding structure exactly. Verified in the sandbox that the
bmRequestType/bRequest/wValue/data length sent for both calls match
upstream byte-for-byte. Not yet re-tested on real hardware since this fix.

Two further real-hardware runs (after the direct fd_relay.py invocation
change) went back to `libusb_wrap_sys_device` failing on the **very
first** attempt - fd delivered fine (popup approved, `[prewarm] got USB
fd N`), but never once wrappable, unlike the earlier run that wrapped
successfully first try. Since the only difference between those runs was
timing/luck (same procedure each time), this looks like a brief
settling-time race rather than anything systematically wrong: the kernel
may not have fully finished the device open/enumeration at the exact
instant the fd reaches us. Mitigated by retrying `libusb_wrap_sys_device`
itself up to 5 times (200ms apart, same fd, same already-initialized
libusb context - no new fd requested, nothing torn down between
attempts) before giving up. Verified in the sandbox both ways: recovers
cleanly when a scripted wrap succeeds on a later attempt, and still fails
cleanly (exactly 5 attempts, no infinite loop) when a fd is genuinely
dead. This is a mitigation for a race, not a guaranteed fix - if BROM
drops out for longer than ~1 second after popup approval, no amount of
retrying a dead fd will help, and the physical procedure (continuous
button hold, fast tap on the popup) still matters most. Not yet
re-tested on real hardware since this change.

**Still not fully verified**: a complete `printgpt` run (bulk-transfer
exploit chain through to a printed GPT dump) succeeding end-to-end on
real hardware. The fd-handoff, BROM-handshake, and line-coding setup
layers are all addressed; this is what's left.

## Cautions (carried forward - read before doing anything beyond `printgpt`)

- This process can **hard-brick** the target device if something goes wrong
  (wrong partition name, wrong image, power loss mid-flash, wrong `seccfg`
  state). Always dump and keep `boot.img`/`vbmeta.img` backups before
  unlocking or flashing anything.
- **Bootloader unlock wipes all user data** on the target phone
  (`mtk.py e metadata,userdata,md_udc` then `mtk.py da seccfg unlock`). This
  is not reversible - back up anything you need off the target phone first.
- MT8163 is an older/simpler MediaTek chipset with broad mtkclient support,
  but if a command fails with an SLA/DAA-related error, check the upstream
  README/docs for this chipset's current support notes - this changes over
  time as MediaTek patches are found/patched.
- A program left running in the background can be killed by Android at any
  time; don't rely on this bridge for anything but a foreground, watched
  session.

## Troubleshooting

- **`termux-usb: too many arguments`**: the device path must come after
  `-e <command>`, not before it.
- **`Unterminated quoted string` / `export: not a valid identifier`**: you're
  hitting the non-shell-callback issue above - don't inline shell logic into
  the `-e` command string, use the wrapper script.
- **`No such file or directory` from termux-usb**: the wrapper path must be
  absolute; `~/...` tilde expansion does not happen in this context.
- **Permission popup never appears / times out**: you likely weren't already
  polling before the physical connect, or the BROM window (~a few seconds)
  had already closed. Re-run `run.sh` and try the connect sequence again.
- **`libusb_wrap_sys_device failed`**: the fd Android handed over wasn't
  valid/claimable - almost always means the permission popup wasn't approved
  in time, or the device dropped out of BROM mode before the callback ran.
