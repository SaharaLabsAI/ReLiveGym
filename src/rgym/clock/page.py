"""The time page, the segment table and their arithmetic.

Pure and synchronous: no asyncio, no service logic. ``PageWriter`` is used by
the clock only; ``PageReader`` by the gate, tests and driver-side tools.
Everything here works on macOS (the coarse clock falls back to CLOCK_REALTIME).

File times. The page carries the *page record*: the segment record of
the current page state, ``{anchor_realtime_coarse_ns, anchor_virt_realtime_ns, k_num, k_den}``.
It is written in the seqlock section of every jump and rate change, so a kernel stamp taken
since the last page write maps exactly, whether or not thinning appended a table record.
Appending a record to the table means sealing the page record: the table and the page never
disagree about a stamp.

Saved tables (pause, continue, fork). ``PageWriter.table()``
is the table in one piece: the sealed records, then the page record when the table does not end
with it. ``real_to_virtual`` over those records alone gives what a reader gets from the table and
the page record together. A writer given such a body (``table=``) writes it from offset 0 and
appends the record of its own first state, so a stamp older than its start keeps its value:
record 0 is the saved one (the offset D and every explicit time with it), and no saved record is
changed. ``src/rgym/clock/timestate.py`` has the file format around the body.
"""
from __future__ import annotations

import mmap
import os
import struct
import sys
import time
from bisect import bisect_right
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from math import gcd
from pathlib import Path
from typing import Callable, NamedTuple, Sequence

from .protocol import (EXPLICIT_GAP_S, MAGIC, MODE_VIRTUAL, PAGE_OFF_ANCHOR_REAL, PAGE_OFF_ANCHOR_VIRT, PAGE_PATH,
                       PAGE_SIZE, PAGE_STRUCT, SEG_CAP, SEG_SIZE, SEG_STRUCT, VERSION)

PAGE_NAME = "now"
SEG_NAME = "segments"
SOCK_NAME = "sock"

NS = 1_000_000_000
DAY_NS = 86_400 * NS                              # cap of the real-deadline function
SEG_FILE_SIZE = SEG_CAP * SEG_SIZE                # 33,554,432 bytes, sparse
SEG_FULL_COUNT = SEG_CAP * 95 // 100              # 996,147: appends stop here
SEG_TABLE_MAX = SEG_CAP - 1                       # records of a saved table: a full table and the page records that
                                                  # clocks started from it could not seal; the file holds them
SEG_THIN_NS = NS                                  # thinning interval and offset threshold
EXPLICIT_GAP_NS = EXPLICIT_GAP_S * NS             # G, 100 years: an explicit file time after the virtual start is
                                                  # stored this far ahead, and the decode knows it by that
EXPLICIT_MAX_SEC = 15_032_385_535                 # ext4 maximum tv_sec

# field offsets inside the page
_OFF_SEQ, _OFF_V_BASE, _OFF_ANCHOR = 8, 16, 24
_OFF_K_NUM, _OFF_K_DEN, _OFF_EPOCH, _OFF_NSEG = 40, 44, 48, 52
_OFF_A_REAL, _OFF_A_VIRT = PAGE_OFF_ANCHOR_REAL, PAGE_OFF_ANCHOR_VIRT
_U32 = struct.Struct("<I")
_I64 = struct.Struct("<q")
_M32 = 0xFFFFFFFF

# CLOCK_REALTIME_COARSE is the clock kernel file stamps use. Python's time module has no
# constant for it; on Linux its id is 5 (linux/time.h). Elsewhere (macOS) CLOCK_REALTIME stands in.
_COARSE_ID = 5 if sys.platform.startswith("linux") else time.CLOCK_REALTIME


