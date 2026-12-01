"""EdgeHop - Windows side.

Captures this PC's mouse and keyboard when the cursor is pushed past a screen
edge and forwards them to edgehop_mac.py running on the Mac.

    python edgehop_windows.py --host <mac-ip> --key <pairing-key>   (first run)
    python edgehop_windows.py                                       (afterwards)

Ctrl+Alt+Home toggles between the two computers from the keyboard.
Standard library only.
"""
import argparse
import ctypes
import hashlib
import hmac
import json
import os
import queue
import secrets
import signal
import socket
import ssl
import sys
import threading
import time
from ctypes import wintypes

DEFAULT_PORT = 24801
WM_TIMER, WM_APP = 0x0113, 0x8000
CONFIG_PATH = os.path.join(os.environ.get("APPDATA", "."), "EdgeHop", "config.json")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
MONITORENUMPROC = ctypes.WINFUNCTYPE(
    wintypes.BOOL, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD),
                ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ULONG_PTR)]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   wintypes.HWND, wintypes.HANDLE, wintypes.HINSTANCE, ctypes.c_void_p]
user32.CreateWindowExW.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.IsWindow.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetLayeredWindowAttributes.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_ubyte, wintypes.DWORD]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.c_void_p, MONITORENUMPROC, wintypes.LPARAM]
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_MOUSEMOVE = 0x200
WM_MOUSEWHEEL, WM_MOUSEHWHEEL = 0x20A, 0x20E
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x20B, 0x20C
BUTTON_MSGS = {0x201: (0, 1), 0x202: (0, 0), 0x204: (1, 1), 0x205: (1, 0),
               0x207: (2, 1), 0x208: (2, 0)}
LLKHF_EXTENDED, LLKHF_UP = 0x01, 0x80
VK_HOME = 0x24
VK_CTRL = (0xA2, 0xA3, 0x11)
VK_ALT = (0xA4, 0xA5, 0x12)


class S:
    """Shared state. Mutated from the hook thread and the network thread."""
    side = "right"          # which edge of the Windows desktop the Mac sits beyond
    speed = 1.0
    connected = False
    remote = False          # True while input is going to the Mac
    mac_w = mac_h = 0
    main_tid = 0
    hwnd = prev_fg = None   # our invisible focus-holder window; window to give focus back to
    mx = my = 0.0           # virtual cursor position on the Mac
    edge = (0, 0, 0, 0)     # rect of the Windows monitor next to the Mac
    buttons = set()         # mouse buttons held locally
    rbuttons = set()        # mouse buttons held on the Mac
    phys = set()            # keys physically held
    local_down = set()      # keys Windows believes are held
    remote_down = set()     # keys the Mac believes are held
    suppress = set()        # keys to swallow until released


Q = queue.SimpleQueue()
CLIP = None                 # ClipSync instance when clipboard sharing is on


def send(item):
    if S.connected:
        Q.put(item)


def cursor_pos():
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def refresh_edge_monitor():
    rects = []

    def cb(hmon, hdc, lprect, lparam):
        r = lprect.contents
        rects.append((r.left, r.top, r.right, r.bottom))
        return 1

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(cb), 0)
    if rects:
        S.edge = (max(rects, key=lambda r: r[2]) if S.side == "right"
                  else min(rects, key=lambda r: r[0]))


def clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def enter_remote(y, centered=False):
    l, t, r, b = S.edge
    y = clamp(y, t, b - 1)
    if centered:
        S.mx, S.my = S.mac_w / 2, S.mac_h / 2
    else:
        S.my = (y - t) / max(1, b - t - 1) * (S.mac_h - 1)
        S.mx = 0.0 if S.side == "right" else float(S.mac_w - 1)
    # Trust Windows, not our own bookkeeping, about which keys are held right
    # now: a release we never saw (lock screen, administrator window) would
    # otherwise make that key misbehave on the Mac.
    S.local_down = {vk for vk in S.local_down if user32.GetAsyncKeyState(vk) & 0x8000}
    S.remote = True
    # Park the Windows cursor on the edge pixel, where it is all but invisible.
    user32.SetCursorPos(r - 1 if S.side == "right" else l, y)
    send("E %d %d" % (S.mx, S.my))
    user32.PostThreadMessageW(S.main_tid, WM_APP, 0, 0)        # main loop: take_focus()
    if CLIP:
        CLIP.trigger()


def leave_remote(reposition=True):
    if not S.remote:
        return
    S.remote = False
    S.suppress |= S.remote_down
    S.remote_down.clear()
    S.rbuttons.clear()
    send("L")
    user32.PostThreadMessageW(S.main_tid, WM_APP + 1, 0, 0)    # main loop: return_focus()
    if reposition:
        l, t, r, b = S.edge
        y = t + S.my / max(1, S.mac_h - 1) * (b - t - 1)
        user32.SetCursorPos(r - 3 if S.side == "right" else l + 2, int(clamp(y, t, b - 1)))


