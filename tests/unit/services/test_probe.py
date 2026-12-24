"""Differential probe: transcript comparison and the pure parts
of the agent-side script. The stack run itself is
tests/integration/test_probe.py."""

import datetime as dt
import subprocess
import sys

import pytest

from rgym.driver import probe, probe_script


def _row(sec, key, cls, val):
    return {"sec": sec, "key": key, "cls": cls, "val": val}


REAL = [_row("id", "uid", "exact", 1000), _row("ps", "user,comm", "exact", ["agent ps", "root sleep"]),
        _row("clock", "now.realtime", "time", 1791000000), _row("http", "body", "world", "2026-10-03T…"),
        _row("tls", "serial", "episode", "0A")]


def test_only_exact_values_are_compared():
    sim = [dict(r) for r in REAL]
    sim[2]["val"], sim[3]["val"], sim[4]["val"] = 1775034000, "2026-04-01T…", "0B"
    assert probe.compare(REAL, sim) == []

    sim[0]["val"] = 0
    sim[1]["val"] = ["agent ps", "root cron", "root sleep"]
    diff = probe.compare(REAL, sim)
    assert len(diff) == 2 and diff[0].startswith("id/uid") and "root cron" in diff[1]


def test_key_sequence_must_match():
    missing = [r for r in REAL if r["key"] != "uid"]
    assert any("id/uid" in line and "only in real" in line for line in probe.compare(REAL, missing))
    reclassed = [dict(r) for r in REAL]
    reclassed[2]["cls"] = "exact"                       # same key, different class: not the same observation
    assert len(probe.compare(REAL, reclassed)) == 2
    reordered = [REAL[1], REAL[0]] + REAL[2:]
    assert probe.compare(REAL, reordered)


def test_transcript_parsing_rejects_foreign_lines():
    text = '{"sec": "id", "key": "uid", "cls": "exact", "val": 0}\n\n'
    assert probe.parse_transcript(text) == [_row("id", "uid", "exact", 0)]
    for bad in ("", "Traceback (most recent call last):\n", '{"sec": "id", "key": "uid", "cls": "odd", "val": 0}\n'):
        with pytest.raises(probe.ProbeError):
            probe.parse_transcript(bad)


def test_script_text_parsers():
    mountinfo = (
        "1570 1309 0:118 / / rw,relatime master:412 - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/ABC\n"
        "1577 1570 254:1 /docker/volumes/p3f9a1c0b7e_workspace/_data /workspace rw,relatime - ext4 /dev/vda1 rw\n"
        "1578 1570 0:120 / /run/vtime ro,nosuid,nodev,noexec,relatime - tmpfs tmpfs rw,size=65536k\n")
    assert probe_script.parse_mountinfo(mountinfo) == [
        ("/", "overlay", "rw,relatime"),
        ("/run/vtime", "tmpfs", "ro,nosuid,nodev,noexec,relatime"),
        ("/workspace", "ext4", "rw,relatime")]

    maps = ("aaaac0000000-aaaac0001000 r-xp 00000000 fe:01 123  /usr/bin/python3.11\n"
            "ffff90000000-ffff90021000 rw-p 00000000 00:00 0\n"
            "ffff9a000000-ffff9a001000 r--s 00000000 00:78 5    /run/vtime/now\n"
            "ffff9b000000-ffff9b020000 r-xp 00000000 fe:01 77   /usr/local/lib/libvtime.so\n"
            "ffffe0000000-ffffe0021000 rw-p 00000000 00:00 0    [stack]\n")
    assert probe_script.mapped_files(maps) == ["libvtime.so", "now", "python3.11"]


def test_certificate_algorithms_from_der():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    from cryptography.x509.oid import NameOID

    def cert(key):
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "echo.example")])
        return (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(dt.datetime(2000, 1, 1)).not_valid_after(dt.datetime(2049, 12, 31))
                .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER))

    assert probe_script.cert_algorithms(cert(ec.generate_private_key(ec.SECP256R1()))) == (
        "ecdsa-with-SHA256", "EC P-256")
    assert probe_script.cert_algorithms(cert(rsa.generate_private_key(65537, 2048))) == (
        "sha256WithRSAEncryption", "RSA")


def test_maps_section_looks_only_after_the_wait(monkeypatch, capsys):
    """The timer helper thread opens its clock connection after alarm() has
    returned: the section must arm the alarm first and take its look after the
    sleep, or the fd count races with that thread (7 or 8, in either mode)."""
    from types import SimpleNamespace

    calls = []
    # stand-ins for the script's own module globals; the real modules stay untouched
    monkeypatch.setattr(probe_script, "signal", SimpleNamespace(
        SIGALRM=14, signal=lambda *a: calls.append("handler"), alarm=lambda s: calls.append(f"alarm {s}")))
    monkeypatch.setattr(probe_script, "time", SimpleNamespace(sleep=lambda s: calls.append(f"sleep {s}")))
    monkeypatch.setattr(probe_script, "os", SimpleNamespace(
        path=probe_script.os.path, stat=lambda path: calls.append("stat"),
        listdir=lambda path: calls.append(f"list {path}") or []))
    monkeypatch.setattr(probe_script, "read_text", lambda path: calls.append("read maps") or "")

    probe_script.sec_maps()

    assert calls == ["handler", "alarm 3600", "stat", "sleep 0.1", "read maps",
                     "list /proc/self/fd", "list /proc/self/task", "alarm 0", "handler"]
    rows = probe.parse_transcript(capsys.readouterr().out)
    assert [(r["sec"], r["key"], r["cls"]) for r in rows] == [
        ("maps", "files", "exact"), ("maps", "fds", "exact"), ("maps", "threads", "exact")]


