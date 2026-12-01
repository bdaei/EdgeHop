"""EdgeHop clipboard sharing - shared by edgehop_windows.py and edgehop_mac.py.

The clipboard is pushed to the other computer when control switches to it,
if it changed since the last sync. Carries text, images, and files/folders.

Wire format (each direction has its own encrypted, authenticated connection):
    CLIP <nparts>\n
    then per part:  <kind> <zlib 0|1>\n  + chunks (4-byte big-endian length + data)
                    terminated by a zero-length chunk
    kinds: text (UTF-8, LF newlines), png, bmp (complete .bmp file), files (tar stream)
"""
import ctypes
import os
import shutil
import struct
import sys
import tarfile
import threading
import time
import traceback
import zlib

CHUNK = 1 << 16
COMPRESSED_KINDS = ("text", "bmp")


# ---------------------------------------------------------------- framing

def _recv_exact(f, n):
    data = f.read(n)
    if data is None or len(data) != n:
        raise ConnectionError("connection closed mid-transfer")
    return data


class ChunkWriter:
    """File-like object that frames everything written to it."""

    def __init__(self, sock, compress):
        self.sock = sock
        self.z = zlib.compressobj(1) if compress else None
        self.buf = bytearray()

    def write(self, data):
        self.buf += self.z.compress(data) if self.z else data
        while len(self.buf) >= CHUNK:
            self._flush(CHUNK)
        return len(data)

    def _flush(self, n):
        part = bytes(self.buf[:n])
        del self.buf[:n]
        self.sock.sendall(struct.pack(">I", len(part)) + part)

    def close(self):
        if self.z:
            self.buf += self.z.flush()
        while self.buf:
            self._flush(min(CHUNK, len(self.buf)))
        self.sock.sendall(b"\0\0\0\0")


class ChunkReader:
    """File-like object that reads one framed part."""

    def __init__(self, f, compressed):
        self.f = f
        self.z = zlib.decompressobj() if compressed else None
        self.buf = bytearray()
        self.eof = False

    def _fill(self):
        n = struct.unpack(">I", _recv_exact(self.f, 4))[0]
        if n == 0:
            self.eof = True
            if self.z:
                self.buf += self.z.flush()
            return
        if n > CHUNK:
            raise ConnectionError("bad chunk size")
        data = _recv_exact(self.f, n)
        self.buf += self.z.decompress(data) if self.z else data

    def read(self, n=-1):
        while not self.eof and (n < 0 or len(self.buf) < n):
            self._fill()
        if n < 0:
            n = len(self.buf)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def drain(self):
        while not self.eof:
            self.buf.clear()
            self._fill()
        self.buf.clear()


# ---------------------------------------------------------------- files

def _tar_filter(ti):
    if not (ti.isreg() or ti.isdir()):
        return None                 # no symlinks, devices, etc.
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    return ti


def pack_files(writer, paths):
    with tarfile.open(fileobj=writer, mode="w|") as tar:
        for p in paths:
            p = p.rstrip("/\\")
            tar.add(p, arcname=os.path.basename(p), filter=_tar_filter)


def total_size(paths):
    total = 0
    for p in paths:
        if os.path.isdir(p):
            for root, _dirs, files in os.walk(p):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
        else:
            total += os.path.getsize(p)
    return total


def unpack_files(reader, dest):
    """Extract a tar stream under dest. Returns the top-level paths created."""
    tops = []
    bad = '<>:"|?*' if sys.platform == "win32" else ""
    with tarfile.open(fileobj=reader, mode="r|") as tar:
        for m in tar:
            parts = [p for p in m.name.replace("\\", "/").split("/") if p not in ("", ".")]
            if not parts or ".." in parts or not (m.isreg() or m.isdir()):
                continue
            if bad:
                parts = ["".join("_" if c in bad else c for c in p).rstrip(". ") or "_" for p in parts]
            target = os.path.join(dest, *parts)
            top = os.path.join(dest, parts[0])
            if top not in tops:
                tops.append(top)
            if m.isdir():
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            src = tar.extractfile(m)
            with open(target, "wb") as out:
                shutil.copyfileobj(src, out, 1 << 20)
            try:
                os.utime(target, (m.mtime, m.mtime))
                if sys.platform != "win32":
                    os.chmod(target, (m.mode & 0o777) | 0o600)
            except OSError:
                pass
    return tops


