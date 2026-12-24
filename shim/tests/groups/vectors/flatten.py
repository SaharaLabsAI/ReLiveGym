#!/usr/bin/env python3
"""Flatten src/rgym/clock/testdata/wire_vectors.json into one record per line
for vectors.c. Integers are printed in full, so the C side needs no JSON parser."""
import json
import sys

PAGE_FIELDS = ["magic", "version", "seq", "mode", "v_base_ns", "real_anchor_ns", "rt_offset_ns",
               "k_num", "k_den", "epoch", "nsegments", "short_wait_ns",
               "anchor_realtime_coarse_ns", "anchor_virt_realtime_ns"]
MSG_FIELDS = ["op", "kind", "id", "deadline_vmono_ns", "pid", "tid"]

v = json.load(open(sys.argv[1]))
assert v["version"] == 1
for e in v["time"]:
    print("time", e["v_base_ns"], e["real_anchor_ns"], e["k_num"], e["k_den"], e["real_mono_ns"], e["vmono_ns"])
for e in v["deadline"]:
    print("deadline", e["v_base_ns"], e["real_anchor_ns"], e["k_num"], e["k_den"], e["T"], e["real_now_ns"],
          e["real_deadline_ns"])
for r in v["segments"]["records"]:
    print("seg", *r)
for e in v["segments"]["r2v"]:
    print("r2v", e["t_ns"], e["v_ns"])
for e in v["segments"]["explicit"]:
    print("explicit", e["v_ns"], e["t_ns"])
# `mapping`: each case is a table of its own, with or without a page record
for m in v["mapping"]:
    print("case", m["name"])
    for r in m["records"]:
        print("seg", *r)
    if m["page_record"] is not None:
        print("pagerec", *m["page_record"])
    for e in m["r2v"]:
        print("r2v", e["t_ns"], e["v_ns"])
    for e in m["explicit"]:
        print("explicit", e["v_ns"], e["t_ns"])
for e in v["page"]:
    print("page", e["hex"], *[e["fields"][f] for f in PAGE_FIELDS])
for e in v["message"]:
    print("message", e["hex"], *[e["fields"][f] for f in MSG_FIELDS])