# ---- real clocks -------------------------------------------------------------
def real_mono_ns() -> int:
    """Kernel CLOCK_MONOTONIC (never time.monotonic_ns: its epoch differs on macOS)."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def real_realtime_ns() -> int:
    return time.clock_gettime_ns(time.CLOCK_REALTIME)


def real_coarse_ns() -> int:
    """CLOCK_REALTIME_COARSE, the clock kernel file stamps use; CLOCK_REALTIME on macOS."""
    return time.clock_gettime_ns(_COARSE_ID)


def coarse_tick_ns() -> int:
    return max(1, round(time.clock_getres(_COARSE_ID) * NS))


@dataclass(frozen=True)
class Clocks:
    """The three real clocks the writer samples; tests substitute fakes."""
    mono: Callable[[], int] = real_mono_ns
    realtime: Callable[[], int] = real_realtime_ns
    coarse: Callable[[], int] = real_coarse_ns
    tick_ns: int = 0                              # 0 = clock_getres of the coarse clock

    def __post_init__(self) -> None:
        if self.tick_ns <= 0:
            object.__setattr__(self, "tick_ns", coarse_tick_ns())


# ---- arithmetic (same values as the C functions) ----------------------------------
def vt_vmono(v_base: int, real_anchor: int, k_num: int, k_den: int, real_mono: int) -> int:
    d = real_mono - real_anchor if real_mono > real_anchor else 0
    return v_base + (d // k_den) * k_num + ((d % k_den) * k_num) // k_den


def vt_real_deadline(v_base: int, real_anchor: int, k_num: int, k_den: int, T: int, real_now: int) -> int:
    """Real CLOCK_MONOTONIC at which the page reaches T, saturated at real_now + one day."""
    if k_num <= 0:
        raise ValueError("real deadline is undefined at rate 0")
    cap = real_now + DAY_NS
    if T <= v_base:
        return real_anchor if real_anchor < cap else cap
    q = ((T - v_base) * k_den + (k_num - 1)) // k_num
    if real_anchor >= cap or q >= cap - real_anchor:
        return cap
    return real_anchor + q


def reduce_rate(k: tuple[int, int]) -> tuple[int, int]:
    """Validate a page rate and reduce it by gcd (0/d becomes 0/1)."""
    num, den = int(k[0]), int(k[1])
    if not (0 <= num <= _M32 and 1 <= den <= _M32):
        raise ValueError(f"rate out of range: {k!r}")
    g = gcd(num, den)
    return num // g, den // g


def iso(v_realtime_ns: int) -> str:
    """UTC ``YYYY-MM-DDTHH:MM:SS.ffffffZ``: six fraction digits, truncated."""
    sec, ns = divmod(v_realtime_ns, NS)
    return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{ns // 1000:06d}Z"


# ---- page ----------------------------------------------------------------------
class PageError(ValueError):
    """The page is missing its magic, has another version or mode, or cannot be read."""


@dataclass(frozen=True, slots=True)
class Page:
    """The page's fields, in wire order."""
    magic: int
    version: int
    seq: int
    mode: int
    v_base_ns: int
    real_anchor_ns: int
    rt_offset_ns: int
    k_num: int
    k_den: int
    epoch: int
    nsegments: int
    short_wait_ns: int
    anchor_realtime_coarse_ns: int = 0            # the page record's real_start; 0 = the page carries none
    anchor_virt_realtime_ns: int = 0              # the page record's virt_start

    def pack(self) -> bytes:
        """All 128 bytes: the 80-byte struct followed by 48 zero bytes."""
        return PAGE_STRUCT.pack(*(getattr(self, f.name) for f in fields(self))).ljust(PAGE_SIZE, b"\0")

    @classmethod
    def unpack(cls, buf: bytes | bytearray | memoryview) -> "Page":
        return cls(*PAGE_STRUCT.unpack_from(buf, 0))

    def valid(self) -> bool:
        return self.magic == MAGIC and self.version == VERSION and self.mode == MODE_VIRTUAL and self.k_den > 0

    def record(self) -> "Segment | None":
        """The page record (the segment record of the current page state), or None when the
        page carries none. Pass it to ``real_to_virtual(..., page_record=)`` with the table
        records ``< nsegments`` of the same snapshot."""
        if self.anchor_realtime_coarse_ns == 0:
            return None
        return Segment(self.anchor_realtime_coarse_ns, self.anchor_virt_realtime_ns, self.k_num, self.k_den)


def v_mono(page: Page, real_mono_ns: int) -> int:
    return vt_vmono(page.v_base_ns, page.real_anchor_ns, page.k_num, page.k_den, real_mono_ns)


def v_realtime(page: Page, real_mono_ns: int) -> int:
    return v_mono(page, real_mono_ns) + page.rt_offset_ns


def real_deadline(page: Page, T: int, real_now_ns: int) -> int:
    """Capped t(T) for this page: min(t(T), real_now + 86,400 s). Raises at rate 0."""
    return vt_real_deadline(page.v_base_ns, page.real_anchor_ns, page.k_num, page.k_den, T, real_now_ns)


# ---- segments --------------------------------------------------------------------
class Segment(NamedTuple):
    real_realtime_start_ns: int
    virt_realtime_start_ns: int
    k_num: int
    k_den: int

    def pack(self) -> bytes:
        return SEG_STRUCT.pack(self.real_realtime_start_ns, self.virt_realtime_start_ns, self.k_num, self.k_den, 0)

    @classmethod
    def unpack(cls, buf: bytes | bytearray | memoryview, offset: int = 0) -> "Segment":
        return cls(*SEG_STRUCT.unpack_from(buf, offset)[:4])