def fresh_dir():
    """A new empty folder for received files; older ones are removed."""
    if sys.platform == "win32":
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clipboard")
    else:
        base = os.path.expanduser("~/Library/Caches/EdgeHop")
    os.makedirs(base, exist_ok=True)
    for name in os.listdir(base):
        shutil.rmtree(os.path.join(base, name), ignore_errors=True)
    dest = os.path.join(base, "clip-%d" % int(time.time() * 1000))
    os.makedirs(dest)
    return dest


# ---------------------------------------------------------------- sync engine

class ClipSync:
    def __init__(self, backend, max_mb=1024, log=print):
        self.backend = backend
        self.max_bytes = max_mb * 1024 * 1024
        self.log = log
        self.sock = None            # connection used for sending
        self._gone = None
        self.last = None            # clipboard sequence number already in sync
        self.lock = threading.Lock()
        self.event = threading.Event()
        threading.Thread(target=self._worker, daemon=True).start()

    def trigger(self):
        """Control is moving to the other computer: push our clipboard if it changed."""
        self.event.set()

    def serve(self, sock, f):
        """Run the receive loop on the incoming clipboard connection (blocks)."""
        try:
            while True:
                line = f.readline(64)
                if not line:
                    return
                p = line.split()
                if p and p[0] == b"CLIP":
                    self._receive(f, int(p[1]))
        finally:
            self.drop_sender()      # the peer went away; reconnect both directions

    def hold_sender(self, sock):
        """Use sock for outgoing clipboard data. Blocks until it is dropped."""
        self.drop_sender()
        gone = threading.Event()
        self.sock, self._gone = sock, gone
        gone.wait()

    def drop_sender(self):
        sock, gone = self.sock, self._gone
        self.sock = self._gone = None
        if sock:
            try:
                sock.close()
            except OSError:
                pass
        if gone:
            gone.set()

    def _receive(self, f, nparts):
        parts = {}
        for _ in range(nparts):
            kind, z = f.readline(64).split()
            kind = kind.decode()
            reader = ChunkReader(f, z == b"1")
            try:
                if kind == "files":
                    parts["files"] = unpack_files(reader, fresh_dir())
                else:
                    parts[kind] = reader.read()
            except (tarfile.TarError, OSError, ValueError) as e:
                if isinstance(e, ConnectionError):
                    raise
                self.log("Clipboard: could not receive %s: %s" % (kind, e))
            finally:
                reader.drain()
        if not parts:
            return
        try:
            self.backend.write(parts)
            self.last = self.backend.seq()
            self.log("Clipboard received: " + _describe(parts.items()))
        except Exception as e:
            self.log("Clipboard: could not set clipboard: %s" % e)

    def _worker(self):
        while True:
            self.event.wait()
            time.sleep(0.15)        # let a just-pressed Copy finish
            self.event.clear()
            sock = self.sock
            if not sock:
                continue
            try:
                seq = self.backend.seq()
                if seq == self.last:
                    continue
                parts = self.backend.read()
                self.last = seq
                if not parts:
                    continue
                if parts[0][0] == "files":
                    size = total_size(parts[0][1])
                    if size > self.max_bytes:
                        self.log("Clipboard: files not sent, %d MB is over the %d MB limit"
                                 % (size >> 20, self.max_bytes >> 20))
                        continue
                with self.lock:
                    sock.sendall(b"CLIP %d\n" % len(parts))
                    for kind, data in parts:
                        z = kind in COMPRESSED_KINDS
                        sock.sendall(("%s %d\n" % (kind, z)).encode())
                        w = ChunkWriter(sock, z)
                        try:
                            if kind == "files":
                                pack_files(w, data)
                            else:
                                w.write(data)
                        finally:
                            w.close()
                self.log("Clipboard sent: " + _describe(parts))
            except OSError as e:
                self.log("Clipboard: send failed: %s" % e)
                self.last = None    # try again on the next switch
                self.drop_sender()
            except Exception:
                self.log("Clipboard error:\n" + traceback.format_exc())


