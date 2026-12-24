"""Which files of a data artifact one run is given.

An artifact that holds one file per stream and day can be on a machine in part: a run needs only the days its
window covers. Four things decide which files those are.

The manifest lists every file of the artifact: {"files": [{"path", "size", "sha256"}, ...]}.

The registry entry's `layout` says what each path is:

    {"base": ["meta.json", "api/*"],
     "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst", "<stream>/<YYYYMMDD>.idx.json"]}

`base` holds patterns, matched as `fnmatch.fnmatchcase` matches (`*` also matches `/`): the files every run is
given. `day_files` holds templates, each with exactly one `<stream>` (one path segment) and exactly one day token,
`<YYYYMMDD>` or `<YYYY-MM-DD>`: a path that matches is the file of that stream for that day. Every manifest path is
a base file or a day file, never both and never neither.

The environment's `fetch` block for the data entry groups streams into parts and says which days a run needs of
each:

    {"core":     {"streams": ["book", "trades"], "from": "start day - 1", "to": "end day", "default": True},
     "candles":  {"streams": ["candles_1m"], "from": "first day", "to": "last day", "default": True},
     "accounts": {"streams": ["user_fills"], "from": "start day - 7", "to": "last day", "default": False}}

`streams` is a list of stream names, or "*": every stream of the artifact that no other part names. `from` and
`to` are a day word, optionally followed by ` - N` or ` + N` days. For a window [start, end) in UTC the day words
are: `start day`, the day of start; `last day`, the day of end less one millisecond; `end day`, the day of end;
`first day`, the earliest day the artifact holds of any stream of the part. A part whose `default` is false is
given only to a run that switches it on.

The run brings its window and its switches, {part: True}.

    template_regex(template)            -> the regex and the day format of one `day_files` template
    classify(manifest, layout)          -> base rows, {stream: {day: [rows]}}, problems
    day_words(start, end)               -> {"start day", "last day", "end day"} as dates
    day_range(expr_from, expr_to, words, first, last) -> (first day, last day) clipped to [first, last], or None
    fetch_problems(fetch)               -> what is wrong with one entry's fetch block; no manifest is read
    switch_problems(fetch, parts_on)    -> what is wrong with a run's switches for that block
    select(manifest, layout, fetch, window, parts_on) -> the selection (below)
    files_of(manifest, layout, fetch, parts, streams) -> the rows of recorded days {part: {"first", "last"}}
    part_days(manifest, layout, fetch)  -> {part: {day: [rows]}}: every part's day files, given to a run or not
    selection_digest(rows)              -> sha256 over the lines "<path> <size> <sha256>\\n" in path order
    record_of(selection)                -> {"whole", "parts", "files", "bytes", "digest"}, and for days `streams`:
                                           what a run record keeps
    missing_by_part(selection, have)    -> the selected files that are not among `have`, as day ranges by part

A selection is {"whole", "files", "parts", "streams", "count", "bytes", "digest", "of_part"}: `files` are the
manifest rows in path order, `parts` the first and last day given of each part that is on (both included, ISO
dates), `streams` the streams of each such part that the artifact holds, `digest` the selection digest, and
`of_part` maps each selected day file's path to (part, day).

The rules select() keeps:
- the selection starts with every base file;
- a stream that a part names and the artifact does not hold gives no file (a test artifact, an older build);
- a stream that the artifact holds and no part names is refused, so a misspelt stream in `fetch` shows;
- a part that is on has its range clipped to the part's own first and last day in the manifest, so
  `start day - 7` near the artifact's first day simply starts there, and a stream that starts later than its
  part has no file for the earlier days;
- a part that is on must have a day in its clipped range, else the run is refused; a part that is off is not
  looked at;
- with no layout, or no fetch block, the artifact is given whole: every row, no days, and a selection digest
  equal to the manifest's digest.

Nothing here reads a folder or the network: the same inputs give the same selection on every machine, which is
why a run record can keep the days and the digest and a later command can rebuild the file list from them
(files_of).
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping, Sequence

__all__ = ["SelectionError", "classify", "day_words", "day_range", "fetch_problems", "switch_problems", "select",
           "files_of", "part_days", "selection_digest", "record_of", "missing_by_part", "template_regex",
           "DAY_TOKENS", "RE_WORD", "RE_STREAM", "RE_PART", "PART_KEYS"]

DAY_TOKENS = {"<YYYYMMDD>": (r"(?P<day>\d{8})", "%Y%m%d"), "<YYYY-MM-DD>": (r"(?P<day>\d{4}-\d{2}-\d{2})", "%Y-%m-%d")}
RE_WORD = re.compile(r"^(start day|last day|end day|first day)(?: ([+-]) (\d{1,4}))?$")
RE_STREAM = re.compile(r"^[A-Za-z0-9_.-]+$")
RE_PART = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
PART_KEYS = ("streams", "from", "to", "default")
_DAY_EXPR = "write 'start day', 'last day', 'end day' or 'first day', optionally followed by ' - N' or ' + N'"

_Row = Mapping[str, Any]        # one manifest row: {"path", "size", "sha256"}


class SelectionError(ValueError):
    """The run cannot be given this entry. `part` is the part the message is about (None when it is about the
    whole entry) and `streams` the stream names it lists, so that a caller can say it in its own words."""

    def __init__(self, message: str, *, part: str | None = None, streams: Sequence[str] = ()):
        super().__init__(message)
        self.part = part
        self.streams = tuple(streams)


def template_regex(template: str) -> tuple[re.Pattern, str]:
    """A day-file template -> (a regex with the groups `stream` and `day`, the day's strptime format). ValueError
    unless the template holds exactly one `<stream>` and exactly one day token."""
    token = [t for t in DAY_TOKENS if t in template]
    if template.count("<stream>") != 1 or len(token) != 1 or template.count(token[0]) != 1:
        raise ValueError(f"day_files template {template!r}: needs one <stream> and one of {', '.join(DAY_TOKENS)}")
    rx, fmt = DAY_TOKENS[token[0]]
    pieces = re.split(r"(<stream>|" + re.escape(token[0]) + ")", template)
    out = "".join(r"(?P<stream>[A-Za-z0-9_.-]+)" if p == "<stream>" else rx if p == token[0] else re.escape(p)
                  for p in pieces)
    return re.compile("^" + out + "$"), fmt


def classify(manifest: Mapping[str, Any], layout: Mapping[str, Any]):
    """Every manifest row as a base file or as the day file of a stream and a day: (base rows, {stream: {day:
    [rows]}}, problems). A row that is neither, or both, is a problem, one line naming the path; so is a path
    that matches a template with a day that does not exist (20260231)."""
    templates = [template_regex(t) for t in layout["day_files"]]
    base: list[_Row] = []
    days: dict[str, dict[date, list[_Row]]] = {}
    problems: list[str] = []
    for row in manifest["files"]:
        p = row["path"]
        is_base = any(fnmatch.fnmatchcase(p, pat) for pat in layout["base"])
        hit, bad_day = None, False
        for rx, fmt in templates:
            m = rx.match(p)
            if m:
                try:
                    hit = (m["stream"], datetime.strptime(m["day"], fmt).date())
                except ValueError:
                    bad_day = True
                break
        if bad_day:
            problems.append(f"{p}: its day does not exist")
        elif is_base and hit:
            problems.append(f"{p}: both a base file and a day file")
        elif is_base:
            base.append(row)
        elif hit:
            days.setdefault(hit[0], {}).setdefault(hit[1], []).append(row)
        else:
            problems.append(f"{p}: the layout covers it neither as a base file nor as a day file")
    return base, days, problems


def day_words(start: datetime, end: datetime) -> dict[str, date]:
    """The three day words of a window [start, end), in UTC. Both instants carry an offset."""
    for t in (start, end):
        if t.tzinfo is None:
            raise ValueError(f"{t.isoformat()}: a window instant needs an offset")
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    return {"start day": start.date(), "last day": (end - timedelta(milliseconds=1)).date(), "end day": end.date()}


def day_range(expr_from: str, expr_to: str, words: Mapping[str, date], first: date, last: date):
    """`from` and `to` of a part -> (first day, last day), clipped to the part's own [first, last]; None when
    nothing is left. `first day` is `first`, the part's earliest day in the manifest."""
    def at(expr: str) -> date:
        m = RE_WORD.fullmatch(expr) if isinstance(expr, str) else None
        if not m:
            raise ValueError(f"{expr!r}: {_DAY_EXPR} (days)")
        d = first if m[1] == "first day" else words[m[1]]
        return d + timedelta(days=int(m[3]) * (1 if m[2] == "+" else -1)) if m[2] else d
    a, b = max(at(expr_from), first), min(at(expr_to), last)
    return (a, b) if a <= b else None


def fetch_problems(fetch: Any) -> list[str]:
    """What is wrong with the shape of one data entry's `fetch` block, {part: {streams, from, to, default}}. This
    is the check for the moment an env.yaml loads: no manifest is read, so the file loads whatever artifact is
    later bound to the entry."""
    if not isinstance(fetch, Mapping):
        return ["a mapping of parts: {<part>: {streams, from, to, default}}"]
    out: list[str] = []
    claimed: dict[str, str] = {}
    stars = 0
    for part, decl in fetch.items():
        if not (isinstance(part, str) and RE_PART.fullmatch(part)):
            out.append(f"part {part!r}: not a part name")
        if not isinstance(decl, Mapping):
            out.append(f"part {part}: a mapping with the keys {', '.join(PART_KEYS)}")
            continue
        out += [f"part {part}: unknown key {k!r}" for k in decl if k not in PART_KEYS]
        streams = decl.get("streams")
        if streams == "*":
            stars += 1
        elif not (isinstance(streams, list) and streams
                  and all(isinstance(s, str) and RE_STREAM.fullmatch(s) for s in streams)):
            out.append(f"part {part}: streams: a list of stream names, or \"*\"")
        else:
            for s in streams:
                if s in claimed:
                    out.append(f"stream {s!r} is in two parts ({claimed[s]}, {part})")
                claimed[s] = part
        for k in ("from", "to"):
            if not (isinstance(decl.get(k), str) and RE_WORD.fullmatch(decl[k])):
                out.append(f"part {part}: {k}: {_DAY_EXPR}")
        if not isinstance(decl.get("default", True), bool):
            out.append(f"part {part}: default: true or false")
    if stars > 1:
        out.append("\"*\" may be the streams of one part only")
    return out


def switch_problems(fetch: Mapping[str, Any], parts_on: Any) -> list[str]:
    """What is wrong with a run's switches {part: true | false} for a fetch block that passed fetch_problems. A
    switch may turn on a part whose `default` is false; `false` for such a part changes nothing; a part whose
    `default` is true is given to every run and takes no switch; a part the block does not declare is refused."""
    if parts_on is None:
        return []
    if not isinstance(parts_on, Mapping):
        return ["parts: a mapping {<part>: true}"]
    out = []
    for part, value in parts_on.items():
        if part not in fetch:
            out.append(f"part {part}: fetch declares no such part (it has {', '.join(fetch) or 'none'})")
        elif not isinstance(value, bool):
            out.append(f"part {part}: true or false")
        elif fetch[part].get("default", True):
            out.append(f"part {part} is given to every run")
    return out


def _whole(manifest: Mapping[str, Any]) -> dict[str, Any]:
    files = sorted(manifest["files"], key=lambda r: r["path"])
    return {"whole": True, "files": files, "parts": {}, "streams": {}, "count": len(files),
            "bytes": sum(r["size"] for r in files), "digest": selection_digest(files), "of_part": {}}


def _streams_of(decl: Mapping[str, Any], days: Mapping[str, Any], named: set[str]) -> list[str]:
    """The streams a part asks for: its list, or for "*" every stream of the artifact that no part names."""
    return sorted(set(days) - named) if decl["streams"] == "*" else list(decl["streams"])


def select(manifest: Mapping[str, Any], layout: Mapping[str, Any] | None, fetch: Mapping[str, Any] | None,
           window: tuple[datetime, datetime | None] | None = None,
           parts_on: Mapping[str, bool] | None = None) -> dict[str, Any]:
    """The files a run is given of one data entry (the module docstring has the rules and the result's keys).
    `window` is the run's [start, end); `parts_on` its switches. With no `layout` or no `fetch` the artifact is
    given whole and the window is not looked at. SelectionError says why a run cannot be given the entry."""
    if layout is None or fetch is None:
        return _whole(manifest)
    problems = fetch_problems(fetch) or switch_problems(fetch, parts_on)
    if problems:
        raise SelectionError("; ".join(problems))
    if window is None or window[1] is None:
        raise SelectionError("the entry is fetched by day, and the run has no window end")
    base, days, problems = classify(manifest, layout)
    if problems:
        raise SelectionError("; ".join(problems[:5]))
    named = {s for decl in fetch.values() if decl["streams"] != "*" for s in decl["streams"]}
    if not any(decl["streams"] == "*" for decl in fetch.values()):
        unnamed = sorted(set(days) - named)
        if unnamed:
            raise SelectionError("the artifact holds streams that no part of fetch names: " + ", ".join(unnamed),
                                 streams=unnamed)
    words = day_words(window[0], window[1])
    files: list[_Row] = list(base)
    parts: dict[str, dict[str, str]] = {}
    streams: dict[str, list[str]] = {}
    of_part: dict[str, tuple[str, date]] = {}
    for part, decl in fetch.items():
        if not (decl.get("default", True) or (parts_on or {}).get(part)):
            continue                                    # a part that is off is not looked at
        wanted = _streams_of(decl, days, named)
        held = [s for s in wanted if s in days]         # a stream the artifact does not hold gives no file
        if not held:
            raise SelectionError(f"part {part}: the artifact holds none of its streams"
                                 + ("" if decl["streams"] == "*" else f" ({', '.join(wanted)})"),
                                 part=part, streams=wanted)
        first = min(min(days[s]) for s in held)
        last = max(max(days[s]) for s in held)
        rng = day_range(decl["from"], decl["to"], words, first, last)
        if rng is None:
            raise SelectionError(f"part {part}: no day of it lies in the range this window asks for "
                                 f"(the artifact holds {first} to {last})", part=part)
        parts[part] = {"first": rng[0].isoformat(), "last": rng[1].isoformat()}
        streams[part] = sorted(held)
        for s in held:
            for d, rows in days[s].items():
                if rng[0] <= d <= rng[1]:
                    files += rows
                    for r in rows:
                        of_part[r["path"]] = (part, d)
    files.sort(key=lambda r: r["path"])
    return {"whole": False, "files": files, "parts": parts, "streams": streams, "count": len(files),
            "bytes": sum(r["size"] for r in files), "digest": selection_digest(files), "of_part": of_part}


def files_of(manifest: Mapping[str, Any], layout: Mapping[str, Any] | None, fetch: Mapping[str, Any] | None,
             parts: Mapping[str, Mapping[str, str]],
             streams: Mapping[str, Sequence[str]] | None = None) -> list[_Row]:
    """The rows of a recorded selection, in path order: the base files and, for each recorded part, the day files
    of its streams from its first to its last day. A later command (a grade, a resume, a status) checks a folder
    against these rows; their selection_digest is the one the record keeps. `streams` are the record's own,
    {part: [stream]} (record_of): with them the rows follow from the record and the manifest alone, and `fetch`,
    the environment's block as it is now, is read only for a part they do not name (a record that keeps none).
    With no `layout`, or with neither `fetch` nor `streams`, the record was of the whole artifact: every row."""
    if layout is None or (fetch is None and streams is None):
        return sorted(manifest["files"], key=lambda r: r["path"])
    base, days, problems = classify(manifest, layout)
    if problems:
        raise SelectionError("; ".join(problems[:5]))
    named = {s for decl in (fetch or {}).values() if decl["streams"] != "*" for s in decl["streams"]}
    files: list[_Row] = list(base)
    for part, rng in parts.items():
        if streams is not None and part in streams:
            of_part = list(streams[part])
        elif fetch is None or part not in fetch:
            raise SelectionError(f"the record names the part {part}, which fetch no longer declares", part=part)
        else:
            of_part = _streams_of(fetch[part], days, named)
        a, b = date.fromisoformat(rng["first"]), date.fromisoformat(rng["last"])
        for s in of_part:
            for d, rows in days.get(s, {}).items():
                if a <= d <= b:
                    files += rows
    return sorted(files, key=lambda r: r["path"])


def part_days(manifest: Mapping[str, Any], layout: Mapping[str, Any],
              fetch: Mapping[str, Any]) -> dict[str, dict[date, list[_Row]]]:
    """The day files of each part of a fetch block, whether a run is given the part or not: {part: {day: [rows]}},
    the parts in the block's order and the days in theirs. A part of whose streams the artifact holds none has no
    day. What a status shows of a folder by part is read against this (which days of a part are all there)."""
    _, days, problems = classify(manifest, layout)
    if problems:
        raise SelectionError("; ".join(problems[:5]))
    named = {s for decl in fetch.values() if decl["streams"] != "*" for s in decl["streams"]}
    out: dict[str, dict[date, list[_Row]]] = {}
    for part, decl in fetch.items():
        by_day: dict[date, list[_Row]] = {}
        for s in _streams_of(decl, days, named):
            for d, rows in days.get(s, {}).items():
                by_day.setdefault(d, []).extend(rows)
        out[part] = dict(sorted(by_day.items()))
    return out


def selection_digest(rows: Iterable[_Row]) -> str:
    """The manifest digest's rule over the selected rows only: sha256 over "<path> <size> <sha256>\\n" in path
    order. For every row of a manifest it is the manifest's digest."""
    h = hashlib.sha256()
    for row in sorted(rows, key=lambda r: r["path"]):
        h.update(f"{row['path']} {row['size']} {row['sha256']}\n".encode("utf-8"))
    return h.hexdigest()


def record_of(selection: Mapping[str, Any]) -> dict[str, Any]:
    """What a run record keeps of a selection: whether it is the whole artifact, the days of each part, the
    number of files, their bytes and the selection digest; and, for a selection by day, the streams of each part
    (`streams`), so that files_of() turns the days back into rows with no other input than the manifest and the
    layout."""
    return {"whole": selection["whole"], "parts": dict(selection["parts"]),
            **({} if selection["whole"] else {"streams": {p: list(s) for p, s in selection["streams"].items()}}),
            "files": selection["count"], "bytes": selection["bytes"], "digest": selection["digest"]}


def missing_by_part(selection: Mapping[str, Any], have: set[str]):
    """The selected files whose path is not in `have`, grouped for a message such as "these days are not
    published": (how many files, {part: [(first day, last day), ...]} as runs of consecutive days, how many of
    them are base files)."""
    lacking = [r["path"] for r in selection["files"] if r["path"] not in have]
    by_part: dict[str, set[date]] = {}
    base = 0
    for p in lacking:
        if p in selection["of_part"]:
            part, d = selection["of_part"][p]
            by_part.setdefault(part, set()).add(d)
        else:
            base += 1
    out: dict[str, list[tuple[date, date]]] = {}
    for part, ds in by_part.items():
        runs: list[tuple[date, date]] = []
        for d in sorted(ds):
            if runs and d == runs[-1][1] + timedelta(days=1):
                runs[-1] = (runs[-1][0], d)
            else:
                runs.append((d, d))
        out[part] = runs
    return len(lacking), out, base
