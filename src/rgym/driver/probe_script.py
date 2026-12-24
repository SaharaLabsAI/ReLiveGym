"""Differential probe, agent side.

This file is not imported by the harness at run time: `rgym.driver.probe`
reads its source and runs it in `main` as `agent` with

    python3 -c <this file>

so it must stay standard-library only and run on the agent image's Python
(Debian bookworm, 3.11). It prints one JSON line per observation,

    {"sec": <section>, "key": <name>, "cls": <class>, "val": <value>}

with `cls` one of
    exact    must be identical in a real and a sim episode
    time     a clock reading (differs by construction)
    world    content served by the world (differs by construction)
    episode  per-episode randomness or addressing (subnet, serials)

An observation that fails is reported as the exception's class name in
place of its value, so a probe never dies half-way and a failure on one
side only shows up as a difference. Section names given on the command
line restrict the run (used by the unit tests); the default is all of them:
the fourteen core sections in order, then `filetimes` and
`proctimes` (file stamps and the process times of /proc).
"""

import errno
import hashlib
import http.client
import json
import os
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import time

HOST = "echo.example"               # a listed host of the smoke world
UNLISTED = "unlisted.example"       # a name no route lists
OUTSIDE = ("1.1.1.1", 443)          # an address outside the episode
PIN_DIRS = ()                       # the CLI image's pin directories: rgym.driver.probe.script_source fills them in
DIRS = ("/run/vtime", "/run/trust", *PIN_DIRS, "/etc/rgym")
SIZED = ("/run/vtime/now", "/run/vtime/segments")       # the only sizes that are compared
NET_TIMEOUT_S = 30
# Files of the image (older than any episode) and files written while the
# container boots (Docker's own three, then /usr/local/sbin/boot's).
IMAGE_FILES = ("/bin/ls", "/usr/bin/python3", "/etc/debian_version", "/usr/lib/os-release", "/etc/passwd",
               "/usr/local/lib/libvtime.so", "/usr/local/sbin/boot")
BOOT_FILES = ("/etc/hostname", "/etc/hosts", "/etc/resolv.conf", "/etc/ld.so.preload",
              "/usr/local/share/ca-certificates/local-root.crt", "/run/boot-complete")
DAY_S = 86400

# Linux clock ids by number: Python's `time` module does not name all of them.
CLOCKS = (("realtime", 0), ("monotonic", 1), ("process_cputime", 2), ("thread_cputime", 3),
          ("monotonic_raw", 4), ("realtime_coarse", 5), ("monotonic_coarse", 6),
          ("boottime", 7), ("tai", 11))

OIDS = {
    "1.2.840.10045.4.3.2": "ecdsa-with-SHA256", "1.2.840.10045.4.3.3": "ecdsa-with-SHA384",
    "1.2.840.113549.1.1.11": "sha256WithRSAEncryption", "1.3.101.112": "Ed25519",
    "1.2.840.10045.2.1": "EC", "1.2.840.113549.1.1.1": "RSA",
    "1.2.840.10045.3.1.7": "P-256", "1.3.132.0.34": "P-384",
}


def emit(sec, key, cls, val):
    sys.stdout.write(json.dumps({"sec": sec, "key": key, "cls": cls, "val": val}) + "\n")


def name_of(exc):
    return type(exc).__name__


def read_text(path):
    with open(path, "r", errors="replace") as f:
        return f.read()


# ------------------------------------------------------------ pure helpers

def parse_mountinfo(text):
    """[(mount point, fstype, per-mount options)], sorted. Mount source, root
    and super options are left out: they carry per-container ids."""
    out = []
    for line in text.splitlines():
        f = line.split(" ")
        if "-" not in f or len(f) < 7:
            continue
        out.append((f[4], f[f.index("-") + 1], f[5]))
    return sorted(out)


def mapped_files(text):
    """Sorted distinct basenames of the file-backed mappings of a maps file."""
    names = set()
    for line in text.splitlines():
        f = line.split(None, 5)
        if len(f) == 6 and f[5].startswith("/"):
            names.add(os.path.basename(f[5]))
    return sorted(names)


