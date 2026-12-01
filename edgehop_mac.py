#!/usr/bin/env python3
"""EdgeHop - Mac side.

Receives mouse and keyboard events from edgehop_windows.py and replays them
on this Mac.

    python3 edgehop_mac.py

Needs the Accessibility permission (System Settings > Privacy & Security >
Accessibility) for the app you launch it from, e.g. Terminal.
Standard library only.
"""
import argparse
import ctypes
import hashlib
import hmac
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time

DEFAULT_PORT = 24801
CONFIG_PATH = os.path.expanduser("~/.edgehop.json")

# Windows virtual-key code -> macOS virtual keycode (ANSI layout).
KEYMAP = {
    0x08: 51, 0x09: 48, 0x0D: 36, 0x1B: 53, 0x20: 49,
    0x21: 116, 0x22: 121, 0x23: 119, 0x24: 115,
    0x25: 123, 0x26: 126, 0x27: 124, 0x28: 125,
    0x2C: 105, 0x91: 107, 0x13: 113,            # PrtSc / ScrLk / Pause -> F13-F15
    0x2D: 114, 0x2E: 117,                       # Insert -> Help, Delete -> Forward Delete
    0x10: 56, 0xA0: 56, 0xA1: 60,               # Shift
    0x11: 59, 0xA2: 59, 0xA3: 62,               # Ctrl  -> Control
    0x12: 58, 0xA4: 58, 0xA5: 61,               # Alt   -> Option
    0x5B: 55, 0x5C: 54,                         # Win   -> Command
    0x6A: 67, 0x6B: 69, 0x6D: 78, 0x6E: 65, 0x6F: 75, 0x90: 71,
    0xBA: 41, 0xBB: 24, 0xBC: 43, 0xBD: 27, 0xBE: 47, 0xBF: 44, 0xC0: 50,
    0xDB: 33, 0xDC: 42, 0xDD: 30, 0xDE: 39,
}
KEYMAP.update(zip(range(0x41, 0x5B),            # A-Z
                  [0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1, 17, 32, 9, 13, 7, 16, 6]))
KEYMAP.update(zip(range(0x30, 0x3A), [29, 18, 19, 20, 21, 23, 22, 26, 28, 25]))          # 0-9
KEYMAP.update(zip(range(0x60, 0x6A), [82, 83, 84, 85, 86, 87, 88, 89, 91, 92]))          # numpad
KEYMAP.update(zip(range(0x70, 0x84),            # F1-F20
                  [122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111, 105, 107, 113, 106, 64, 79, 80, 90]))

SHIFT, CONTROL, OPTION, COMMAND, CAPS = 0x20000, 0x40000, 0x80000, 0x100000, 0x10000
MOD_BITS = {56: SHIFT, 60: SHIFT, 59: CONTROL, 62: CONTROL,
            58: OPTION, 61: OPTION, 55: COMMAND, 54: COMMAND}

# Flags that certain keys carry on a real Mac keyboard, and only those keys.
FN, NUMPAD = 0x800000, 0x200000
KEY_FLAGS = {code: FN | NUMPAD for code in (123, 124, 125, 126)}                    # arrows
KEY_FLAGS.update({code: FN for code in (                                            # F-keys, navigation
    122, 120, 99, 118, 96, 97, 98, 100, 101, 109, 103, 111, 105, 107, 113, 106, 64, 79, 80, 90,
    114, 115, 116, 117, 119, 121)})
KEY_FLAGS.update({code: NUMPAD for code in (                                        # keypad
    65, 67, 69, 71, 75, 76, 78, 81, 82, 83, 84, 85, 86, 87, 88, 89, 91, 92)})


class CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGRect(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double),
                ("w", ctypes.c_double), ("h", ctypes.c_double)]


