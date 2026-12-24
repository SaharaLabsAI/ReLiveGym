#ifndef VTIME_PROTO_H
#define VTIME_PROTO_H
#include <stddef.h>
#include <stdint.h>

#define VT_PAGE_PATH        "/run/vtime/now"
#define VT_SEG_PATH         "/run/vtime/segments"
#define VT_SOCK_PATH        "/run/vtime/sock"

#define VT_MAGIC            0x4D49544F
#define VT_VERSION          1
#define VT_MODE_VIRTUAL     1
#define VT_PAGE_SIZE        128
/* bytes 0..79 of the page carry fields (all written under the seqlock), 80..127 are zero;
   the two offsets are those of anchor_realtime_coarse_ns and anchor_virt_realtime_ns */
#define VT_PAGE_USED        80
#define VT_PAGE_OFF_ANCHOR_REAL 64
#define VT_PAGE_OFF_ANCHOR_VIRT 72
#define VT_SEG_SIZE         32
#define VT_SEG_CAP          1048576
#define VT_MSG_SIZE         32

#define VT_OP_WAIT          1
#define VT_OP_CANCEL        2
#define VT_OP_WAKE          3

#define VT_KIND_UNKNOWN         0
#define VT_KIND_SLEEP           1
#define VT_KIND_CLOCK_NANOSLEEP 2
#define VT_KIND_POLL            3
#define VT_KIND_SELECT          4
#define VT_KIND_EPOLL           5
#define VT_KIND_COND            6
#define VT_KIND_SEM             7
#define VT_KIND_FUTEX           8
#define VT_KIND_TIMER           9
#define VT_KIND_CLASS_MASK      0xFF
#define VT_KIND_SHORT           0x80000000

#define VT_EXPLICIT_GAP_S       3155760000

struct vt_page {
    uint32_t magic, version, seq, mode;
    int64_t  v_base_ns, real_anchor_ns, rt_offset_ns;
    uint32_t k_num, k_den, epoch, nsegments;
    int64_t  short_wait_ns;
    /* The page record: the segment record of the current page state,
       {anchor_realtime_coarse_ns, anchor_virt_realtime_ns, k_num, k_den}. A kernel file stamp
       t >= anchor_realtime_coarse_ns maps through it, whatever the segment table holds. Written
       in the seqlock section of every jump and rate change. anchor_realtime_coarse_ns == 0 means
       the page carries no page record (map with the table alone). */
    int64_t  anchor_realtime_coarse_ns, anchor_virt_realtime_ns;
    uint8_t  reserved[48];
};
struct vt_seg { int64_t real_realtime_start_ns, virt_realtime_start_ns; uint32_t k_num, k_den; uint64_t reserved; };
struct vt_msg { uint32_t op, kind; uint64_t id; int64_t deadline_vmono_ns; uint32_t pid, tid; };

_Static_assert(sizeof(struct vt_page) == VT_PAGE_SIZE, "page");
_Static_assert(offsetof(struct vt_page, anchor_realtime_coarse_ns) == VT_PAGE_OFF_ANCHOR_REAL, "page anchor");
_Static_assert(offsetof(struct vt_page, anchor_virt_realtime_ns) == VT_PAGE_OFF_ANCHOR_VIRT, "page anchor");
_Static_assert(offsetof(struct vt_page, reserved) == VT_PAGE_USED, "page used");
_Static_assert(sizeof(struct vt_seg)  == VT_SEG_SIZE,  "seg");
_Static_assert(sizeof(struct vt_msg)  == VT_MSG_SIZE,  "msg");
#endif