def take_focus():
    """While the Mac is being driven, move Windows' keyboard focus to an
    invisible window of our own. Apps that grab the keyboard while focused
    (Parsec, remote desktops, some games) then let go of it, instead of taking
    the Windows key before we see it."""
    fg = user32.GetForegroundWindow()
    if not S.hwnd or not fg or fg == S.hwnd:
        return
    S.prev_fg = fg
    tid = user32.GetWindowThreadProcessId(fg, None)
    # Windows only lets the foreground thread hand over the foreground, so
    # borrow its input state for a moment.
    attached = tid and tid != S.main_tid and user32.AttachThreadInput(S.main_tid, tid, True)
    user32.SetForegroundWindow(S.hwnd)
    if attached:
        user32.AttachThreadInput(S.main_tid, tid, False)


def return_focus():
    """Back on the PC: give the focus back to the window that had it, which
    also lets that app set up its keyboard handling afresh."""
    prev, S.prev_fg = S.prev_fg, None
    if prev and user32.GetForegroundWindow() == S.hwnd and user32.IsWindow(prev):
        user32.SetForegroundWindow(prev)


def mouse_proc(nCode, wParam, lParam):
    if nCode < 0:
        return user32.CallNextHookEx(None, nCode, wParam, lParam)
    ms = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents

    btn = BUTTON_MSGS.get(wParam)
    if btn is None and wParam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
        btn = (2 + (ms.mouseData >> 16), 1 if wParam == WM_XBUTTONDOWN else 0)

    if not S.remote:
        if btn:
            (S.buttons.add if btn[1] else S.buttons.discard)(btn[0])
        elif wParam == WM_MOUSEMOVE and S.connected and not S.buttons:
            l, t, r, b = S.edge
            # pt is the *proposed* position, so it runs past the desktop edge
            # only when the user actually pushes against it.
            if (ms.pt.x >= r) if S.side == "right" else (ms.pt.x < l):
                enter_remote(ms.pt.y)
                return 1
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    # ---- remote mode: swallow everything and forward it ----
    if wParam == WM_MOUSEMOVE:
        cx, cy = cursor_pos()
        dx, dy = (ms.pt.x - cx) * S.speed, (ms.pt.y - cy) * S.speed
        if dx or dy:
            S.mx += dx
            S.my = clamp(S.my + dy, 0, S.mac_h - 1)
            crossed_back = S.mx < 0 if S.side == "right" else S.mx > S.mac_w - 1
            S.mx = clamp(S.mx, 0, S.mac_w - 1)
            if crossed_back and not S.rbuttons:
                leave_remote()
            else:
                send((int(S.mx), int(S.my), dx, dy))
    elif btn:
        (S.rbuttons.add if btn[1] else S.rbuttons.discard)(btn[0])
        send("B %d %d" % btn)
    elif wParam == WM_MOUSEWHEEL:
        send("W %d 0" % ctypes.c_short(ms.mouseData >> 16).value)
    elif wParam == WM_MOUSEHWHEEL:
        send("W 0 %d" % ctypes.c_short(ms.mouseData >> 16).value)
    return 1


def kbd_proc(nCode, wParam, lParam):
    if nCode < 0:
        return user32.CallNextHookEx(None, nCode, wParam, lParam)
    k = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
    vk = k.vkCode
    up = bool(k.flags & LLKHF_UP)

    if vk in S.suppress:
        if up:
            S.suppress.discard(vk)
        return 1
    (S.phys.discard if up else S.phys.add)(vk)

    # Ctrl+Alt+Home: toggle computers / emergency return.
    if (not up and vk == VK_HOME and any(v in S.phys for v in VK_CTRL)
            and any(v in S.phys for v in VK_ALT)):
        S.suppress.add(vk)
        if S.remote:
            leave_remote()
        elif S.connected:
            enter_remote(cursor_pos()[1], centered=True)
        return 1

    if not S.remote:
        (S.local_down.discard if up else S.local_down.add)(vk)
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    # Keys that were already held when we crossed over belong to Windows:
    # let their release through so they don't get stuck, drop their repeats.
    if vk in S.local_down:
        if up:
            S.local_down.discard(vk)
            return user32.CallNextHookEx(None, nCode, wParam, lParam)
        return 1

    (S.remote_down.discard if up else S.remote_down.add)(vk)
    send("K %d %d %d" % (vk, 1 if k.flags & LLKHF_EXTENDED else 0, 0 if up else 1))
    return 1


def mac(key, tag, nonce):
    return hmac.new(key.encode(), tag + nonce, hashlib.sha256).hexdigest().encode()


