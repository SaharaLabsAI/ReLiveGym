"""inotify through ``ctypes`` on libc, for the workspace journal: no package.

On a libc without ``inotify_init1`` (macOS, where the unit tests run) ``Inotify.open()``
returns None and the journal relies on its rescan alone. The descriptor is non-blocking;
the journal hands it to the event loop with ``add_reader`` and calls ``read()`` there.
"""

from __future__ import annotations

import ctypes
import errno
import os
import struct

IN_MODIFY = 0x00000002
IN_CLOSE_WRITE = 0x00000008
IN_MOVED_FROM = 0x00000040
IN_MOVED_TO = 0x00000080
IN_CREATE = 0x00000100
IN_DELETE = 0x00000200
IN_DELETE_SELF = 0x00000400
IN_MOVE_SELF = 0x00000800
IN_Q_OVERFLOW = 0x00004000
IN_IGNORED = 0x00008000

IN_NONBLOCK = 0o4000          # = O_NONBLOCK on x86_64 and aarch64
IN_CLOEXEC = 0o2000000        # = O_CLOEXEC

# The watch masks of a file and of its directory. On a directory the events name the child.
FILE_MASK = IN_MODIFY | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF
DIR_MASK = IN_MODIFY | IN_CLOSE_WRITE | IN_CREATE | IN_MOVED_TO | IN_MOVED_FROM | IN_DELETE

_EVENT = struct.Struct("iIII")   # wd, mask, cookie, len; then len bytes of NUL-padded name
_READ = 65536


def parse_events(buf: bytes) -> list[tuple[int, int, str]]:
    """``struct inotify_event`` records -> [(wd, mask, name)]; name is '' for the watched
    object itself."""
    out = []
    i, n = 0, len(buf)
    while i + _EVENT.size <= n:
        wd, mask, _cookie, ln = _EVENT.unpack_from(buf, i)
        i += _EVENT.size
        name = buf[i:i + ln].split(b"\0", 1)[0].decode("utf-8", "surrogateescape")
        i += ln
        out.append((wd, mask, name))
    return out


class Inotify:
    """One inotify instance. ``add`` returns the watch descriptor or None (missing path,
    out of watches); a failed watch is the rescan's to cover."""

    def __init__(self, fd: int, libc):
        self.fd = fd
        self._libc = libc

    @classmethod
    def open(cls) -> "Inotify | None":
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            init = libc.inotify_init1
            libc.inotify_add_watch.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
            libc.inotify_rm_watch.argtypes = (ctypes.c_int, ctypes.c_int)
        except (OSError, AttributeError):
            return None
        fd = init(IN_NONBLOCK | IN_CLOEXEC)
        if fd < 0:
            return None
        return cls(fd, libc)

    def fileno(self) -> int:
        return self.fd

    def add(self, path: str, mask: int) -> int | None:
        wd = self._libc.inotify_add_watch(self.fd, os.fsencode(path), mask)
        return wd if wd >= 0 else None

    def remove(self, wd: int) -> None:
        self._libc.inotify_rm_watch(self.fd, wd)

    def read(self) -> list[tuple[int, int, str]]:
        """Every queued event; [] when there is none."""
        out = []
        while True:
            try:
                buf = os.read(self.fd, _READ)
            except OSError as e:
                if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                    return out
                raise
            if not buf:
                return out
            out += parse_events(buf)

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
