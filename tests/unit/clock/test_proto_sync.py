"""shim/src/vtime_proto.h and rgym.clock.protocol carry the same constants."""
import re
import struct
from pathlib import Path

from rgym.clock import protocol

HEADER = Path(__file__).resolve().parents[3] / "shim" / "src" / "vtime_proto.h"
DEFINE = re.compile(r"^#define\s+VT_(\w+)\s+(\S+)\s*$", re.M)


def _defines():
    out = {}
    for name, raw in DEFINE.findall(HEADER.read_text()):
        out[name] = raw[1:-1] if raw.startswith('"') else int(raw, 0)
    return out


def test_every_define_matches_protocol():
    defs = _defines()
    assert len(defs) == HEADER.read_text().count("#define VT_")      # nothing skipped by the regex
    assert sum(isinstance(v, int) for v in defs.values()) == len(defs) - 3    # all but the three paths
    for name, value in defs.items():
        assert getattr(protocol, name) == value, name


def test_protocol_has_no_constant_missing_from_the_header():
    defs = _defines()
    mirrored = {n for n in vars(protocol)
                if n.isupper() and n.split("_")[0] in {"OP", "KIND", "MAGIC", "VERSION", "MODE", "PAGE", "SEG", "MSG", "SOCK", "EXPLICIT"}}
    extra = mirrored - set(defs) - {"OP_NAMES", "KIND_NAMES", "PAGE_STRUCT", "SEG_STRUCT", "MSG_STRUCT"}
    assert not extra, extra


def test_struct_sizes_and_layout_match_the_header_structs():
    assert protocol.PAGE_STRUCT.size == protocol.PAGE_USED == 80 <= protocol.PAGE_SIZE
    assert protocol.SEG_STRUCT.size == protocol.SEG_SIZE
    assert protocol.MSG_STRUCT.size == protocol.MSG_SIZE
    # field offsets the C structs give with natural alignment
    assert struct.calcsize("<IIII") == 16 and struct.calcsize("<IIIIqqq") == 40 and struct.calcsize("<IIIIqqqIIII") == 56
    assert struct.calcsize("<IIQ") == 16 and struct.calcsize("<IIQq") == 24
    # the page record: two i64 right after short_wait_ns, at the offsets the header asserts
    assert protocol.PAGE_STRUCT.format == "<IIIIqqqIIIIqqq"
    assert struct.calcsize("<IIIIqqqIIIIq") == 64 == protocol.PAGE_OFF_ANCHOR_REAL
    assert struct.calcsize("<IIIIqqqIIIIqq") == 72 == protocol.PAGE_OFF_ANCHOR_VIRT
    text = HEADER.read_text()
    members = re.search(r"struct vt_page \{(.*?)\n\};", text, re.S).group(1)
    members = re.sub(r"/\*.*?\*/", "", members, flags=re.S)                    # comments out
    assert [m.strip() for m in members.split(";") if m.strip()] == [
        "uint32_t magic, version, seq, mode", "int64_t  v_base_ns, real_anchor_ns, rt_offset_ns",
        "uint32_t k_num, k_den, epoch, nsegments", "int64_t  short_wait_ns",
        "int64_t  anchor_realtime_coarse_ns, anchor_virt_realtime_ns", "uint8_t  reserved[48]"]
    for field, define in (("anchor_realtime_coarse_ns", "VT_PAGE_OFF_ANCHOR_REAL"),
                          ("anchor_virt_realtime_ns", "VT_PAGE_OFF_ANCHOR_VIRT"), ("reserved", "VT_PAGE_USED")):
        assert f"_Static_assert(offsetof(struct vt_page, {field}) == {define}," in text


def test_kind_names_cover_every_kind_class():
    classes = {v for n, v in _defines().items() if n.startswith("KIND_") and n not in ("KIND_CLASS_MASK", "KIND_SHORT")}
    assert set(protocol.KIND_NAMES) == classes
    assert protocol.kind_name(protocol.KIND_EPOLL | protocol.KIND_SHORT) == "epoll"
    assert protocol.kind_short(protocol.KIND_EPOLL | protocol.KIND_SHORT) and not protocol.kind_short(protocol.KIND_EPOLL)
    assert protocol.SLICE_KINDS == {protocol.KIND_COND, protocol.KIND_SEM, protocol.KIND_FUTEX}