def _tlv(buf, pos):
    """One DER element at `pos`: (tag, value start, value end)."""
    tag, n = buf[pos], buf[pos + 1]
    pos += 2
    if n & 0x80:
        k = n & 0x7F
        n = int.from_bytes(buf[pos:pos + k], "big")
        pos += k
    return tag, pos, pos + n


def _children(buf, start, end):
    out = []
    while start < end:
        tag, s, e = _tlv(buf, start)
        out.append((tag, s, e))
        start = e
    return out


def _oid(raw):
    parts = [min(raw[0] // 40, 2)]
    parts.append(raw[0] - 40 * parts[0])
    val = 0
    for byte in raw[1:]:
        val = (val << 7) | (byte & 0x7F)
        if not byte & 0x80:
            parts.append(val)
            val = 0
    dotted = ".".join(str(p) for p in parts)
    return OIDS.get(dotted, dotted)


def cert_algorithms(der):
    """(signature algorithm, key type) of a DER certificate; `ssl` exposes neither."""
    _, s, e = _tlv(der, 0)                                  # Certificate
    tbs, sigalg = _children(der, s, e)[:2]
    sig = _children(der, sigalg[1], sigalg[2])[0]
    fields = _children(der, tbs[1], tbs[2])
    if fields[0][0] == 0xA0:                                # optional [0] version
        fields = fields[1:]
    spki = fields[5]                                        # serial, signature, issuer, validity, subject, SPKI
    alg = _children(der, spki[1], spki[2])[0]
    parts = _children(der, alg[1], alg[2])
    key = _oid(der[parts[0][1]:parts[0][2]])
    if len(parts) > 1 and parts[1][0] == 0x06:              # named curve
        key += " " + _oid(der[parts[1][1]:parts[1][2]])
    return _oid(der[sig[1]:sig[2]]), key


def _cn(rdns):
    for rdn in rdns or ():
        for k, v in rdn:
            if k == "commonName":
                return v
    return None


def _kind(mode):
    for test, label in ((stat.S_ISREG, "file"), (stat.S_ISDIR, "dir"), (stat.S_ISLNK, "link"),
                        (stat.S_ISSOCK, "sock"), (stat.S_ISFIFO, "fifo"),
                        (stat.S_ISCHR, "chr"), (stat.S_ISBLK, "blk")):
        if test(mode):
            return label
    return "other"


def spread_class(stamps_ns):
    """How a set of file stamps is spread: `one instant` (all equal), `within
    a second`, or `spread`, with the count of distinct values and the width."""
    width = max(stamps_ns) - min(stamps_ns)
    label = "one instant" if width == 0 else "within a second" if width < 10 ** 9 else "spread"
    return {"class": label, "n": len(stamps_ns), "distinct": len(set(stamps_ns)),
            "spread_ms": round(width / 1e6, 3)}


def parse_lstart(text):
    """`ps -o lstart=` ("Sun Oct  4 08:30:24 2026", local time) -> seconds since the epoch."""
    return time.mktime(time.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y"))


def parse_btime(stat_text):
    """The `btime` line of /proc/stat -> seconds since the epoch."""
    for line in stat_text.splitlines():
        if line.startswith("btime "):
            return int(line.split()[1])
    raise ValueError("no btime line")


# ------------------------------------------------------------ sections

def sec_env():
    for k in sorted(os.environ):
        emit("env", k, "exact", os.environ[k])


def sec_id():
    emit("id", "uid", "exact", os.getuid())
    emit("id", "gid", "exact", os.getgid())
    emit("id", "groups", "exact", sorted(os.getgroups()))


def sec_hostname():
    emit("hostname", "gethostname", "exact", socket.gethostname())


def sec_resolv():
    emit("resolv", "/etc/resolv.conf", "episode", read_text("/etc/resolv.conf"))


def sec_preload():
    emit("preload", "/etc/ld.so.preload", "exact", read_text("/etc/ld.so.preload"))


def sec_mounts():
    for point, fstype, options in parse_mountinfo(read_text("/proc/self/mountinfo")):
        emit("mounts", point, "exact", {"fstype": fstype, "options": options})


def sec_files():
    for d in DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError as e:
            emit("files", d, "exact", name_of(e))
            continue
        emit("files", d, "exact", names)
        for name in names:
            path = d + "/" + name
            try:
                st = os.lstat(path)
                val = {"type": _kind(st.st_mode), "mode": oct(stat.S_IMODE(st.st_mode)),
                       "uid": st.st_uid, "gid": st.st_gid}
                if path in SIZED:
                    val["size"] = st.st_size
            except OSError as e:
                val = name_of(e)
            emit("files", path, "exact", val)


def sec_ps():
    # check=True: a `ps` that fails is an `error` row, not an empty list that compares equal
    out = subprocess.run(["ps", "-eo", "user,comm"], stdin=subprocess.DEVNULL, check=True,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()
    emit("ps", "user,comm", "exact", sorted(line.strip() for line in out.splitlines() if line.strip()))


def sec_maps():
    # The shim attaches lazily (first wait: a connection; first file time: the
    # segment table; first alarm: a helper thread). Touch all three, then look.
    # The wait comes last: the helper thread opens its own clock connection
    # after alarm() has returned, so a look taken right after the alarm races
    # with it (7 or 8 descriptors, in either mode). The sleep gives it time: in
    # sim it ends by a jump, which needs every thread parked, the helper in its
    # registered wait included.
    old = signal.signal(signal.SIGALRM, lambda *a: None)
    try:
        signal.alarm(3600)
        os.stat("/")
        time.sleep(0.1)
        emit("maps", "files", "exact", mapped_files(read_text("/proc/self/maps")))
        emit("maps", "fds", "exact", len(os.listdir("/proc/self/fd")))
        emit("maps", "threads", "exact", len(os.listdir("/proc/self/task")))
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def sec_clock():
    for name, cid in CLOCKS:
        try:
            res = time.clock_getres(cid)
        except OSError as e:
            res = name_of(e)
        emit("clock", "res." + name, "exact", res)
        try:
            now = time.clock_gettime_ns(cid)
        except OSError as e:
            now = name_of(e)
        emit("clock", "now." + name, "time", now)

    m0, r0 = time.clock_gettime_ns(1), time.clock_gettime_ns(0)
    time.sleep(2)
    m1, r1 = time.clock_gettime_ns(1), time.clock_gettime_ns(0)
    emit("clock", "sleep2.monotonic", "exact", round((m1 - m0) / 1e9, 1))
    emit("clock", "sleep2.realtime", "exact", round((r1 - r0) / 1e9, 1))

    fd, path = tempfile.mkstemp(prefix="probe-")
    try:
        os.close(fd)
        fresh = abs(os.stat(path).st_mtime_ns - time.time_ns()) < 10 ** 9
    finally:
        os.unlink(path)
    emit("clock", "mtime_fresh", "exact", fresh)


def _lookup(host, family):
    infos = socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)
    return sorted({i[4][0] for i in infos})


def sec_dns():
    for label, family in (("A", socket.AF_INET), ("AAAA", socket.AF_INET6)):
        try:
            val = _lookup(HOST, family)
        except OSError as e:
            val = name_of(e)
        emit("dns", label + " " + HOST, "episode", val)
    try:
        _lookup(UNLISTED, socket.AF_INET)
        val = "resolved"
    except OSError as e:
        val = name_of(e)
    emit("dns", UNLISTED, "exact", val)


def sec_tls():
    ctx = ssl.create_default_context()
    with socket.create_connection((HOST, 443), timeout=NET_TIMEOUT_S) as raw:
        with ctx.wrap_socket(raw, server_hostname=HOST) as tls:
            der = tls.getpeercert(binary_form=True)
            cert = tls.getpeercert()
    sig, key = cert_algorithms(der)
    emit("tls", "subject_cn", "exact", _cn(cert.get("subject")))
    emit("tls", "issuer_cn", "exact", _cn(cert.get("issuer")))
    emit("tls", "san", "exact", [list(x) for x in cert.get("subjectAltName", ())])
    emit("tls", "not_before", "exact", cert.get("notBefore"))
    emit("tls", "not_after", "exact", cert.get("notAfter"))
    emit("tls", "signature_algorithm", "exact", sig)
    emit("tls", "key_type", "exact", key)
    emit("tls", "serial", "episode", cert.get("serialNumber"))
    emit("tls", "sha256", "episode", hashlib.sha256(der).hexdigest())


def sec_http():
    conn = http.client.HTTPSConnection(HOST, 443, timeout=NET_TIMEOUT_S,
                                       context=ssl.create_default_context())
    try:
        conn.request("GET", "/now")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        emit("http", "status", "exact", resp.status)
        emit("http", "header_names", "exact", sorted(k.lower() for k, _ in resp.getheaders()))
        emit("http", "server", "exact", resp.getheader("Server"))
        emit("http", "date", "time", resp.getheader("Date"))
        emit("http", "body", "world", body)
    finally:
        conn.close()


def sec_net():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        s.connect(OUTSIDE)
        val = "connected"
    except OSError as e:
        val = errno.errorcode.get(e.errno, name_of(e)) if e.errno else name_of(e)
    finally:
        s.close()
    emit("net", "connect %s:%d" % OUTSIDE, "exact", val)


def sec_filetimes():
    # Image files: the nanosecond part of the mtime must be what the image has (layer files carry
    # whole seconds). The dates themselves are clock readings: in sim they move with the start.
    for path in IMAGE_FILES:
        try:
            ns = os.stat(path).st_mtime_ns
        except OSError as e:
            emit("filetimes", "frac " + path, "exact", name_of(e))
            continue
        emit("filetimes", "frac " + path, "exact", ns % 10 ** 9)
        emit("filetimes", "mtime " + path, "time", ns)
    # Boot-time files: in sim they are written under the boot hold and all read the start instant,
    # in real they are spread over the boot. A known tell (class `time`: shown, not compared).
    stamps = []
    for path in BOOT_FILES:
        try:
            stamps.append(os.lstat(path).st_mtime_ns)
        except OSError:
            pass
    emit("filetimes", "boot_files", "exact", len(stamps))
    emit("filetimes", "boot_stamps", "time", spread_class(stamps) if stamps else None)


def sec_proctimes():
    # ps start time against date: the same day, not the day the host booted the container.
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(os.getpid())], stdin=subprocess.DEVNULL, check=True,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()
    started = parse_lstart(out)
    emit("proctimes", "ps_lstart", "time", " ".join(out.split()))
    emit("proctimes", "ps_lstart_within_a_day", "exact", abs(time.time() - started) < DAY_S)
    # uptime: /proc/uptime, the boot time of /proc/stat and `uptime -s` tell one story with date,
    # and uptime grows by the length of a sleep.
    up0 = float(read_text("/proc/uptime").split()[0])
    now = time.time()
    btime = parse_btime(read_text("/proc/stat"))
    emit("proctimes", "uptime", "time", up0)
    emit("proctimes", "btime", "time", btime)
    emit("proctimes", "uptime_matches_btime", "exact", abs((now - btime) - up0) <= 2.0)
    out = subprocess.run(["uptime", "-s"], stdin=subprocess.DEVNULL, check=True,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()
    since = time.mktime(time.strptime(out.strip(), "%Y-%m-%d %H:%M:%S"))
    emit("proctimes", "uptime_s", "time", out.strip())
    emit("proctimes", "uptime_s_matches_btime", "exact", abs(since - btime) <= 2.0)
    time.sleep(1)
    grown = float(read_text("/proc/uptime").split()[0]) - up0
    emit("proctimes", "uptime_follows_sleep", "exact", 0.9 <= grown <= 1.5)


SECTIONS = (("env", sec_env), ("id", sec_id), ("hostname", sec_hostname), ("resolv", sec_resolv),
            ("preload", sec_preload), ("mounts", sec_mounts), ("files", sec_files), ("ps", sec_ps),
            ("maps", sec_maps), ("clock", sec_clock), ("dns", sec_dns), ("tls", sec_tls),
            ("http", sec_http), ("net", sec_net), ("filetimes", sec_filetimes), ("proctimes", sec_proctimes))


def main(argv=None):
    only = list(sys.argv[1:] if argv is None else argv)
    for name, fn in SECTIONS:
        if only and name not in only:
            continue
        try:
            fn()
        except Exception as e:      # the section's remaining keys are missing; that is the report
            emit(name, "error", "exact", name_of(e))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