def _describe(parts):
    out = []
    for kind, data in parts:
        if kind == "files":
            out.append("%d file(s)/folder(s)" % len(data))
        elif kind == "text":
            out.append("text (%d bytes)" % len(data))
        else:
            out.append("image (%s, %d KB)" % (kind, len(data) >> 10))
    return ", ".join(out)


# ---------------------------------------------------------------- Windows

def dib_to_bmp(dib):
    """Wrap a clipboard DIB in a BMP file header."""
    hsize, _w, _h, _planes, bpp, comp = struct.unpack_from("<IiiHHI", dib)
    clr_used = struct.unpack_from("<I", dib, 32)[0]
    off = hsize
    if hsize == 40 and comp == 3:
        off += 12                   # BI_BITFIELDS masks
    if bpp <= 8:
        off += (clr_used or (1 << bpp)) * 4
    return b"BM" + struct.pack("<IHHI", 14 + len(dib), 0, 0, 14 + off) + dib


def bmp_to_dib(bmp):
    """Strip the BMP file header. 32-bit images with a V4/V5 header (what macOS
    writes for images with transparency, usually top-down) are rewritten as a
    plain bottom-up BGRA DIB, which is what Windows apps expect on the clipboard."""
    dib = bmp[14:]
    hsize, w, h, _planes, bpp, comp = struct.unpack_from("<IiiHHI", dib)
    if hsize < 108 or bpp != 32 or comp not in (0, 3):
        return dib
    px = bytearray(bmp[struct.unpack_from("<I", bmp, 10)[0]:])
    stride, rows = w * 4, abs(h)
    if len(px) < stride * rows:
        return dib
    del px[stride * rows:]
    if comp == 3:
        r, g, b = struct.unpack_from("<III", dib, 40)
        if (r, g, b) == (0xFF, 0xFF00, 0xFF0000):               # RGBA byte order -> BGRA
            px[0::4], px[2::4] = px[2::4], px[0::4]
        elif (r, g, b) != (0xFF0000, 0xFF00, 0xFF):
            return dib
    if h < 0:                                                   # top-down -> bottom-up
        px = b"".join(px[i:i + stride] for i in range(stride * (rows - 1), -1, -stride))
    return struct.pack("<IiiHHIIiiII", 40, w, rows, 1, 32, 0, stride * rows, 2835, 2835, 0, 0) + bytes(px)