def connect(host, port, key, channel):
    """Open an encrypted, authenticated connection. Returns (sock, reader, mac_w, mac_h).

    The link is TLS. The Mac's certificate is self-signed, so instead of
    checking it against a certificate authority, both sides mix its
    fingerprint into the pairing-key handshake: a machine in the middle that
    substitutes its own certificate cannot produce valid answers without the key.
    """
    raw = socket.create_connection((host, port), timeout=5)
    try:
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        sock = ctx.wrap_socket(raw)
    except BaseException:
        raw.close()
        raise
    try:
        cert = hashlib.sha256(sock.getpeercert(binary_form=True)).hexdigest().encode()
        f = sock.makefile("rb")
        hello = f.readline(256).split()
        if len(hello) != 2 or hello[0] != b"HELLO":
            raise ConnectionError("unexpected greeting (is that EdgeHop on the other end?)")
        my_nonce = secrets.token_hex(16).encode()
        sock.sendall(b"AUTH " + mac(key, b"c:", hello[1] + cert) + b" " + my_nonce + b" " + channel + b"\n")
        ok = f.readline(256).split()
        if len(ok) != 4 or ok[0] != b"OK" or not hmac.compare_digest(ok[1], mac(key, b"s:", my_nonce + cert)):
            raise ConnectionError("pairing key rejected")
        sock.settimeout(None)
        return sock, f, int(ok[2]), int(ok[3])
    except BaseException:
        sock.close()
        raise


def clip_loop(host, port, key, channel):
    """Keep one clipboard channel open. Each direction has its own connection
    so that no TLS socket is read and written from two threads at once."""
    while True:
        try:
            sock, f, _w, _h = connect(host, port, key, channel)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            try:
                if channel == b"m2c":
                    print("Clipboard sharing connected.", flush=True)
                    CLIP.serve(sock, f)
                else:
                    CLIP.hold_sender(sock)
            finally:
                sock.close()
        except (OSError, ValueError):
            pass
        time.sleep(2)


def geo_loop(host, port, key):
    """Follow the Mac's screen size, which changes when its resolution does."""
    while True:
        try:
            sock, f, _w, _h = connect(host, port, key, b"geo")
            try:
                sock.settimeout(10)             # the Mac reports every second
                while True:
                    p = f.readline(64).split()
                    if len(p) != 3 or p[0] != b"S":
                        break
                    w, h = int(p[1]), int(p[2])
                    if w > 0 and h > 0 and (w, h) != (S.mac_w, S.mac_h):
                        print("Mac screen is now %dx%d." % (w, h), flush=True)
                        S.mac_w, S.mac_h = w, h
                        S.mx, S.my = clamp(S.mx, 0, w - 1), clamp(S.my, 0, h - 1)
            finally:
                sock.close()
        except (OSError, ValueError):
            pass
        time.sleep(2)