def test_script_runs_as_python_c_and_survives_a_failing_section():
    # the sections chosen touch neither the network nor the clock
    out = subprocess.run([sys.executable, "-c", probe.script_source(), "id", "hostname", "files"],
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    rows = probe.parse_transcript(out.stdout)
    assert [r["sec"] for r in rows[:3]] == ["id", "id", "id"]
    assert {r["sec"] for r in rows} == {"id", "hostname", "files"}
    assert all(r["cls"] == "exact" for r in rows)


# ---------------------------------------------------------------- file times and process times

def test_file_time_and_process_time_helpers():
    one = probe_script.spread_class([5, 5, 5])
    assert (one["class"], one["n"], one["distinct"], one["spread_ms"]) == ("one instant", 3, 1, 0.0)
    near = probe_script.spread_class([10 ** 9, 10 ** 9 + 46_000_000, 10 ** 9 + 1])
    assert (near["class"], near["distinct"], near["spread_ms"]) == ("within a second", 3, 46.0)
    assert probe_script.spread_class([0, 3 * 10 ** 9])["class"] == "spread"

    import time
    want = time.mktime((2026, 10, 4, 8, 30, 24, 0, 0, -1))
    assert probe_script.parse_lstart("Sun Oct  4 08:30:24 2026\n") == want
    assert probe_script.parse_lstart("Wed Apr  1 09:20:06 2026") < want - 180 * 86400    # six months apart
    assert probe_script.parse_btime("cpu  1 2 3\nintr 5\nbtime 1791108277\nprocesses 9\n") == 1791108277
    with pytest.raises(ValueError):
        probe_script.parse_btime("cpu  1 2 3\n")


def test_filetimes_section_reports_fractions_exactly_and_boot_stamps_as_time(tmp_path, monkeypatch, capsys):
    import os
    whole, frac, boot_a, boot_b = (tmp_path / n for n in ("whole", "frac", "a", "b"))
    for path, ns in ((whole, 1_663_687_647_000_000_000), (frac, 1_663_687_647_188_728_991),
                     (boot_a, 1_775_034_000_000_000_000), (boot_b, 1_775_034_000_000_000_000)):
        path.write_text("x")
        os.utime(path, ns=(ns, ns))
    monkeypatch.setattr(probe_script, "IMAGE_FILES", (str(whole), str(frac), str(tmp_path / "missing")))
    monkeypatch.setattr(probe_script, "BOOT_FILES", (str(boot_a), str(boot_b), str(tmp_path / "missing")))
    assert probe_script.main(["filetimes"]) == 0
    rows = probe.parse_transcript(capsys.readouterr().out)
    exact = {r["key"]: r["val"] for r in rows if r["cls"] == "exact"}
    assert exact == {f"frac {whole}": 0, f"frac {frac}": 188_728_991, f"frac {tmp_path / 'missing'}": "FileNotFoundError",
                     "boot_files": 2}
    shown = {r["key"]: r["val"] for r in rows if r["cls"] == "time"}
    assert shown["boot_stamps"]["class"] == "one instant" and shown[f"mtime {whole}"] == 1_663_687_647_000_000_000
    # a sim transcript whose image files carry the offset's nanoseconds differs; the boot-instant tell does not
    sim = [dict(r) for r in rows]
    for r in sim:
        if r["key"] == "boot_stamps":
            r["val"] = {"class": "within a second", "n": 2, "distinct": 2, "spread_ms": 46.0}
    assert probe.compare(rows, sim) == []
    next(r for r in sim if r["key"] == f"frac {whole}")["val"] = 188_728_991
    assert len(probe.compare(rows, sim)) == 1


def test_a_failing_ps_is_an_error_row_not_an_empty_list(monkeypatch, capsys):
    """A regression: `ps` exiting non-zero used to yield `[]` on both sides, which compares equal."""
    from types import SimpleNamespace

    def run(argv, **kw):
        assert kw.get("check") is True
        raise subprocess.CalledProcessError(1, argv)
    monkeypatch.setattr(probe_script, "subprocess", SimpleNamespace(
        run=run, DEVNULL=subprocess.DEVNULL, PIPE=subprocess.PIPE))
    assert probe_script.main(["ps", "proctimes"]) == 0
    rows = probe.parse_transcript(capsys.readouterr().out)
    assert [(r["sec"], r["key"], r["val"]) for r in rows] == [
        ("ps", "error", "CalledProcessError"), ("proctimes", "error", "CalledProcessError")]


def test_section_list_ends_with_the_hardening_sections():
    names = [name for name, _ in probe_script.SECTIONS]
    assert len(names) == len(set(names)) == 16 and names[-2:] == ["filetimes", "proctimes"]
    assert names[:14] == ["env", "id", "hostname", "resolv", "preload", "mounts", "files", "ps", "maps", "clock",
                          "dns", "tls", "http", "net"]