class MacInjector:
    def __init__(self, ctrl_as_cmd=False, scroll_px=60, invert_scroll=False):
        vp, u32, i32 = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int32
        cg = self.cg = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        cf = self.cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFRelease.argtypes = [vp]
        cg.CGEventSourceCreate.argtypes = [i32]
        cg.CGEventSourceCreate.restype = vp
        cg.CGEventCreateMouseEvent.argtypes = [vp, u32, CGPoint, u32]
        cg.CGEventCreateMouseEvent.restype = vp
        cg.CGEventCreateKeyboardEvent.argtypes = [vp, ctypes.c_uint16, ctypes.c_bool]
        cg.CGEventCreateKeyboardEvent.restype = vp
        cg.CGEventCreateScrollWheelEvent2.argtypes = [vp, u32, u32, i32, i32, i32]
        cg.CGEventCreateScrollWheelEvent2.restype = vp
        cg.CGEventSetIntegerValueField.argtypes = [vp, u32, ctypes.c_int64]
        cg.CGEventGetFlags.argtypes = [vp]
        cg.CGEventGetFlags.restype = ctypes.c_uint64
        cg.CGEventSetFlags.argtypes = [vp, ctypes.c_uint64]
        cg.CGEventPost.argtypes = [u32, vp]
        cg.CGMainDisplayID.restype = u32
        cg.CGDisplayBounds.argtypes = [u32]
        cg.CGDisplayBounds.restype = CGRect
        cg.CGPreflightPostEventAccess.restype = ctypes.c_bool
        cg.CGRequestPostEventAccess.restype = ctypes.c_bool

        self.src = cg.CGEventSourceCreate(1)    # kCGEventSourceStateHIDSystemState
        self.keymap = dict(KEYMAP)
        if ctrl_as_cmd:                         # Ctrl+C / Ctrl+V muscle memory
            self.keymap.update({0x11: 55, 0xA2: 55, 0xA3: 54, 0x5B: 59, 0x5C: 62})
        self.scroll_px = scroll_px * (-1 if invert_scroll else 1)
        self.pos = (0, 0)
        self.keys, self.mods, self.buttons = set(), set(), set()
        self.caps = False
        self.clicks, self.last_click = 1, (0.0, -1, 0, 0)
        self.scroll_rem = [0.0, 0.0]

    def ensure_permission(self):
        cg = self.cg
        if cg.CGPreflightPostEventAccess():
            return
        cg.CGRequestPostEventAccess()           # shows the system prompt
        print("\nEdgeHop needs permission to control this Mac.\n"
              "  System Settings > Privacy & Security > Accessibility\n"
              "  -> enable the app you launched this from (e.g. Terminal).\n"
              "Waiting for permission...", flush=True)
        subprocess.Popen(["open", "x-apple.systempreferences:com.apple.preference.security"
                                  "?Privacy_Accessibility"])
        while not cg.CGPreflightPostEventAccess():
            time.sleep(2)
        print("Permission granted. (If input doesn't arrive, quit and start this script again.)",
              flush=True)

    def screen_size(self):
        r = self.cg.CGDisplayBounds(self.cg.CGMainDisplayID())
        return int(r.w), int(r.h)

    def _flags(self):
        f = CAPS if self.caps else 0
        for code in self.mods:
            f |= MOD_BITS[code]
        return f

    def _post(self, ev, extra=0):
        if not ev:
            return
        # Set the flags outright. Inheriting them from the new event would carry
        # over the Fn bit that arrow and function keys leave in the system state,
        # and every later key would then act as Globe+key (Globe+E = emoji picker).
        self.cg.CGEventSetFlags(ev, self._flags() | extra)
        self.cg.CGEventPost(0, ev)              # kCGHIDEventTap
        self.cf.CFRelease(ev)

    def _mouse(self, etype, button=0, dx=0, dy=0):
        ev = self.cg.CGEventCreateMouseEvent(self.src, etype, CGPoint(*self.pos), button)
        if ev:
            self.cg.CGEventSetIntegerValueField(ev, 1, self.clicks)     # click state
            if dx or dy:
                self.cg.CGEventSetIntegerValueField(ev, 4, dx)
                self.cg.CGEventSetIntegerValueField(ev, 5, dy)
        self._post(ev)

    def enter(self, x, y):
        subprocess.Popen(["caffeinate", "-u", "-t", "1"])   # wake the display
        self.move(x, y, 0, 0)

    def move(self, x, y, dx, dy):
        self.pos = (x, y)
        if 0 in self.buttons:
            self._mouse(6, 0, dx, dy)           # left dragged
        elif 1 in self.buttons:
            self._mouse(7, 1, dx, dy)           # right dragged
        elif self.buttons:
            self._mouse(27, min(self.buttons), dx, dy)
        else:
            self._mouse(5, 0, dx, dy)           # moved

    def button(self, b, down):
        if down:
            now = time.monotonic()
            t, lb, lx, ly = self.last_click
            near = abs(self.pos[0] - lx) < 5 and abs(self.pos[1] - ly) < 5
            self.clicks = self.clicks + 1 if (lb == b and now - t < 0.5 and near) else 1
            self.last_click = (now, b, self.pos[0], self.pos[1])
            self.buttons.add(b)
        else:
            self.buttons.discard(b)
        etype = {0: (2, 1), 1: (4, 3)}.get(b, (26, 25))[1 if down else 0]
        self._mouse(etype, b)

    def wheel(self, dy, dx):
        self.scroll_rem[0] += dy * self.scroll_px / 120.0
        self.scroll_rem[1] -= dx * abs(self.scroll_px) / 120.0
        v, h = int(self.scroll_rem[0]), int(self.scroll_rem[1])
        self.scroll_rem[0] -= v
        self.scroll_rem[1] -= h
        if v or h:
            self._post(self.cg.CGEventCreateScrollWheelEvent2(self.src, 0, 2, v, h, 0))

    def key(self, vk, ext, down):
        if vk == 0x14:                          # Caps Lock: track it ourselves
            if not down:
                self.caps = not self.caps
            return
        code = 76 if (vk == 0x0D and ext) else self.keymap.get(vk)
        if code is None:
            return
        if code in MOD_BITS:
            if down == (code in self.mods):
                return                          # auto-repeat of a held modifier
            (self.mods.add if down else self.mods.discard)(code)
            self._post(self.cg.CGEventCreateKeyboardEvent(self.src, code, down))
            return
        ev = self.cg.CGEventCreateKeyboardEvent(self.src, code, down)
        if ev and down and code in self.keys:
            self.cg.CGEventSetIntegerValueField(ev, 8, 1)   # autorepeat
        (self.keys.add if down else self.keys.discard)(code)
        self._post(ev, KEY_FLAGS.get(code, 0))

    def release_all(self):
        for code in list(self.keys):
            self.keys.discard(code)
            self._post(self.cg.CGEventCreateKeyboardEvent(self.src, code, False))
        for code in list(self.mods):
            self.mods.discard(code)
            self._post(self.cg.CGEventCreateKeyboardEvent(self.src, code, False))
        for b in list(self.buttons):
            self.button(b, 0)


