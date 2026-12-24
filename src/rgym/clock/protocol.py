"""Wire contract v1: constants and the 32-byte wait message.

The integer and string constants mirror ``shim/src/vtime_proto.h`` without the
``VT_`` prefix; ``tests/unit/clock/test_proto_sync.py`` keeps the two in step.
Everything on the wire is little-endian. No asyncio and no service logic here.
"""
from __future__ import annotations

import struct
from typing import NamedTuple

# ---- mirrored from vtime_proto.h -------------------------------------------
PAGE_PATH = "/run/vtime/now"
SEG_PATH = "/run/vtime/segments"
SOCK_PATH = "/run/vtime/sock"

MAGIC = 0x4D49544F            # bytes 4F 54 49 4D, "OTIM"
VERSION = 1
MODE_VIRTUAL = 1
PAGE_SIZE = 128
PAGE_USED = 80                # bytes 0..79 carry fields; 80..127 are zero
PAGE_OFF_ANCHOR_REAL = 64     # anchor_realtime_coarse_ns
PAGE_OFF_ANCHOR_VIRT = 72     # anchor_virt_realtime_ns
SEG_SIZE = 32
SEG_CAP = 1048576
MSG_SIZE = 32

OP_WAIT = 1
OP_CANCEL = 2
OP_WAKE = 3

KIND_UNKNOWN = 0
KIND_SLEEP = 1
KIND_CLOCK_NANOSLEEP = 2
KIND_POLL = 3
KIND_SELECT = 4
KIND_EPOLL = 5
KIND_COND = 6
KIND_SEM = 7
KIND_FUTEX = 8
KIND_TIMER = 9
KIND_CLASS_MASK = 0xFF
KIND_SHORT = 0x80000000

EXPLICIT_GAP_S = 3155760000

# ---- Python-side layout (same bytes as the C structs) -----------------------
PAGE_STRUCT = struct.Struct("<IIIIqqqIIIIqqq")    # 80 bytes at offset 0, then 48 zero bytes
SEG_STRUCT = struct.Struct("<qqIIQ")              # 32 bytes
MSG_STRUCT = struct.Struct("<IIQqII")             # 32 bytes
assert PAGE_STRUCT.size == PAGE_USED and SEG_STRUCT.size == SEG_SIZE and MSG_STRUCT.size == MSG_SIZE

OPS = (OP_WAIT, OP_CANCEL, OP_WAKE)
OP_NAMES = {OP_WAIT: "wait", OP_CANCEL: "cancel", OP_WAKE: "wake"}
KIND_NAMES = {
    KIND_UNKNOWN: "unknown", KIND_SLEEP: "sleep", KIND_CLOCK_NANOSLEEP: "clock_nanosleep",
    KIND_POLL: "poll", KIND_SELECT: "select", KIND_EPOLL: "epoll", KIND_COND: "cond",
    KIND_SEM: "sem", KIND_FUTEX: "futex", KIND_TIMER: "timer",
}
# Slice-loop primitives: the only registrations exempt in detector scans.
SLICE_KINDS = frozenset({KIND_COND, KIND_SEM, KIND_FUTEX})


class Message(NamedTuple):
    """One 32-byte message: ``{u32 op, u32 kind, u64 id, i64 deadline_vmono_ns, u32 pid, u32 tid}``."""
    op: int
    kind: int
    id: int
    deadline_vmono_ns: int
    pid: int
    tid: int


def pack(op: int, *, id: int, kind: int = 0, deadline_vmono_ns: int = 0, pid: int = 0, tid: int = 0) -> bytes:
    return MSG_STRUCT.pack(op, kind, id, deadline_vmono_ns, pid, tid)


def unpack(buf: bytes | bytearray | memoryview) -> Message:
    """Decode exactly MSG_SIZE bytes. Validity (known op, id >= 1) is the caller's rule."""
    if len(buf) != MSG_SIZE:
        raise ValueError(f"message must be {MSG_SIZE} bytes, got {len(buf)}")
    return Message._make(MSG_STRUCT.unpack(buf))


def pack_wait(*, kind: int, id: int, deadline_vmono_ns: int, pid: int, tid: int) -> bytes:
    return pack(OP_WAIT, id=id, kind=kind, deadline_vmono_ns=deadline_vmono_ns, pid=pid, tid=tid)


def pack_cancel(id: int) -> bytes:
    return pack(OP_CANCEL, id=id)


def pack_wake(id: int, vmono_ns: int) -> bytes:
    return pack(OP_WAKE, id=id, deadline_vmono_ns=vmono_ns)


def kind_class(kind: int) -> int:
    return kind & KIND_CLASS_MASK


def kind_short(kind: int) -> bool:
    return bool(kind & KIND_SHORT)


def kind_name(kind: int) -> str:
    """JSON name of a kind: the lower-case word of its class (unknown classes map to "unknown")."""
    return KIND_NAMES.get(kind & KIND_CLASS_MASK, "unknown")