def net_loop(host, port, key):
    announced_fail = False
    while True:
        sock = None
        try:
            sock, f, S.mac_w, S.mac_h = connect(host, port, key, b"in")
            while not Q.empty():
                Q.get_nowait()
            refresh_edge_monitor()
            S.connected = True
            announced_fail = False
            print("Connected to Mac at %s (%dx%d). Push the cursor past the %s edge to switch."
                  % (host, S.mac_w, S.mac_h, S.side), flush=True)

            # This socket is write-only from here on; a dead link shows up as a
            # failed send (pings go out every 2s when idle).
            while True:
                try:
                    batch = [Q.get(timeout=2)]
                except queue.Empty:
                    refresh_edge_monitor()
                    batch = ["P"]
                while not Q.empty():
                    batch.append(Q.get_nowait())
                out, pend = [], None
                for it in batch:
                    if it is None:
                        raise ConnectionError("Mac closed the connection")
                    if isinstance(it, tuple):   # coalesce consecutive mouse moves
                        pend = it if pend is None else (it[0], it[1], pend[2] + it[2], pend[3] + it[3])
                        continue
                    if pend:
                        out.append("M %d %d %d %d" % pend)
                        pend = None
                    out.append(it)
                if pend:
                    out.append("M %d %d %d %d" % pend)
                sock.sendall(("\n".join(out) + "\n").encode())
        except (OSError, ValueError) as e:
            if S.connected or not announced_fail:
                print("Not connected: %s. Retrying..." % e, flush=True)
                announced_fail = True
        finally:
            S.connected = False
            leave_remote()
            if sock:
                try:
                    sock.close()
                except OSError:
                    pass
        time.sleep(2)


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def main():
    if sys.stdout is None:      # started windowless (pythonw): log to a file instead
        sys.stdout = sys.stderr = open(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "edgehop.log"),
            "w", buffering=1, encoding="utf-8")
    cfg = load_config()
    ap = argparse.ArgumentParser(description="EdgeHop (Windows side)")
    ap.add_argument("--host", default=cfg.get("host"), help="Mac's IP address or name")
    ap.add_argument("--key", default=cfg.get("key"), help="pairing key printed by edgehop_mac.py")
    ap.add_argument("--port", type=int, default=cfg.get("port", DEFAULT_PORT))
    ap.add_argument("--side", choices=["right", "left"], default=cfg.get("side", "right"),
                    help="which side of the Windows monitors the Mac's screen is on")
    ap.add_argument("--speed", type=float, default=cfg.get("speed", 1.0),
                    help="cursor speed multiplier on the Mac")
    ap.add_argument("--no-clipboard", action="store_true", help="don't share the clipboard")
    ap.add_argument("--clip-max-mb", type=int, default=cfg.get("clip_max_mb", 1024),
                    help="largest file copy to carry across, in MB")
    ap.add_argument("--no-save", action="store_true", help="don't remember these settings")
    a = ap.parse_args()
    if not a.host or not a.key:
        ap.error("first run needs --host <mac-ip> --key <pairing-key> (both printed by edgehop_mac.py)")
    a.key = a.key.strip().upper().replace("-", "")
    if not a.no_save:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump({"host": a.host, "key": a.key, "port": a.port,
                       "side": a.side, "speed": a.speed, "clip_max_mb": a.clip_max_mb}, fh)

    # Two copies would both grab the input; keep only the first.
    kernel32.CreateMutexW(None, False, "EdgeHop-single-instance")
    if ctypes.get_last_error() == 183:      # ERROR_ALREADY_EXISTS
        sys.exit("EdgeHop is already running.")

    # Per-monitor DPI awareness so all coordinates are physical pixels.
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x80)  # HIGH_PRIORITY_CLASS

    S.side, S.speed = a.side, a.speed
    refresh_edge_monitor()

    S.main_tid = kernel32.GetCurrentThreadId()
    mouse_cb, kbd_cb = HOOKPROC(mouse_proc), HOOKPROC(kbd_proc)   # keep references alive
    hmod = kernel32.GetModuleHandleW(None)
    hooks = [user32.SetWindowsHookExW(WH_MOUSE_LL, mouse_cb, hmod, 0),
             user32.SetWindowsHookExW(WH_KEYBOARD_LL, kbd_cb, hmod, 0)]
    if not all(hooks):
        sys.exit("Could not install input hooks (error %d)" % ctypes.get_last_error())

    # A 1x1, fully transparent window that holds the keyboard focus while the Mac is driven.
    S.hwnd = user32.CreateWindowExW(0x80 | 0x80000, "Static", "EdgeHop", 0x80000000,   # TOOLWINDOW|LAYERED, POPUP
                                    0, 0, 1, 1, None, None, hmod, None)
    if S.hwnd:
        user32.SetLayeredWindowAttributes(S.hwnd, 0, 0, 2)      # alpha 0
        user32.ShowWindow(S.hwnd, 4)                            # SW_SHOWNOACTIVATE

    threading.Thread(target=net_loop, args=(a.host, a.port, a.key), daemon=True).start()
    threading.Thread(target=geo_loop, args=(a.host, a.port, a.key), daemon=True).start()
    if not a.no_clipboard:
        try:
            import edgehop_clip
            global CLIP
            CLIP = edgehop_clip.ClipSync(edgehop_clip.make_backend(), a.clip_max_mb,
                                         lambda m: print(m, flush=True))
            for channel in (b"m2c", b"c2m"):
                threading.Thread(target=clip_loop, args=(a.host, a.port, a.key, channel),
                                 daemon=True).start()
        except Exception as e:
            print("Clipboard sharing is off: %s" % e, flush=True)
    print("EdgeHop running. Ctrl+Alt+Home toggles computers; Ctrl+C here quits.", flush=True)

    stop = []
    signal.signal(signal.SIGINT, lambda *_: stop.append(1))
    user32.SetTimer(None, 0, 200, None)   # wake the loop so Ctrl+C is noticed
    msg = wintypes.MSG()
    while not stop and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        if msg.message == WM_APP:
            take_focus()
            # In case the focus could not be moved (administrator windows):
            # the newest hook runs first, so reinstall ours to get ahead of
            # any app that hooked the keyboard after us.
            new = user32.SetWindowsHookExW(WH_KEYBOARD_LL, kbd_cb, hmod, 0)
            if new:
                user32.UnhookWindowsHookEx(hooks[1])
                hooks[1] = new
        elif msg.message == WM_APP + 1:
            return_focus()
        elif msg.hWnd:
            user32.DispatchMessageW(ctypes.byref(msg))
    leave_remote()
    for h in hooks:
        user32.UnhookWindowsHookEx(h)


if __name__ == "__main__":
    main()