class DryInjector:
    """Logs events instead of injecting them (for testing on any OS)."""

    def ensure_permission(self): pass
    def screen_size(self): return 1920, 1080
    def enter(self, *a): print("enter", *a, flush=True)
    def move(self, *a): print("move", *a, flush=True)
    def button(self, *a): print("button", *a, flush=True)
    def wheel(self, *a): print("wheel", *a, flush=True)
    def key(self, *a): print("key", *a, flush=True)
    def release_all(self): print("release_all", flush=True)


def mac(key, tag, nonce):
    return hmac.new(key.encode(), tag + nonce, hashlib.sha256).hexdigest().encode()


INPUT_LOCK = threading.Lock()   # only one PC drives the Mac at a time


def tls_context():
    """TLS server context with a self-signed certificate, created on first run.
    Returns (context, certificate fingerprint). The fingerprint is mixed into
    the pairing-key handshake, which is what authenticates the certificate."""
    cert, keyfile = (os.path.expanduser(p) for p in ("~/.edgehop-cert.pem", "~/.edgehop-key.pem"))
    if not (os.path.exists(cert) and os.path.exists(keyfile)):
        old = os.umask(0o077)
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256",
                            "-days", "3650", "-subj", "/CN=EdgeHop", "-keyout", keyfile, "-out", cert],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        finally:
            os.umask(old)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, keyfile)
    with open(cert, encoding="ascii") as fh:
        der = ssl.PEM_cert_to_DER_cert(fh.read())
    return ctx, hashlib.sha256(der).hexdigest().encode()


def handle(raw, inj, key, clip, tls):
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    raw.settimeout(8)                           # sender pings every 2s
    ctx, cert = tls
    conn = ctx.wrap_socket(raw, server_side=True)
    try:
        serve_client(conn, inj, key, clip, cert)
    finally:
        conn.close()


