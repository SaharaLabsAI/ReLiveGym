"""What a data recipe imports.

A recipe is one Python script that builds data artifacts from their public source, on the machine of the person
who wants them. `rgym data build NAME` (src/rgym/driver/recipes.py) starts it with the interpreter rgym itself runs
under, with no container:

    <python> <recipe.py> --out DIR --work DIR --artifact NAME [--artifact NAME]... [--window START END]

    --out DIR            the recipe writes each artifact into DIR/<artifact name>/ and its report into DIR/recipe.json
    --work DIR           a folder that is kept between runs: what the recipe leaves there (the responses its clients
                         fetched) lets a second run go on where the first one stopped
    --artifact NAME      every artifact the registry builds with this recipe. rgym always names all of them, so a
                         truth set is made from the same rows as the data it describes
    --window START END   only for a recipe that can build a part of its span: two instants with an offset, the end
                         exclusive. The recipe builds the whole UTC days that cover them, and whatever its truth
                         sets need after the end. Without the flag it builds its whole span, which it knows itself

Progress is one line per step on stderr. A line that starts with `error: ` is not progress: it is the reason the
recipe gives when it ends without building, and rgym prints it as its own message.

Exit codes: 0 built; 2 wrong arguments, or a variable the recipe needs is not set; 3 the source no longer serves
what is needed; 4 the source cannot be reached or refuses this machine; anything else: failed.

The report, DIR/recipe.json:

    {"schema": "rgym/recipe/v1",
     "built":   {<artifact name>: {"window": {"start", "end"} | null, "rows": {<what>: <count>}}},
     "skipped": {<artifact name>: <why>},
     "sources": [{"name", "url", "requests", "first_wall_iso", "last_wall_iso", "cached"}]}

`window` is null for an artifact that covers its whole span. `requests` counts what this run asked the source;
`cached` counts the answers it took from --work instead.

A recipe written with this module is one function and two lines:

    from rgym import recipe

    def build(run: recipe.Run) -> None:
        ...

    if __name__ == "__main__":
        raise SystemExit(recipe.main(build, window=True))

`main` reads the arguments, calls `build` with a `Run`, writes the report and turns the exceptions below into the
exit codes. A recipe may import the standard library, `yaml`, this module, and modules of its own content root
(the folder that holds `datasets/`), which it loads by path with `Run.module` or `load_module`: a rule that the
environment or the grader already implements is then used from where it is, not copied.

    Run                 what `build` receives: the folders, the artifact names, the window, the content root; and
                        client(), dir(), built(), skip(), say(), need(), module()
    Client              GET requests to one source: a fixed client name, a rate limit, retries, and the answers kept
                        under --work
    RateLimiter         at most N calls a second, over every thread that shares it
    write_json, write_jsonl, sqlite_store, insert_rows     writers whose bytes depend only on the rows
    load_module, content_root
    Usage, Gone, Unreachable, HttpError     how a recipe ends without building (exit 2, 3, 4, 1)

Requests to an outside service carry `User-Agent: rgym-recipe/<rgym version>` and nothing else that identifies the
person, the machine or a project. The one exception is a source that requires a contact from every client: the
person supplies it in a variable, and the recipe passes it as `user_agent`.

A recipe is tested without the network by calling `build` with a `Run` whose `transport` is a function of the
test's own: `Run(out, work, names, window, root, transport=fake)`; every client the run makes then asks `fake`.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import importlib.metadata
import importlib.util
import json
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

__all__ = ["SCHEMA", "REPORT", "ERROR_PREFIX", "Run", "Client", "RateLimiter", "RecipeExit", "Usage", "Gone",
           "Unreachable", "HttpError", "main", "client_name", "write_json", "write_jsonl", "sqlite_store",
           "insert_rows", "load_module", "content_root", "parse_instant", "iso"]

SCHEMA = "rgym/recipe/v1"
REPORT = "recipe.json"
ERROR_PREFIX = "error: "            # a stderr line with this prefix is the recipe's reason for ending, not progress
RETRIED = (429, 500, 502, 503, 504)  # answers worth asking again
REFUSED = {403: "forbidden", 451: "restricted location"}   # the source will not serve this machine
ABSENT = (404, 410)                 # the source does not serve this any more
HEADERS_OF_THE_CLIENT = ("user-agent", "from", "referer")   # never taken from a recipe's `headers`

# (url, headers, timeout in seconds) -> (status, headers, body); OSError when the host cannot be reached
Transport = Callable[[str, Mapping[str, str], float], tuple[int, Mapping[str, str], bytes]]


class RecipeExit(Exception):
    """A recipe that ends without building. The message's lines are the reason; `code` is the exit code."""
    code = 1

    @property
    def lines(self) -> list[str]:
        return [line for line in str(self).splitlines() if line.strip()] or [type(self).__name__]