class WinClipboard:
    CF_DIB, CF_UNICODETEXT, CF_HDROP, CF_DIBV5 = 8, 13, 15, 17

    def __init__(self):
        from ctypes import wintypes
        vp = ctypes.c_void_p
        u = self.u = ctypes.WinDLL("user32", use_last_error=True)
        k = self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        s = self.s = ctypes.WinDLL("shell32", use_last_error=True)
        u.OpenClipboard.argtypes = [vp]
        u.GetClipboardData.argtypes = [wintypes.UINT]
        u.GetClipboardData.restype = vp
        u.SetClipboardData.argtypes = [wintypes.UINT, vp]
        u.SetClipboardData.restype = vp
        u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        u.RegisterClipboardFormatW.restype = wintypes.UINT
        u.GetClipboardSequenceNumber.restype = wintypes.DWORD
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = vp
        k.GlobalLock.argtypes = [vp]
        k.GlobalLock.restype = vp
        k.GlobalUnlock.argtypes = [vp]
        k.GlobalFree.argtypes = [vp]
        k.GlobalSize.argtypes = [vp]
        k.GlobalSize.restype = ctypes.c_size_t
        s.DragQueryFileW.argtypes = [vp, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        s.DragQueryFileW.restype = wintypes.UINT
        self.PNG = u.RegisterClipboardFormatW("PNG")
        self.DROPEFFECT = u.RegisterClipboardFormatW("Preferred DropEffect")

    def seq(self):
        return self.u.GetClipboardSequenceNumber()

    def _open(self):
        for _ in range(40):
            if self.u.OpenClipboard(None):
                return
            time.sleep(0.05)
        raise OSError("clipboard is busy")

    def _get(self, fmt):
        h = self.u.GetClipboardData(fmt)
        if not h:
            return None
        p = self.k.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.string_at(p, self.k.GlobalSize(h))
        finally:
            self.k.GlobalUnlock(h)

    def _set(self, fmt, data):
        h = self.k.GlobalAlloc(0x0002, max(1, len(data)))       # GMEM_MOVEABLE
        if not h:
            raise MemoryError("GlobalAlloc failed")
        p = self.k.GlobalLock(h)
        ctypes.memmove(p, data, len(data))
        self.k.GlobalUnlock(h)
        if not self.u.SetClipboardData(fmt, h):
            self.k.GlobalFree(h)
            raise OSError("SetClipboardData failed (%d)" % ctypes.get_last_error())

    def read(self):
        """Returns a list of (kind, data) parts, or [] if nothing shareable."""
        self._open()
        try:
            if self.u.IsClipboardFormatAvailable(self.CF_HDROP):
                h = self.u.GetClipboardData(self.CF_HDROP)
                paths = []
                for i in range(self.s.DragQueryFileW(h, 0xFFFFFFFF, None, 0)):
                    n = self.s.DragQueryFileW(h, i, None, 0)
                    buf = ctypes.create_unicode_buffer(n + 1)
                    self.s.DragQueryFileW(h, i, buf, n + 1)
                    paths.append(buf.value)
                return [("files", paths)] if paths else []
            parts = []
            raw = self._get(self.CF_UNICODETEXT)
            if raw:
                text = raw.decode("utf-16-le", "replace").split("\0")[0].replace("\r\n", "\n")
                if text:
                    parts.append(("text", text.encode("utf-8", "replace")))
            png = self._get(self.PNG)
            if png:
                parts.append(("png", png))
            else:
                dib = self._get(self.CF_DIB)
                if dib and len(dib) >= 40:
                    parts.append(("bmp", dib_to_bmp(dib)))
            return parts
        finally:
            self.u.CloseClipboard()

    def write(self, parts):
        self._open()
        try:
            self.u.EmptyClipboard()
            if "files" in parts:
                names = "".join(p + "\0" for p in parts["files"]) + "\0"
                drop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + names.encode("utf-16-le")
                self._set(self.CF_HDROP, drop)
                self._set(self.DROPEFFECT, struct.pack("<I", 1))        # copy
            if "text" in parts:
                text = parts["text"].decode("utf-8", "replace").replace("\r\n", "\n").replace("\n", "\r\n")
                self._set(self.CF_UNICODETEXT, (text + "\0").encode("utf-16-le", "replace"))
            if "png" in parts:
                self._set(self.PNG, parts["png"])
            if "bmp" in parts and len(parts["bmp"]) > 54:
                dib = bmp_to_dib(parts["bmp"])
                v5 = struct.unpack_from("<I", dib)[0] == 124
                self._set(self.CF_DIBV5 if v5 else self.CF_DIB, dib)
        finally:
            self.u.CloseClipboard()


# ---------------------------------------------------------------- macOS

class MacClipboard:
    FILE, PNG, TIFF, TEXT = "public.file-url", "public.png", "public.tiff", "public.utf8-plain-text"

    def __init__(self):
        vp, cp = ctypes.c_void_p, ctypes.c_char_p
        ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit")
        objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
        objc.objc_getClass.restype = vp
        objc.objc_getClass.argtypes = [cp]
        objc.sel_registerName.restype = vp
        objc.sel_registerName.argtypes = [cp]
        addr = ctypes.cast(objc.objc_msgSend, vp).value
        protos = {}

        def msg(obj, sel, *args, res=vp, types=None):
            if types is None:
                types = (vp,) * len(args)
            key = (res, types)
            fn = protos.get(key)
            if fn is None:
                fn = protos[key] = ctypes.CFUNCTYPE(res, vp, vp, *types)(addr)
            return fn(obj, objc.sel_registerName(sel.encode()), *args)

        self.msg = msg
        self.cls = lambda name: objc.objc_getClass(name.encode())
        self.pb = msg(self.cls("NSPasteboard"), "generalPasteboard")

    # -- small Foundation helpers (objects are autoreleased into the caller's pool)
    def _ns(self, s):
        b = s.encode("utf-8", "replace")
        obj = self.msg(self.msg(self.cls("NSString"), "alloc"), "initWithBytes:length:encoding:",
                       b, len(b), 4, types=(ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong))
        return self.msg(obj, "autorelease")

    def _data(self, b):
        return self.msg(self.cls("NSData"), "dataWithBytes:length:", b, len(b),
                        types=(ctypes.c_char_p, ctypes.c_ulong))

    def _bytes(self, nsdata):
        if not nsdata:
            return None
        n = self.msg(nsdata, "length", res=ctypes.c_ulong)
        return ctypes.string_at(self.msg(nsdata, "bytes"), n) if n else b""

    def _utf8(self, nsstring):
        return self._bytes(self.msg(nsstring, "dataUsingEncoding:", 4, types=(ctypes.c_ulong,))) if nsstring else None

    def _list(self, nsarray):
        n = self.msg(nsarray, "count", res=ctypes.c_ulong) if nsarray else 0
        return [self.msg(nsarray, "objectAtIndex:", i, types=(ctypes.c_ulong,)) for i in range(n)]

    def _rep(self, raw):
        return self.msg(self.cls("NSBitmapImageRep"), "imageRepWithData:", self._data(raw))

    def _convert(self, rep, filetype):      # 0 = TIFF, 1 = BMP, 4 = PNG
        props = self.msg(self.cls("NSDictionary"), "dictionary")
        return self.msg(rep, "representationUsingType:properties:", filetype, props,
                        types=(ctypes.c_ulong, ctypes.c_void_p))

    def _pooled(self, fn, *args):
        pool = self.msg(self.msg(self.cls("NSAutoreleasePool"), "alloc"), "init")
        try:
            return fn(*args)
        finally:
            self.msg(pool, "drain")

    def seq(self):
        return self.msg(self.pb, "changeCount", res=ctypes.c_long)

    def read(self):
        return self._pooled(self._read)

    def write(self, parts):
        return self._pooled(self._write, parts)

    def _read(self):
        msg, pb = self.msg, self.pb
        types = [(self._utf8(t) or b"").decode() for t in self._list(msg(pb, "types"))]
        if self.FILE in types:
            paths = []
            for item in self._list(msg(pb, "pasteboardItems")):
                s = msg(item, "stringForType:", self._ns(self.FILE))
                url = msg(self.cls("NSURL"), "URLWithString:", s) if s else None
                url = msg(url, "filePathURL") if url else None
                path = self._utf8(msg(url, "path")) if url else None
                if path:
                    paths.append(path.decode())
            if paths:
                return [("files", paths)]
        parts = []
        text = self._utf8(msg(pb, "stringForType:", self._ns(self.TEXT)))
        if text:
            parts.append(("text", text.replace(b"\r\n", b"\n")))
        for t in (self.PNG, self.TIFF):
            if t in types:
                raw = self._bytes(msg(pb, "dataForType:", self._ns(t)))
                rep = self._rep(raw) if raw else None
                if rep:
                    png = raw if t == self.PNG else self._bytes(self._convert(rep, 4))
                    bmp = self._bytes(self._convert(rep, 1))
                    if png:
                        parts.append(("png", png))
                    if bmp:
                        parts.append(("bmp", bmp))
                break
        return parts

    def _write(self, parts):
        msg, pb = self.msg, self.pb
        msg(pb, "clearContents")
        if "files" in parts:
            arr = msg(self.cls("NSMutableArray"), "array")
            for p in parts["files"]:
                msg(arr, "addObject:", msg(self.cls("NSURL"), "fileURLWithPath:", self._ns(p)))
            msg(pb, "writeObjects:", arr, res=ctypes.c_bool)
        if "text" in parts:
            text = parts["text"].decode("utf-8", "replace").replace("\r\n", "\n")
            msg(pb, "setString:forType:", self._ns(text), self._ns(self.TEXT), res=ctypes.c_bool)
        raw = parts.get("png") or parts.get("bmp")
        if raw:
            rep = self._rep(raw)
            if rep:
                png = self._data(parts["png"]) if "png" in parts else self._convert(rep, 4)
                tiff = self._convert(rep, 0)
                if png:
                    msg(pb, "setData:forType:", png, self._ns(self.PNG), res=ctypes.c_bool)
                if tiff:
                    msg(pb, "setData:forType:", tiff, self._ns(self.TIFF), res=ctypes.c_bool)


def make_backend():
    return WinClipboard() if sys.platform == "win32" else MacClipboard()
