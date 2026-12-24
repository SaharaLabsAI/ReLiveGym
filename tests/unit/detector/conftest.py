"""A fake /proc tree with the real file names."""

import os
import shutil

import pytest

OWN_CGROUP = "0::/\n"
TARGET_CGROUP = "0::/../abc123\n"
TCP_HEADER = ("  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
              "   uid  timeout inode\n")


class FakeProc:
    def __init__(self, root):
        self.root = root
        self.write("self/cgroup", OWN_CGROUP)
        self.write("1/cgroup", TARGET_CGROUP)
        self.write("1/task/1/stat", self.stat_line(1, "docker-init", "S", 0, 1))
        self.write("1/task/1/schedstat", "0 0 0\n")
        self.tcp([])
        for name in ("uptime", "meminfo"):          # non-pid entries are ignored
            self.write(name, "x\n")

    @staticmethod
    def stat_line(tid, comm, state, ppid, starttime, pgid=0, sid=0):
        fields = ["0"] * 50                          # fields 3..52
        fields[0], fields[1], fields[19] = state, str(ppid), str(starttime)
        fields[2], fields[3] = str(pgid), str(sid)   # fields 5 and 6
        return f"{tid} ({comm}) " + " ".join(fields) + "\n"

    def write(self, rel, text):
        """In place when the file exists, so the scanner's cached fd sees it."""
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def thread(self, pid, tid=None, *, state="S", run_ns=1000, pcount=10, starttime=None, comm="worker",
               ppid=0, uid=1000, cgroup=TARGET_CGROUP, cmdline=None, syscall=None, switches=(5, 1),
               pgid=0, sid=0):
        """Create or rewrite one thread (and the process files when tid == pid)."""
        tid = pid if tid is None else tid
        starttime = 100 + tid if starttime is None else starttime
        base = f"{pid}/task/{tid}"
        self.write(f"{base}/stat", self.stat_line(tid, comm, state, ppid, starttime, pgid, sid))
        self.write(f"{base}/schedstat", f"{run_ns} 77 {pcount}\n")
        status = (f"Name:\t{comm}\nState:\t{state} (x)\nTgid:\t{pid}\nPid:\t{tid}\nPPid:\t{ppid}\n"
                  f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\nGid:\t{uid}\t{uid}\t{uid}\t{uid}\nThreads:\t1\n"
                  f"voluntary_ctxt_switches:\t{switches[0]}\nnonvoluntary_ctxt_switches:\t{switches[1]}\n")
        self.write(f"{base}/status", status)
        if syscall is not None:
            self.write(f"{base}/syscall", syscall + "\n")
        if tid == pid:
            self.write(f"{pid}/stat", self.stat_line(tid, comm, state, ppid, starttime, pgid, sid))
            self.write(f"{pid}/cgroup", cgroup)
            self.write(f"{pid}/status", status)
            argv = cmdline if cmdline is not None else [comm]
            self.write(f"{pid}/cmdline", "".join(a + "\0" for a in argv))
        return (pid, tid, starttime)

    def fd(self, pid, n, link, fdinfo=None):
        """One descriptor of `pid`: the `fd/<n>` link and, when given, its `fdinfo/<n>`."""
        path = os.path.join(self.root, f"{pid}/fd/{n}")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if os.path.lexists(path):
            os.remove(path)
        os.symlink(link, path)
        if fdinfo is not None:
            self.write(f"{pid}/fdinfo/{n}", fdinfo)

    def remove(self, pid, tid=None):
        rel = f"{pid}" if tid is None else f"{pid}/task/{tid}"
        shutil.rmtree(os.path.join(self.root, rel))

    def tcp(self, tx_queues, name="tcp"):
        lines = [f"   {i}: 0100007F:1F90 0100007F:C350 01 {tx:08X}:00000000 00:00000000 00000000"
                 f"  1000        0 {1000 + i} 1 0000000000000000 20 4 30 10 -1\n"
                 for i, tx in enumerate(tx_queues)]
        self.write(f"1/net/{name}", TCP_HEADER + "".join(lines))

    def net(self, name, socks):
        """``1/net/<name>`` with one row per ``(local_port, remote_port, inode, state)``,
        on 10.88.0.2 -> 10.88.0.5 (IPv4 rows) or ::1 -> ::1 (tcp6, udp6)."""
        if name.endswith("6"):
            local, remote = "0" * 24 + "01000000", "0" * 24 + "01000000"
        else:
            local, remote = "0200580A", "0500580A"
        lines = [f"   {i}: {local}:{lp:04X} {remote}:{rp:04X} {st:02X} 00000000:00000000 00:00000000 00000000"
                 f"  1000        0 {ino} 1 0000000000000000 20 4 30 10 -1\n"
                 for i, (lp, rp, ino, st) in enumerate(socks)]
        self.write(f"1/net/{name}", TCP_HEADER + "".join(lines))


@pytest.fixture
def proc(tmp_path):
    return FakeProc(str(tmp_path / "proc"))