class Usage(RecipeExit):
    """Wrong arguments, or a variable the recipe needs is not set."""
    code = 2


class Gone(RecipeExit):
    """The source no longer serves what the recipe needs."""
    code = 3


class Unreachable(RecipeExit):
    """The source cannot be reached, or refuses this machine."""
    code = 4


class HttpError(RecipeExit):
    """An answer the client has no rule for; `status`, `url` and the start of the `body` are kept."""

    def __init__(self, status: int, url: str, body: bytes = b""):
        self.status, self.url, self.body = status, url, body
        host = urllib.parse.urlsplit(url).netloc
        super().__init__(f"{host} answered HTTP {status} for {urllib.parse.urlsplit(url).path}: "
                         f"{body[:200].decode('utf-8', 'replace').strip()}")


def version() -> str:
    """The installed rgym's version; "0" when it runs from a folder that was never installed."""
    try:
        return importlib.metadata.version("rgym")
    except importlib.metadata.PackageNotFoundError:
        return "0"


def client_name() -> str:
    """The client name every recipe sends: `rgym-recipe/<rgym version>`."""
    return f"rgym-recipe/{version()}"


def iso(t: datetime) -> str:
    """An instant as `2026-03-01T00:00:00Z` (UTC, whole seconds)."""
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_instant(text: str) -> datetime:
    """An instant written with an offset (`Z` or `+hh:mm`), in UTC. ValueError for anything else."""
    t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"{text!r}: write the offset (2026-03-01T00:00:00Z)")
    return t.astimezone(timezone.utc)


def _wall() -> str:
    return iso(datetime.now(timezone.utc))


# ------------------------------------------------------------------- client

class RateLimiter:
    """At most `per_second` calls of wait() a second, over every thread that shares the limiter: each call takes
    the next free slot and sleeps until it."""

    def __init__(self, per_second: float, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        if per_second <= 0:
            raise ValueError("per_second must be above 0")
        self.interval = 1.0 / per_second
        self._clock, self._sleep = clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            slot = max(self._clock(), self._next)
            self._next = slot + self.interval
        delay = slot - self._clock()
        if delay > 0:
            self._sleep(delay)


_OPENER = urllib.request.build_opener()
_OPENER.addheaders = []             # the library's own client name is never added: every request carries ours


def _urlopen(url: str, headers: Mapping[str, str], timeout: float) -> tuple[int, Mapping[str, str], bytes]:
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with _OPENER.open(request, timeout=timeout) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()) if e.headers else {}, e.read()
    except http.client.HTTPException as e:             # a broken answer: treated as a host that cannot be reached
        raise OSError(str(e)) from None