def rate_span(d_ns: int, k_num: int, k_den: int) -> int:
    """floor(d * k_num / k_den) for d >= 0, in the split form the C side uses (no u64 overflow)."""
    return (d_ns // k_den) * k_num + ((d_ns % k_den) * k_num) // k_den


def sim_record0(coarse_ns: int, start_ns: int) -> Segment:
    """Record 0 in ``sim``: rate 0/1 from the last instant at or before the
    coarse sample that lies a whole number of seconds from ``RGYM_START``, so that
    ``D = real_start_0 - virt_start_0`` is a whole number of seconds (floor modulo: also for a
    start after the real date) and a file older than the episode keeps its nanoseconds."""
    return Segment(coarse_ns - (coarse_ns - start_ns) % NS, start_ns, 0, 1)


def segment_record(prev: Sequence[int] | None, coarse_ns: int, realtime_ns: int, tick_ns: int,
                   v_realtime_ns: int, k_num: int, k_den: int, *, jump: bool = False) -> Segment:
    """The record of a page state: rate ``k`` with virtual
    realtime ``v_realtime_ns`` at the instant the two real clocks were read (``coarse_ns``,
    ``realtime_ns``, back to back). ``prev`` is the record of the state before it (the last
    record of the table), or None; ``jump`` says the write moved virtual time forward.

    With ``lag = clamp(realtime - coarse, 0, tick)`` the state's line passes through
    ``(coarse + lag, v_realtime)`` with slope ``k``, and the record is a point of that line
    (rounded down, so that nothing it maps lands ahead of the clock, not even by 1 ns).

    - A rate change leaves virtual time continuous: the old and the new line meet at the
      instant of the write, and the record starts there, ``(coarse + lag, v_realtime)``.
      Stamps of the tick in progress stay on the old record, whose line is the lower one for
      them: no stamp is mapped a second time, none lands ahead of the clock.
    - A jump is preceded by two quiet ticks, so every stamp of its tick was taken after
      it: the record starts at the coarse instant, ``(coarse, v_realtime - ceil(lag * k))``,
      unless the jump is so small that this lies below the old line (then as a rate change).

    ``real_start`` never precedes ``prev.real_start`` (the record moves along its line) and
    ``virt_start`` never lies below ``prev.virt_start``."""
    lag = min(max(realtime_ns - coarse_ns, 0), tick_ns)
    fine = coarse_ns + lag

    def line(x: int) -> int:
        return v_realtime_ns - -(-(fine - x) * k_num // k_den) if x <= fine \
            else v_realtime_ns + rate_span(x - fine, k_num, k_den)

    if prev is None:
        return Segment(coarse_ns, line(coarse_ns), k_num, k_den)
    start = fine
    if jump and line(coarse_ns) >= prev[1] + rate_span(max(coarse_ns - prev[0], 0), prev[2], prev[3]):
        start = coarse_ns
    real = max(start, prev[0])
    return Segment(real, max(line(real), prev[1]), k_num, k_den)


def real_to_virtual(records: Sequence[Segment], t_ns: int, *, explicit: bool = False,
                    page_record: Sequence[int] | None = None) -> int:
    """Map a kernel timestamp to virtual realtime. The rules, in order:

    1. ``t == 0`` stays 0.
    2. ``explicit`` (decode of an explicit file time) and ``t >= real_start_0 + G``: ``t - D - G``.
    3. ``t <= real_start_0``: ``t - D`` (older than the episode: age preserved).
    4. a page record ``(A, AV, k_num, k_den)`` is given and ``t >= A``: ``AV + floor((t - A) * k)``.
    5. otherwise record ``i``, the last table record with ``real_start_i <= t``:
       ``v = virt_start_i + floor((t - real_start_i) * k_i)``; if record ``i`` has a successor
       (the next table record, or the page record after the last table record),
       ``v = min(v, successor.virt_start)``: a record never maps past the start of the next.
       (An earlier rule had ``successor.virt_start - 1``. That put every stamp taken under a hold
       1 ns before the hold instant, and moved a stamp taken under the creep by 1 ns when the
       next rate change came.)

    ``records`` are the valid table records 0..n-1 (Segments or plain 4-sequences) and
    ``page_record`` is ``Page.record()`` of the same page snapshot (None: table only)."""
    if t_ns == 0:
        return 0
    real0, virt0 = records[0][0], records[0][1]
    D = real0 - virt0
    if explicit and t_ns >= real0 + EXPLICIT_GAP_NS:
        return t_ns - D - EXPLICIT_GAP_NS
    if t_ns <= real0:
        return t_ns - D
    if page_record is not None and t_ns >= page_record[0]:
        return page_record[1] + rate_span(t_ns - page_record[0], page_record[2], page_record[3])
    i = bisect_right(records, t_ns, key=lambda r: r[0]) - 1
    real_i, virt_i, k_num, k_den = records[i][:4]
    v = virt_i + rate_span(t_ns - real_i, k_num, k_den)
    if i + 1 < len(records):
        v = min(v, records[i + 1][1])
    elif page_record is not None:
        v = min(v, page_record[1])
    return v


def virtual_to_explicit(records: Sequence[Segment], v_ns: int) -> int:
    """Encoding of a caller-supplied virtual time (an explicit file time) as a stored timestamp.
    Unaffected by the page record: the decode (rules 2 and 3 of ``real_to_virtual``) runs before the page
    record and the table are looked at, so the round trip stays exact and independent of jumps."""
    real0, virt0 = records[0][0], records[0][1]
    D = real0 - virt0
    if v_ns <= virt0:
        return v_ns + D
    sec, nsec = divmod(v_ns + D + EXPLICIT_GAP_NS, NS)
    return min(sec, EXPLICIT_MAX_SEC) * NS + nsec


def read_segments(path: Path | str, nsegments: int) -> list[Segment]:
    """Records 0..nsegments-1 of a segment file."""
    with open(path, "rb") as f:
        buf = f.read(nsegments * SEG_SIZE)
    return [Segment.unpack(buf, i * SEG_SIZE) for i in range(len(buf) // SEG_SIZE)]


class TableError(ValueError):
    """A saved table cannot be started from: it is not a whole number of records within the
    table's capacity, or the host's real clock is behind its last record."""


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    """``os.pwrite`` until every byte is on file (one call may write less than it was given)."""
    view = memoryview(data)
    while view:
        n = os.pwrite(fd, view, offset)
        view, offset = view[n:], offset + n


# ---- initial values ----------------------------------------------------------------
def initial_values(mode: str, *, start_ns: int | None = None, short_wait_ns: int,
                   clocks: Clocks | None = None) -> dict:
    """Keyword arguments for ``PageWriter`` at clock start, sampled back to back.

    ``sim``: rate 0/1 (hold ``boot``), V_realtime = ``start_ns``; segment 0 is ``sim_record0``:
    ``{coarse R0 - (coarse R0 - S) mod 1 s, S, 0, 1}`` (a whole-second real-to-virtual offset).
    ``real``: rate 1/1, V equal to the real clocks; segment 0 is the identity ``{coarse R0, coarse R0, 1, 1}``.
    The initial page record is segment 0 in both modes."""
    ck = clocks or Clocks()
    c, r0, t0 = ck.coarse(), ck.realtime(), ck.mono()
    if mode == "sim":
        if start_ns is None:
            raise ValueError("sim needs start_ns")
        rt_offset, k, seg0 = start_ns - t0, (0, 1), sim_record0(c, start_ns)
    elif mode == "real":
        rt_offset, k, seg0 = r0 - t0, (1, 1), Segment(c, c, 1, 1)
    else:
        raise ValueError(f"mode must be 'real' or 'sim', got {mode!r}")
    return dict(v_base_ns=t0, real_anchor_ns=t0, rt_offset_ns=rt_offset, k=k,
                short_wait_ns=short_wait_ns, seg0=seg0)


# ---- writer ----------------------------------------------------------------------
class PageWriter:
    """Creates the page and the segment file and owns every later write (clock only, one thread).

    Seqlock protocol: ``seq`` odd, sample the real clocks, store the fields (one aligned
    ``pack_into`` each), ``seq`` even. Every value is computed and range-checked before the
    first store, so a refused write leaves the page untouched.

    The page record. Every jump and rate change stores, in its seqlock section, the
    segment record of the new state (``segment_record`` from clocks sampled inside the section).
    Appending to the table is sealing that record: it is written in full, then a second short
    section raises ``nsegments``. Between the two a reader maps through the page record, so
    nothing is ever missing.

    Thinning hooks for the caller: ``segment_due()`` says whether a jump or rate
    change appends now; if not, the caller keeps its own pending flag and arms a timer at
    ``segment_timer_ns`` (CLOCK_MONOTONIC) that calls ``append_segment()``. Thinning defers a
    record, it never drops one: a page record that is still unsealed when the next page write
    replaces it is sealed first, because stamps have been mapped through it and must keep
    their value.

    Restart. Running processes map the page and the segment file once and never
    re-open them, so a restarted clock takes both over in place: the page file is created
    (``now.tmp``, rename) only when there is none of full size, the segment file is never
    truncated (a shorter one is only extended). The new page state is written over the old
    page in one seqlock section; an odd ``seq`` left by a writer that died inside its section
    is completed by that write (``repaired``). With ``adopt_table`` (real mode) the table of
    an earlier real-mode page is kept: the old page record is sealed if it was not, and the
    new one is appended, so every stamp keeps the value it had. Otherwise (sim, where a
    restart is an infra failure, or no usable table) record 0 is rewritten in place.

    Start from a time state (``table``: the body ``table()`` gave an earlier clock, on this
    host or another). The saved records are written from offset 0 and the record of this
    writer's first state is appended after them, exactly as for an adopted table; ``seg0`` is
    not used, record 0 is the saved one. For a stamp ``t`` earlier than the new record's start
    the mapping is then ``min(what the saved table gave, the new record's virt_start)``. The
    caller starts the page at the saved virtual time or later, and a table never maps a stamp
    ahead of its clock, so every stamp taken up to the save keeps its value; a table saved at
    rate 0 (under a hold) keeps the value of every stamp before the new start. A stamp taken
    between the save and this start reads the saved instant at most. The host's coarse clock
    must not be behind the last saved record: stamps taken from now on would fall among the
    saved records (``TableError``, before a record or the page is written). A table the writer
    adopts from a live page (``adopt_table``) comes first: it is the newer one, and ``table``
    is not used.
    """

    def __init__(self, vtime_dir: Path | str, *, v_base_ns: int, real_anchor_ns: int, rt_offset_ns: int,
                 k: tuple[int, int], short_wait_ns: int, seg0: Segment | None = None,
                 clocks: Clocks | None = None, adopt_table: bool = False, table: bytes | None = None) -> None:
        if table is not None and not (0 < len(table) <= SEG_TABLE_MAX * SEG_SIZE and len(table) % SEG_SIZE == 0):
            raise TableError(f"a saved table is 1..{SEG_TABLE_MAX} records of {SEG_SIZE} bytes, got {len(table)} bytes")
        self._clocks = ck = clocks or Clocks()
        self.dir = Path(vtime_dir)
        self.page_path = self.dir / PAGE_NAME
        self.seg_path = self.dir / SEG_NAME
        self._k_num, self._k_den = reduce_rate(k)
        self._v_base, self._anchor, self._rt_offset = v_base_ns, real_anchor_ns, rt_offset_ns
        self._short_wait = short_wait_ns
        self._seq = self._epoch = self._nseg = 0
        self.segments_full = False
        self._mm: mmap.mmap | None = None
        self.adopted = False                        # an existing page file was taken over in place
        self.repaired = False                       # ... and its seq was odd
        self.adopted_segments = 0                   # table records kept from the earlier clock
        self.restored_segments = 0                  # table records written from a saved table (a time state)

        # Segment file first: the page that points at a record must not be visible before it.
        self._seg_fd = os.open(self.seg_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
        os.fchmod(self._seg_fd, 0o644)
        if os.fstat(self._seg_fd).st_size < SEG_FILE_SIZE:
            os.ftruncate(self._seg_fd, SEG_FILE_SIZE)  # no reader maps a file this short
        page_fd, old = self._open_old_page()
        prev = self._adoptable_table(old) if adopt_table and old is not None else None
        c, f, m = ck.coarse(), ck.realtime(), ck.mono()
        v_rt = self.v_mono(m) + self._rt_offset
        if prev is None and table is not None:
            # A start from a time state: the saved records as they were, then (below) the record of
            # this state. Record 0 is the saved one, so D and every explicit time stay what they were.
            prev = Segment.unpack(table, len(table) - SEG_SIZE)
            if c < prev.real_realtime_start_ns:
                self.close()
                if page_fd is not None:
                    os.close(page_fd)
                raise TableError(f"the host's real clock ({iso(c)}) is behind the last record of the saved table "
                                 f"({iso(prev.real_realtime_start_ns)})")
            _pwrite_all(self._seg_fd, table, 0)
            self._nseg = self.restored_segments = len(table) // SEG_SIZE
            rec = segment_record(prev, c, f, ck.tick_ns, v_rt, self._k_num, self._k_den)
        elif prev is None:
            rec = seg0 if seg0 is not None else segment_record(None, c, f, ck.tick_ns, v_rt, self._k_num, self._k_den)
            os.pwrite(self._seg_fd, rec.pack(), 0)
            self._nseg = 1                          # record 0 exists in both modes
        else:
            self._nseg = old.nsegments
            self.adopted_segments = old.nsegments
            pr = old.record()                       # the old page record, sealed if the table does not end with it
            if pr is not None and pr != prev and pr.real_realtime_start_ns >= prev.real_realtime_start_ns \
                    and pr.virt_realtime_start_ns >= prev.virt_realtime_start_ns and self._nseg < SEG_FULL_COUNT:
                os.pwrite(self._seg_fd, pr.pack(), self._nseg * SEG_SIZE)
                self._nseg, prev = self._nseg + 1, pr
            rec = segment_record(prev, c, f, ck.tick_ns, v_rt, self._k_num, self._k_den)
        self._rec, self._rec_sealed = rec, True     # the page record, and whether the table holds it
        if prev is not None:
            if self._nseg < SEG_FULL_COUNT:
                os.pwrite(self._seg_fd, rec.pack(), self._nseg * SEG_SIZE)   # beyond the old nsegments
                self._nseg += 1
            else:
                self.segments_full, self._rec_sealed = True, False
        self._last_append_mono, self._last_append_offset, self._last_append_rt_minus_mono = m, v_rt - f, f - m

        if page_fd is None:
            tmp = self.dir / (PAGE_NAME + ".tmp")
            fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o644)
            try:
                os.fchmod(fd, 0o644)
                os.write(fd, self.page().pack())
                os.rename(tmp, self.page_path)      # created once; updated in place from here on
                self._mm = mmap.mmap(fd, PAGE_SIZE)
            finally:
                os.close(fd)
            return
        try:
            os.fchmod(page_fd, 0o644)
            self._mm = mmap.mmap(page_fd, PAGE_SIZE)
        finally:
            os.close(page_fd)
        self.adopted = True
        self._seq = _U32.unpack_from(self._mm, _OFF_SEQ)[0]
        self.repaired = bool(self._seq & 1)
        if old is not None and old.valid():
            self._epoch = (old.epoch + 1) & _M32    # the time function changed for every reader of this page
        if not self.repaired:
            self._seq_step()                        # odd
        try:
            self._mm[:PAGE_SIZE] = self.page().pack()   # every field, seq unchanged (odd)
        finally:
            self._seq_step()                        # even

    def _open_old_page(self) -> tuple[int | None, Page | None]:
        """An existing page file of full size, open read-write, and its fields as they are (None:
        no such file, or one too short for any reader to have mapped: it is replaced as new)."""
        try:
            fd = os.open(self.page_path, os.O_RDWR | os.O_CLOEXEC)
        except FileNotFoundError:
            return None, None
        if os.fstat(fd).st_size < PAGE_SIZE:
            os.close(fd)
            return None, None
        return fd, Page.unpack(os.pread(fd, PAGE_STRUCT.size, 0))

    def _adoptable_table(self, old: Page) -> Segment | None:
        """The last record of the old table when the old page is a real-mode page (rate 1/1,
        record 0 the identity) with a table in range; None otherwise."""
        if not (old.valid() and (old.k_num, old.k_den) == (1, 1) and 1 <= old.nsegments <= SEG_FULL_COUNT):
            return None
        rec0 = Segment.unpack(os.pread(self._seg_fd, SEG_SIZE, 0))
        last = Segment.unpack(os.pread(self._seg_fd, SEG_SIZE, (old.nsegments - 1) * SEG_SIZE))
        if rec0.real_realtime_start_ns != rec0.virt_realtime_start_ns or rec0[2:] != (1, 1) or last.k_den == 0:
            return None
        return last

    # -- state ------------------------------------------------------------------
    def page(self) -> Page:
        """The writer's cached copy of the fields (equal to the page between writes)."""
        return Page(MAGIC, VERSION, self._seq, MODE_VIRTUAL, self._v_base, self._anchor, self._rt_offset,
                    self._k_num, self._k_den, self._epoch, self._nseg, self._short_wait,
                    self._rec.real_realtime_start_ns, self._rec.virt_realtime_start_ns)

    @property
    def k(self) -> tuple[int, int]:
        return self._k_num, self._k_den

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def nsegments(self) -> int:
        return self._nseg

    @property
    def rt_offset_ns(self) -> int:
        return self._rt_offset

    @property
    def clocks(self) -> Clocks:
        return self._clocks

    def v_mono(self, real_mono_ns: int) -> int:
        return vt_vmono(self._v_base, self._anchor, self._k_num, self._k_den, real_mono_ns)

    def now(self) -> tuple[int, int]:
        """(vmono_ns, v_realtime_ns) at this instant."""
        v = self.v_mono(self._clocks.mono())
        return v, v + self._rt_offset

    def segments(self) -> list[Segment]:
        return read_segments(self.seg_path, self._nseg)

    def table(self) -> bytes:
        """The table in one piece, as a later clock needs it to reproduce every mapping
        (``GET /time_state/segments``): the sealed records in order, then the page record when
        the table does not end with it, ``SEG_SIZE`` bytes each. ``real_to_virtual`` over these
        records alone equals ``file_time`` for every stamp: the page record, where it is not
        the last table record, starts no earlier than that record and bounds it from above, which
        is what being its successor in a table means."""
        size = self._nseg * SEG_SIZE
        buf = bytearray()
        while len(buf) < size:
            chunk = os.pread(self._seg_fd, size - len(buf), len(buf))
            if not chunk:
                raise OSError(f"{self.seg_path}: ends before record {self._nseg}")
            buf += chunk
        if not self._rec_sealed:
            buf += self._rec.pack()
        return bytes(buf)

    @property
    def page_record(self) -> Segment:
        """The segment record of the current page state (what the page's two anchor fields and
        its rate say)."""
        return self._rec

    @property
    def page_record_sealed(self) -> bool:
        """True when the table's last record is the page record."""
        return self._rec_sealed

    def tick_taken(self) -> bool:
        """True while the page record starts later than the coarse clock reads now: a rate
        change earlier in this very tick put its record at the instant of its write. A jump
        now could not start its own record at the coarse instant, and files stamped in the
        rest of the tick would map to before the jump. The caller lets the tick pass first."""
        return self._rec.real_realtime_start_ns > self._clocks.coarse()

    def file_time(self, t_ns: int, *, explicit: bool = False) -> int:
        """A kernel stamp mapped as a reader of this page maps it now."""
        return real_to_virtual(self.segments(), t_ns, explicit=explicit, page_record=self._rec)

    # -- page writes ---------------------------------------------------------------
    def rewrite(self, *, k: tuple[int, int], target_vmono_ns: int | None, append_segment: bool) -> tuple[int, int]:
        """Jump and/or rate change in one seqlock section.

        The real clocks are sampled inside the section; ``v_base = max(target_vmono_ns or 0,
        V_old(sample))``, so virtual time never steps back. ``epoch += 1``. The page record of
        the new state is stored in the same section; with ``append_segment`` it is then sealed
        into the table (``nsegments`` is raised in a second section, after the record is on
        file). Returns ``(real_anchor_ns, v_base_ns)``."""
        k_num, k_den = reduce_rate(k)
        target = target_vmono_ns or 0
        epoch = (self._epoch + 1) & _M32
        mm, ck = self._mm, self._clocks
        if not self._rec_sealed:
            self._seal()                                             # the outgoing page record stays on file
        self._seq_step()                                             # odd
        try:
            r = ck.mono()
            c, f = ck.coarse(), ck.realtime()
            v_old = self.v_mono(r)
            base = max(target, v_old)
            rec = segment_record(self._rec, c, f, ck.tick_ns, base + self._rt_offset, k_num, k_den, jump=base > v_old)
            _I64.pack(base), _I64.pack(r), rec.pack()                # range checks: nothing is stored if one fails
            _I64.pack_into(mm, _OFF_V_BASE, base)
            _I64.pack_into(mm, _OFF_ANCHOR, r)
            _U32.pack_into(mm, _OFF_K_NUM, k_num)
            _U32.pack_into(mm, _OFF_K_DEN, k_den)
            _U32.pack_into(mm, _OFF_EPOCH, epoch)
            _I64.pack_into(mm, _OFF_A_REAL, rec.real_realtime_start_ns)
            _I64.pack_into(mm, _OFF_A_VIRT, rec.virt_realtime_start_ns)
            self._v_base, self._anchor, self._k_num, self._k_den = base, r, k_num, k_den
            self._epoch, self._rec, self._rec_sealed = epoch, rec, False
        finally:
            self._seq_step()                                         # even
        if append_segment:
            self._seal(r, f, base + self._rt_offset)
        return r, base

    def append_segment(self) -> bool:
        """Deferred append: seal the page record into the table, so stamps taken since
        the last page write keep their mapping when the page moves on. Thinning is the caller's
        decision. Returns False once the table is full."""
        return self._seal()

    def reanchor(self) -> bool:
        """The host's CLOCK_REALTIME stepped against CLOCK_MONOTONIC (the ``step`` timer): the
        page record no longer says where stamps taken from now on belong. Seal it as it is (it
        holds for the stamps taken before the step), then take a new page record for the
        unchanged page state from fresh samples and seal that too, thinning bypassed.
        Returns False once the table is full (the page record is renewed all the same)."""
        self._seal()
        mm, ck = self._mm, self._clocks
        self._seq_step()
        try:
            m = ck.mono()
            c, f = ck.coarse(), ck.realtime()
            v_rt = self.v_mono(m) + self._rt_offset
            rec = segment_record(self._rec, c, f, ck.tick_ns, v_rt, self._k_num, self._k_den)
            rec.pack()
            _I64.pack_into(mm, _OFF_A_REAL, rec.real_realtime_start_ns)
            _I64.pack_into(mm, _OFF_A_VIRT, rec.virt_realtime_start_ns)
            self._rec, self._rec_sealed = rec, False
        finally:
            self._seq_step()
        return self._seal(m, f, v_rt)

    def _seq_step(self) -> None:
        self._seq = (self._seq + 1) & _M32
        _U32.pack_into(self._mm, _OFF_SEQ, self._seq)

    # -- segments ---------------------------------------------------------------------
    def segment_due(self, target_vmono_ns: int | None = None, k: tuple[int, int] | None = None) -> bool:
        """Thinning rule for a jump (to ``target_vmono_ns``) or rate change (to ``k``) happening
        now: append if the rate goes to or from 0 (every hold and release has its record),
        if the last append is >= 1 s old, or if the virtual offset (V_realtime - real realtime)
        moved by >= 1 s since it."""
        if k is not None and (int(k[0]) == 0) != (self._k_num == 0):
            return True
        m = self._clocks.mono()
        if m - self._last_append_mono >= SEG_THIN_NS:
            return True
        v = max(target_vmono_ns or 0, self.v_mono(m))
        return abs(v + self._rt_offset - self._clocks.realtime() - self._last_append_offset) >= SEG_THIN_NS

    @property
    def segment_timer_ns(self) -> int:
        """CLOCK_MONOTONIC instant of the deferred-append timer: last append + 1 s."""
        return self._last_append_mono + SEG_THIN_NS

    @property
    def last_append_mono_ns(self) -> int:
        return self._last_append_mono

    @property
    def last_append_rt_minus_mono_ns(self) -> int:
        """CLOCK_REALTIME - CLOCK_MONOTONIC sampled at the last append (reference of the step timer)."""
        return self._last_append_rt_minus_mono

    def _seal(self, mono_ns: int | None = None, realtime_ns: int | None = None, v_realtime_ns: int | None = None) -> bool:
        """Make the page record the last record of the table. The three samples (taken together
        by the caller, or here) become the thinning and step-timer references. False when the
        table is at 95 % of capacity."""
        if self._nseg >= SEG_FULL_COUNT:
            self.segments_full = True
            return False
        if self._rec_sealed:
            return True                                              # the table already ends with it
        os.pwrite(self._seg_fd, self._rec.pack(), self._nseg * SEG_SIZE)        # in full, before nsegments covers it
        nseg = self._nseg + 1
        self._seq_step()
        try:
            _U32.pack_into(self._mm, _OFF_NSEG, nseg)
            self._nseg = nseg
        finally:
            self._seq_step()
        self._rec_sealed = True
        if mono_ns is None:
            realtime_ns, mono_ns = self._clocks.realtime(), self._clocks.mono()
            v_realtime_ns = self.v_mono(mono_ns) + self._rt_offset
        self._last_append_mono = mono_ns
        self._last_append_offset = v_realtime_ns - realtime_ns
        self._last_append_rt_minus_mono = realtime_ns - mono_ns
        return True

    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None
        if self._seg_fd >= 0:
            os.close(self._seg_fd)
            self._seg_fd = -1


# ---- reader ----------------------------------------------------------------------
class PageReader:
    """Read-only seqlock reader of the page. ``now()`` is the whole interface the gate needs."""

    SPIN = 128                                     # failed attempts before yielding per retry
    STUCK_NS = 100_000_000                         # then fall back to the last good snapshot

    def __init__(self, path: Path | str = Path(PAGE_PATH), *, mono: Callable[[], int] = real_mono_ns) -> None:
        self.path = Path(path)
        self._mono = mono
        self.seq_stuck = 0
        self._last: Page | None = None
        self._stuck_seq = 0                        # odd seq that already cost one 100 ms bound (0: none)
        fd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            if os.fstat(fd).st_size < PAGE_SIZE:
                raise PageError(f"{self.path}: shorter than {PAGE_SIZE} bytes")
            self._mm = mmap.mmap(fd, PAGE_SIZE, prot=mmap.PROT_READ)
        finally:
            os.close(fd)
        self.read()                                # fail early on an invalid page

    def read(self) -> tuple[Page, int]:
        """A consistent page and the real CLOCK_MONOTONIC sampled while it was current. A page
        whose seq stays odd costs the 100 ms bound once: while it shows the same odd seq, later
        reads return the last good snapshot at once (as the shim does)."""
        mm, mono = self._mm, self._mono
        tries, t_start = 0, 0
        while True:
            s1 = _U32.unpack_from(mm, _OFF_SEQ)[0]
            if s1 & 1 and s1 == self._stuck_seq and self._last is not None:
                self.seq_stuck += 1
                return self._last, mono()
            if not s1 & 1:
                raw = mm[:PAGE_STRUCT.size]        # copy the fields
                r = mono()                         # real clock inside the retry loop, after the copy
                if _U32.unpack_from(mm, _OFF_SEQ)[0] == s1:
                    page = Page.unpack(raw)
                    if page.seq == s1:
                        if not page.valid():
                            raise PageError(f"{self.path}: invalid page (magic/version/mode/k_den)")
                        self._last = page
                        return page, r
            tries += 1
            if tries == 1:
                t_start = time.monotonic_ns()
            elif tries > self.SPIN:
                os.sched_yield() if hasattr(os, "sched_yield") else time.sleep(0)
                if time.monotonic_ns() - t_start > self.STUCK_NS:
                    if self._last is None:
                        raise PageError(f"{self.path}: seqlock stuck and no earlier snapshot")
                    s1 = _U32.unpack_from(mm, _OFF_SEQ)[0]
                    self._stuck_seq = s1 if s1 & 1 else 0
                    self.seq_stuck += 1
                    return self._last, mono()

    def snapshot(self) -> Page:
        return self.read()[0]

    def now(self) -> tuple[int, int]:
        """(vmono_ns, v_realtime_ns)."""
        page, r = self.read()
        v = v_mono(page, r)
        return v, v + page.rt_offset_ns

    def close(self) -> None:
        self._mm.close()


def read_now(path: Path | str = Path(PAGE_PATH)) -> tuple[int, int]:
    """One-shot ``(vmono_ns, v_realtime_ns)`` for tools that read the page once."""
    reader = PageReader(path)
    try:
        return reader.now()
    finally:
        reader.close()