def serve_client(conn, inj, key, clip, cert):
    f = conn.makefile("rb")
    nonce = secrets.token_hex(16).encode()
    conn.sendall(b"HELLO " + nonce + b"\n")
    auth = f.readline(256).split()
    if len(auth) != 4 or auth[0] != b"AUTH" or not hmac.compare_digest(auth[1], mac(key, b"c:", nonce + cert)):
        time.sleep(1)
        raise ConnectionError("wrong pairing key")
    w, h = inj.screen_size()
    conn.sendall(b"OK " + mac(key, b"s:", auth[2] + cert) + b" %d %d\n" % (w, h))
    if auth[3] == b"geo":                       # keep the PC told of the screen size
        while True:                             # (it changes with the resolution)
            time.sleep(1)
            conn.sendall(b"S %d %d\n" % inj.screen_size())
    if auth[3] in (b"c2m", b"m2c"):             # clipboard: one connection per direction
        if clip:
            conn.settimeout(None)
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if auth[3] == b"c2m":
                print("Clipboard sharing connected.", flush=True)
                clip.serve(conn, f)
            else:
                clip.hold_sender(conn)
        return
    if not INPUT_LOCK.acquire(blocking=False):
        raise ConnectionError("another input connection is already active")
    try:
        print("Windows PC connected.", flush=True)
        input_loop(f, inj, clip)
    finally:
        inj.release_all()
        INPUT_LOCK.release()


def input_loop(f, inj, clip):
    while True:
        line = f.readline(256)
        if not line:
            raise ConnectionError("closed")
        p = line.split()
        if not p:
            continue
        cmd, args = p[0], [int(v) for v in p[1:]]
        if cmd == b"M":
            inj.move(*args)
        elif cmd == b"K":
            inj.key(args[0], args[1], bool(args[2]))
        elif cmd == b"B":
            inj.button(args[0], bool(args[1]))
        elif cmd == b"W":
            inj.wheel(*args)
        elif cmd == b"E":
            inj.enter(*args)
        elif cmd == b"L":
            inj.release_all()
            if clip:
                clip.trigger()


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.255.255", 9))       # no packet is sent; just picks the LAN interface
        return s.getsockname()[0]
    except OSError:
        return "<this Mac's IP>"
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description="EdgeHop (Mac side)")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--key", help="pairing key (generated and remembered if omitted)")
    ap.add_argument("--ctrl-as-cmd", action="store_true",
                    help="map the PC's Ctrl to Command (and Win to Control)")
    ap.add_argument("--scroll", type=int, default=60, help="pixels scrolled per wheel notch")
    ap.add_argument("--invert-scroll", action="store_true")
    ap.add_argument("--no-clipboard", action="store_true", help="don't share the clipboard")
    ap.add_argument("--clip-max-mb", type=int, default=1024,
                    help="largest file copy to carry across, in MB")
    ap.add_argument("--dry-run", action="store_true", help="log events instead of injecting them")
    a = ap.parse_args()

    key = a.key
    if not key:
        try:
            with open(CONFIG_PATH, encoding="utf-8") as fh:
                key = json.load(fh)["key"]
        except (OSError, ValueError, KeyError):
            key = secrets.token_hex(8).upper()
            fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"key": key}, fh)
    key = key.strip().upper().replace("-", "")

    inj = DryInjector() if a.dry_run else MacInjector(a.ctrl_as_cmd, a.scroll, a.invert_scroll)
    inj.ensure_permission()

    clip = None
    if not a.no_clipboard and not a.dry_run:
        try:
            import edgehop_clip
            clip = edgehop_clip.ClipSync(edgehop_clip.make_backend(), a.clip_max_mb,
                                         lambda m: print(m, flush=True))
        except Exception as e:
            print("Clipboard sharing is off: %s" % e, flush=True)

    tls = tls_context()

    def client(conn, addr):
        try:
            handle(conn, inj, key, clip, tls)
        except (OSError, ValueError, TypeError, IndexError) as e:
            print("Connection from %s ended: %s" % (addr[0], e), flush=True)
        finally:
            conn.close()

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("", a.port))
    srv.listen(4)
    if not a.dry_run:
        print("EdgeHop is waiting for the Windows PC. On the PC run:\n\n"
              "    python edgehop_windows.py --host %s --key %s\n" % (local_ip(), key), flush=True)
    try:
        while True:
            conn, addr = srv.accept()
            threading.Thread(target=client, args=(conn, addr), daemon=True).start()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