class Client:
    """GET requests to one source.

        client = run.client("Binance", "https://data-api.binance.vision/api/v3/klines", per_second=5)
        rows = client.get_json(client.url, {"symbol": "BTCUSDT", "interval": "5m"})

    - **Who it says it is:** `User-Agent: rgym-recipe/<version>`, `Accept-Encoding: gzip`, and the `headers` the
      recipe adds for the source's own needs (`Accept`). A header that says who is asking (`From`, `Referer`, another
      `User-Agent`) is refused in `headers`. `user_agent` replaces the client name only for a source that requires a
      contact from every client, with a value the person supplied.
    - **How fast:** at most `per_second` requests a second (`limiter` shares one limit between clients).
    - **Again:** a host that cannot be reached and the answers 429, 500, 502, 503, 504 (and `retry_statuses`) are
      asked again `retries` times, after 1, 2, 4, ... seconds or the answer's own `Retry-After`.
    - **What ends the recipe:** the host cannot be reached, keeps answering one of those, or answers 403 or 451:
      Unreachable (exit 4). 404 or 410: Gone (exit 3). Any other answer of 400 or above: HttpError (exit 1). A recipe
      that knows better catches the exception.
    - **Kept:** with `cache`, a folder under --work, every answer is kept under the sha256 of its URL and a later
      get() of the same URL reads it back with no request, so a second run goes on where the first stopped.
      `fresh=True` asks the source in any case. `rgym data build --clean` empties the folder.
    """

    def __init__(self, name: str, url: str, *, per_second: float, user_agent: str | None = None,
                 headers: Mapping[str, str] | None = None, timeout: float = 60.0, retries: int = 4,
                 retry_statuses: Iterable[int] = (), cache: str | os.PathLike | None = None,
                 limiter: RateLimiter | None = None, transport: Transport | None = None,
                 sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] | None = None):
        own = [k for k in (headers or {}) if k.lower() in HEADERS_OF_THE_CLIENT]
        if own:
            raise ValueError(f"{', '.join(own)}: a recipe does not set who is asking (see user_agent)")
        self.name, self.url = name, url
        self.headers = {"User-Agent": user_agent or client_name(), "Accept-Encoding": "gzip", **(headers or {})}
        self.timeout, self.retries = timeout, retries
        self.retried = (*RETRIED, *retry_statuses)
        self.cache = Path(cache) if cache is not None else None
        self.limiter = limiter or RateLimiter(per_second, sleep=sleep)
        self._transport = transport or _urlopen
        self._sleep = sleep
        self._say = say or (lambda line: None)
        self._lock = threading.Lock()
        self.requests = self.cached = 0
        self.first_wall_iso: str | None = None
        self.last_wall_iso: str | None = None

    def get(self, url: str, params: Mapping[str, Any] | None = None, *, fresh: bool = False) -> bytes:
        """The body of `url` (with `params` as its query), from --work when it was fetched before."""
        url = _with_query(url, params)
        kept = self._kept(url)
        if kept is not None and not fresh and kept.is_file():
            with self._lock:
                self.cached += 1
            return kept.read_bytes()
        body = self._ask(url)
        if kept is not None:
            kept.parent.mkdir(parents=True, exist_ok=True)
            part = kept.with_name(f"{kept.name}.{os.getpid()}.{threading.get_ident()}.part")
            part.write_bytes(body)
            os.replace(part, kept)                      # a stopped run leaves no half-written answer
        return body

    def get_json(self, url: str, params: Mapping[str, Any] | None = None, *, fresh: bool = False,
                 check: Callable[[Any], Any] | None = None) -> Any:
        """get(), parsed as JSON. An answer that is not JSON is not kept, and ends the recipe (exit 1). `check` runs
        on the parsed answer before it is returned: when it raises (an error the source wrote inside a 200 answer),
        the answer is not kept either, so that the next run asks the source again, and the exception goes on."""
        body = self.get(url, params, fresh=fresh)
        try:
            payload = json.loads(body)
        except ValueError:
            self.forget(url, params)
            full = _with_query(url, params)
            raise RecipeExit(f"{urllib.parse.urlsplit(full).netloc} answered something that is not JSON for "
                             f"{urllib.parse.urlsplit(full).path}") from None
        if check is not None:
            try:
                check(payload)
            except Exception:
                self.forget(url, params)
                raise
        return payload

    def forget(self, url: str, params: Mapping[str, Any] | None = None) -> None:
        """Drop the kept answer of `url` (with `params`), so that the next get() of it asks the source again."""
        kept = self._kept(_with_query(url, params))
        if kept is not None:
            kept.unlink(missing_ok=True)

    def report(self) -> dict[str, Any]:
        """This client's line of the report's `sources`."""
        return {"name": self.name, "url": self.url, "requests": self.requests,
                "first_wall_iso": self.first_wall_iso, "last_wall_iso": self.last_wall_iso, "cached": self.cached}

    def _kept(self, url: str) -> Path | None:
        return None if self.cache is None else self.cache / hashlib.sha256(url.encode("utf-8")).hexdigest()

    def _ask(self, url: str) -> bytes:
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc
        for attempt in range(self.retries + 1):
            self.limiter.wait()
            now = _wall()
            with self._lock:
                self.requests += 1
                self.first_wall_iso = self.first_wall_iso or now
                self.last_wall_iso = now
            try:
                status, headers, body = self._transport(url, self.headers, self.timeout)
            except OSError as e:
                if attempt == self.retries:
                    raise Unreachable(f"cannot reach {host} (no network?)") from None
                self._again(f"{host}: {e}", None, attempt)
                continue
            if status in self.retried:
                if attempt == self.retries:
                    raise Unreachable(f"{host} keeps answering HTTP {status}")
                self._again(f"{host}: HTTP {status}", _header(headers, "retry-after"), attempt)
                continue
            if status in REFUSED:
                raise Unreachable(f"{host} refused this machine (HTTP {status}, {REFUSED[status]})")
            if status in ABSENT:
                raise Gone(f"{host} answers HTTP {status} for {parts.path}")
            if status >= 400:
                raise HttpError(status, url, body)
            if (_header(headers, "content-encoding") or "").lower() == "gzip":
                body = gzip.decompress(body)
            return body
        raise AssertionError("unreachable")

    def _again(self, what: str, retry_after: str | None, attempt: int) -> None:
        try:
            wait = min(float(retry_after), 60.0) if retry_after else float(min(2 ** attempt, 30))
        except ValueError:                              # a Retry-After that is a date: the usual wait
            wait = float(min(2 ** attempt, 30))
        self._say(f"{what}; asking again in {wait:g} s")
        self._sleep(wait)


