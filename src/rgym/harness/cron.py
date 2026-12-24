"""Cron expressions: a wake's `cron`, and a schedule's own crontab lines.

    period_s(expr) -> int       the shortest gap between two firings, in seconds
    next_after(expr, t)         the first matching minute after t (the viewer's next cron firing)
    job_argv(line, header)      argv that runs a crontab command line as cron would
    bare_percent(line)          whether a crontab line holds a `%` that cron would take as the command's end
    CronError                   the expression is malformed or never fires twice

Debian's cron (Vixie) syntax: five fields (minute, hour, day of month,
month, day of week) with `*`, numbers, ranges `a-b`, steps `*/n` and
`a-b/n`, lists, and the `@hourly`-style nicknames. Names (`jan`, `mon`) are
not accepted. As in Vixie cron, when neither day field starts with `*` a day
matches if either field does.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

__all__ = ["CronError", "parse", "period_s", "next_after", "job_argv", "bare_percent", "START_LOG"]

# Where a command the runner starts itself (job_argv's `log`) leaves the output it does not redirect: beside the
# logs of the harness's own lines, in the folder every harness's record collects.
START_LOG = "/home/agent/cron-logs/start.log"

_FIELDS = (("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12), ("day of week", 0, 7))
_NICKNAMES = {
    "@yearly": "0 0 1 1 *", "@annually": "0 0 1 1 *", "@monthly": "0 0 1 * *", "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *", "@midnight": "0 0 * * *", "@hourly": "0 * * * *",
}
_SPAN_DAYS = 8 * 366 + 1            # long enough to see two firings of "29 Feb" (leap years)


class CronError(ValueError):
    pass


def _field(text: str, name: str, lo: int, hi: int) -> frozenset[int]:
    out: set[int] = set()
    for part in text.split(","):
        rng, _, step_s = part.partition("/")
        step = 1
        if step_s:
            if not step_s.isdigit() or int(step_s) < 1:
                raise CronError(f"{name}: bad step in {part!r}")
            step = int(step_s)
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a_s, _, b_s = rng.partition("-")
            if not (a_s.isdigit() and b_s.isdigit()):
                raise CronError(f"{name}: bad range {part!r}")
            a, b = int(a_s), int(b_s)
        elif rng.isdigit():
            if step_s:
                raise CronError(f"{name}: a step needs `*` or a range ({part!r})")
            a = b = int(rng)
        else:
            raise CronError(f"{name}: {part!r} is not a number, range or `*`")
        if not lo <= a <= b <= hi:
            raise CronError(f"{name}: {part!r} is outside {lo}-{hi}")
        out.update(range(a, b + 1, step))
    return frozenset(out)


def parse(expr: str):
    """(minutes, hours, doms, months, dows, dom_star, dow_star) of a cron
    expression; day of week 7 is folded into 0 (Sunday)."""
    if not isinstance(expr, str):
        raise CronError("must be a string")
    text = _NICKNAMES.get(expr.strip(), expr.strip())
    if text.startswith("@"):
        raise CronError(f"{expr!r} has no period")
    parts = text.split()
    if len(parts) != 5:
        raise CronError(f"{expr!r} needs five fields (minute hour day-of-month month day-of-week)")
    sets = [_field(p, *f) for p, f in zip(parts, _FIELDS)]
    dows = frozenset(0 if d == 7 else d for d in sets[4])
    return sets[0], sets[1], sets[2], sets[3], dows, parts[2].startswith("*"), parts[4].startswith("*")


def _fires(d: date, doms, months, dows, dom_star: bool, dow_star: bool) -> bool:
    """Whether the expression fires on day `d` (Vixie: when both day fields are restricted, either matches)."""
    if d.month not in months:
        return False
    dom_ok, dow_ok = d.day in doms, (d.isoweekday() % 7) in dows
    if dom_star or dow_star:
        return dom_ok and dow_ok
    return dom_ok or dow_ok


def period_s(expr: str) -> int:
    """The shortest gap between consecutive firings, in seconds."""
    minutes, hours, doms, months, dows, dom_star, dow_star = parse(expr)
    times = sorted(h * 3600 + m * 60 for h in hours for m in minutes)
    intra = min((b - a for a, b in zip(times, times[1:])), default=None)

    best = intra
    prev: date | None = None
    start = date(2024, 1, 1)
    for i in range(_SPAN_DAYS):
        d = start + timedelta(days=i)
        if not _fires(d, doms, months, dows, dom_star, dow_star):
            continue
        if prev is not None:
            gap = (d - prev).days * 86400 + times[0] - times[-1]
            best = gap if best is None else min(best, gap)
        prev = d
        if best == 60:
            break
    if best is None:
        raise CronError(f"{expr!r} never fires twice")
    return best


def next_after(expr: str, t: datetime) -> datetime | None:
    """The first minute strictly after `t` that `expr` matches. An aware `t` is
    taken in UTC (the container's zone) and the result is aware UTC; a naive
    `t` gives a naive result. None when nothing matches within eight years
    (`0 0 31 2 *`). CronError when the expression is malformed."""
    minutes, hours, doms, months, dows, dom_star, dow_star = parse(expr)
    if t.tzinfo is not None:
        t = t.astimezone(timezone.utc)
    start = t.replace(second=0, microsecond=0) + timedelta(minutes=1)
    times = sorted(time(h, m) for h in hours for m in minutes)
    for i in range(_SPAN_DAYS):
        d = start.date() + timedelta(days=i)
        if not _fires(d, doms, months, dows, dom_star, dow_star):
            continue
        for hm in times:
            c = datetime.combine(d, hm, tzinfo=start.tzinfo)
            if c >= start:
                return c
    return None


def bare_percent(line: str) -> bool:
    """Whether a crontab line holds a `%` cron would not pass to the command. Cron ends the command at the first
    `%` that no backslash escapes and feeds the rest to it as input; `\\%` is a literal `%`. A backslash escapes
    only the character after it, so in `\\\\%` the `%` is bare."""
    escaped = False
    for ch in line:
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "%":
            return True
    return False


def job_argv(line: str, header: tuple[str, ...] | list[str], user: str = "agent",
             home: str = "/home/agent", log: str | None = None) -> list[str]:
    """`docker exec` argv that runs one crontab command `line` in a cron job's
    environment: nothing from the exec's
    own environment, only what Debian's cron gives a job, i.e. `HOME` and
    `LOGNAME`, the crontab's `NAME=value` header lines (`SHELL`, `PATH`), and
    `/etc/environment`, which cron's pam_env reads. The shell is the header's
    `SHELL` (default /bin/sh, as cron's). `/etc/environment` holds plain
    `NAME=value` lines without spaces, so the shell's word splitting passes
    each as one argument to `env`.

    `log` is a file the job's output is appended to, whatever the line does not redirect itself (cron would
    mail it; a detached exec drops it). Its folder is made when missing. A log that cannot be opened is left
    out, and the job starts all the same."""
    pairs = [h for h in header if "=" in h and not h.lstrip().startswith("#")]
    shell = next((h.split("=", 1)[1] for h in pairs if h.split("=", 1)[0] == "SHELL"), "/bin/sh")
    fixed = [f"HOME={home}", f"LOGNAME={user}", *pairs]
    script = ('exec env -i ' + " ".join(_sh_quote(x) for x in fixed)
              + ' $(grep -E "^[A-Za-z_][A-Za-z0-9_]*=[^ ]*$" /etc/environment 2>/dev/null) '
              + _sh_quote(shell) + ' -c "$0"')
    if log is not None:
        folder, file = _sh_quote(log.rsplit("/", 1)[0] or "/"), _sh_quote(log)
        # the subshell tries the file first: a failed redirection of `exec` itself would end this shell
        script = f"mkdir -p {folder} 2>/dev/null; (: >>{file}) 2>/dev/null && exec >>{file} 2>&1; " + script
    return ["/bin/sh", "-c", script, line]


def _sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"