def _with_query(url: str, params: Mapping[str, Any] | None) -> str:
    return url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params) if params else url


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for k, v in headers.items():
        if k.lower() == name:
            return v
    return None


# ------------------------------------------------------------------ writers

def write_json(path: str | os.PathLike, value: Any) -> None:
    """`value` as one JSON document: keys sorted, one space of indent, a final newline."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def write_jsonl(path: str | os.PathLike, rows: Iterable[Any], *, key: Callable[[Any], Any] | None = None,
                sort_keys: bool = True) -> int:
    """One compact JSON value a line. The rows are written in the order given, or sorted by `key`; an object's
    keys are sorted unless `sort_keys` is false. Returns the number of rows."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with p.open("wb") as f:
        for row in (sorted(rows, key=key) if key is not None else rows):
            f.write(json.dumps(row, separators=(",", ":"), sort_keys=sort_keys).encode("utf-8") + b"\n")
            n += 1
    return n


@contextmanager
def sqlite_store(path: str | os.PathLike, *, page_size: int = 4096, user_version: int = 0) -> Iterator[sqlite3.Connection]:
    """A new SQLite file at `path` whose bytes depend only on the statements run and on the SQLite library: a fixed
    page size, no journal, and a VACUUM when the block ends. The block creates the tables, inserts the rows in a
    fixed order (insert_rows) and creates the indexes last. A block that raises leaves no file."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.unlink(missing_ok=True)
    con = sqlite3.connect(str(p), isolation_level=None)
    try:
        con.execute(f"PRAGMA page_size = {int(page_size)}")
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.execute(f"PRAGMA user_version = {int(user_version)}")
        con.execute("BEGIN")
        yield con
        con.execute("COMMIT")
        con.execute("VACUUM")
    except BaseException:
        con.close()
        p.unlink(missing_ok=True)
        raise
    con.close()


def insert_rows(con: sqlite3.Connection, table: str, rows: Iterable[Sequence[Any]], *,
                key: Callable[[Sequence[Any]], Any] | None = None, batch: int = 10_000) -> int:
    """Insert `rows` (one sequence of values a row, in the table's column order) in the order given, or sorted by
    `key`. Returns the number of rows."""
    n, block, sql = 0, [], None
    for row in (sorted(rows, key=key) if key is not None else rows):
        if sql is None:
            sql = f"INSERT INTO {table} VALUES ({','.join('?' * len(row))})"
        block.append(tuple(row))
        if len(block) >= batch:
            con.executemany(sql, block)
            n, block = n + len(block), []
    if block:
        con.executemany(sql, block)
    return n + len(block)


# ---------------------------------------------------- the content root, modules

def content_root(start: str | os.PathLike) -> Path:
    """The folder that holds `datasets/registry.yaml`, walking up from `start` (a recipe's own file)."""
    here = Path(start).resolve()
    for folder in (here, *here.parents):
        if (folder / "datasets" / "registry.yaml").is_file():
            return folder
    raise Usage(f"no folder above {here} holds datasets/registry.yaml: a recipe lives under its content root")


def load_module(path: str | os.PathLike, name: str | None = None) -> ModuleType:
    """The Python file at `path` as a module, under `name` (default: the file's stem). Its folder goes to the end
    of the import path, so the file's own imports of its neighbours work. Loading the same file twice gives the
    same module; a `name` that another file holds already is refused."""
    p = Path(path).resolve()
    name = name or p.stem
    held = sys.modules.get(name)
    if held is not None:
        if getattr(held, "__file__", None) and Path(held.__file__).resolve() == p:
            return held
        raise ValueError(f"{p}: a module named {name!r} is loaded from {getattr(held, '__file__', '?')}; "
                         "pass another name")
    spec = importlib.util.spec_from_file_location(name, p)
    if spec is None or spec.loader is None:
        raise ValueError(f"{p}: not a Python file")
    if str(p.parent) not in sys.path:
        sys.path.append(str(p.parent))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


# ---------------------------------------------------------------------- run

class Run:
    """One run of a recipe: what `build(run)` receives.

        out, work      the two folders (Path)
        artifacts      the artifact names asked for, in the registry's order
        window         (start, end) as UTC datetimes, or None: the whole span
        root           the recipe's content root, the folder that holds `datasets/`

        wants(name)    whether `name` was asked for
        dir(name)      out/<name>/, made: the recipe writes that artifact's files there
        days()         the whole UTC days that cover the window, as dates
        day_window()   those days as (start, end): what a recipe that builds whole days reports to built()
        client(...)    a Client whose answers are kept under work/http/<name>/ and that enters the report
        module(path)   a module of the content root, by its path there (load_module)
        need(var, why) the value of a variable the recipe cannot run without; Usage(why) when it is not set
        say(line)      one line of progress
        built(name, rows=..., window=...)   `name` is complete in dir(name)
        skip(name, why)                     `name` is not built in this run, and why
    """

    def __init__(self, out: str | os.PathLike, work: str | os.PathLike, artifacts: Iterable[str],
                 window: tuple[datetime, datetime] | None = None, root: str | os.PathLike | None = None, *,
                 transport: Transport | None = None, sleep: Callable[[float], None] = time.sleep,
                 env: Mapping[str, str] | None = None, log: Callable[[str], None] | None = None):
        self.out, self.work = Path(out), Path(work)
        self.artifacts = tuple(artifacts)
        self.window = window
        self.root = Path(root) if root is not None else None
        self._transport, self._sleep = transport, sleep
        self._env = os.environ if env is None else env
        self._log = log or (lambda line: print(line, file=sys.stderr, flush=True))
        self._clients: list[Client] = []
        self._built: dict[str, dict[str, Any]] = {}
        self._skipped: dict[str, str] = {}

    def wants(self, name: str) -> bool:
        return name in self.artifacts

    def dir(self, name: str) -> Path:
        if name not in self.artifacts:
            raise Usage(f"{name} was not asked for (--artifact): this run builds {', '.join(self.artifacts)}")
        d = self.out / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def days(self) -> list[date]:
        if self.window is None:
            raise Usage("this run has no window: the recipe builds its whole span")
        first = self.window[0].astimezone(timezone.utc).date()
        last = (self.window[1].astimezone(timezone.utc) - timedelta(microseconds=1)).date()
        return [first + timedelta(days=i) for i in range((last - first).days + 1)]

    def day_window(self) -> tuple[datetime, datetime]:
        days = self.days()
        start = datetime(days[0].year, days[0].month, days[0].day, tzinfo=timezone.utc)
        return start, start + timedelta(days=len(days))

    def client(self, name: str, url: str, *, per_second: float, **options: Any) -> Client:
        options.setdefault("cache", self.work / "http" / name.lower().replace(" ", "-").replace("/", "-"))
        options.setdefault("transport", self._transport)
        options.setdefault("sleep", self._sleep)
        options.setdefault("say", self.say)
        c = Client(name, url, per_second=per_second, **options)
        self._clients.append(c)
        return c

    def module(self, path: str | os.PathLike, name: str | None = None) -> ModuleType:
        if self.root is None:
            raise Usage("this run has no content root: no folder above the recipe holds datasets/registry.yaml")
        return load_module(self.root / path, name)

    def need(self, var: str, why: str) -> str:
        value = (self._env.get(var) or "").strip()
        if not value:
            raise Usage(why)
        return value

    def say(self, line: str) -> None:
        self._log(str(line))

    def built(self, name: str, *, rows: Mapping[str, int], window: tuple[datetime, datetime] | None) -> None:
        """`name` is complete. `rows` counts what it holds; `window` is what it covers, None for its whole span."""
        self.dir(name)
        self._built[name] = {"window": None if window is None else {"start": iso(window[0]), "end": iso(window[1])},
                             "rows": dict(rows)}
        self._skipped.pop(name, None)

    def skip(self, name: str, why: str) -> None:
        if name not in self.artifacts:
            raise Usage(f"{name} was not asked for (--artifact)")
        if name not in self._built:
            self._skipped[name] = why

    def report(self) -> dict[str, Any]:
        """The report as it stands; an artifact asked for and neither built nor skipped is listed as skipped."""
        skipped = dict(self._skipped)
        for name in self.artifacts:
            if name not in self._built:
                skipped.setdefault(name, "this recipe does not build it")
        return {"schema": SCHEMA, "built": dict(self._built), "skipped": skipped,
                "sources": [c.report() for c in self._clients]}

    def write_report(self) -> Path:
        self.out.mkdir(parents=True, exist_ok=True)
        write_json(self.out / REPORT, self.report())
        return self.out / REPORT


def _arguments(argv: Sequence[str] | None, window: bool) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="An rgym data recipe (started by `rgym data build`).")
    ap.add_argument("--out", required=True, metavar="DIR", help="where the artifacts and recipe.json are written")
    ap.add_argument("--work", required=True, metavar="DIR", help="kept between runs, so that a second run resumes")
    ap.add_argument("--artifact", action="append", required=True, metavar="NAME",
                    help="an artifact to build; given once for every artifact of this recipe")
    ap.add_argument("--window", nargs=2, metavar=("START", "END"), default=None,
                    help="build only the UTC days that cover these two instants (each with an offset; END exclusive)")
    a = ap.parse_args(argv)                             # argparse ends a wrong call with exit 2
    if a.window is not None:
        if not window:
            ap.error("this recipe builds its whole span: it takes no --window")
        try:
            a.window = (parse_instant(a.window[0]), parse_instant(a.window[1]))
        except ValueError as e:
            ap.error(f"--window: {e}")
        if not a.window[0] < a.window[1]:
            ap.error("--window: START must lie before END")
    return a


def main(build: Callable[[Run], None], *, window: bool = False, argv: Sequence[str] | None = None) -> int:
    """Run the recipe `build` as the command line at the top describes and return its exit code. `window` says
    whether the recipe can build a part of its span."""
    a = _arguments(argv, window)
    code = getattr(build, "__code__", None)            # the recipe's own file; the script run when `build` has none
    try:
        try:
            root = content_root(code.co_filename if code is not None else sys.argv[0])
        except Usage:
            root = None                                  # a recipe that loads no module needs none
        run = Run(a.out, a.work, a.artifact, a.window, root)
        run.work.mkdir(parents=True, exist_ok=True)
        build(run)
        run.write_report()
    except RecipeExit as e:
        for line in e.lines:
            print(ERROR_PREFIX + line, file=sys.stderr, flush=True)
        return e.code
    except KeyboardInterrupt:
        return 130
    return 0
