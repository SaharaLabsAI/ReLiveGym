"""The variables the driver reads from the shell and from `.env` in the current folder.

    read(path)      -> {name: value}    the `NAME=value` lines of the file ({} when there is none)
    load(path)      -> [name]           the command line calls it once: every RGYM_* variable of the file that the
                                        shell does not set is set, and the file is kept for key()
    key(name, env)  -> value | ""       the value of a key variable, by the order below
    where(name)     -> text | None      where key() would find it, in words, never the value (`rgym doctor`)

From `.env` rgym takes only what it uses. The variables whose name starts with `RGYM_`: where data lives
(`RGYM_DATA_ROOT`, and `RGYM_DATA_<ENV>_<NAME>` for one data entry), the host variables an environment's
env.yaml names for itself or its sidecars (`RGYM_HOST_*`), and a key of rgym's own (`RGYM_UPSTREAM_<NAME>`).
And the key variables a run declares, which are looked up by name; no other line of the file is used.

A key variable is declared under the name its provider gives it (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
`OPENROUTER_API_KEY`, an environment's `BRAVE_API_KEY`). Its value is the first of these that is set and
not empty:

    RGYM_UPSTREAM_<NAME> in the shell       a key for rgym alone, while <NAME> serves other tools
    RGYM_UPSTREAM_<NAME> in .env
    <NAME> in the shell
    <NAME> in .env

The value goes to the gate's container and nowhere else: the compose file names the variable, and
`Compose.env` hands `docker compose` the value under that name."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping

NAME = ".env"
PREFIX = "RGYM_"                    # every variable of rgym's own
OVERRIDE = "RGYM_UPSTREAM_"         # RGYM_UPSTREAM_<NAME> is used in place of the key variable <NAME>

_file: dict[str, str] = {}          # what load() read: key() looks declared key variables up in it
_copied: set[str] = set()           # the names load() set in the environment from the file (where() says `.env`)


def path() -> Path:
    """`.env` in the current folder."""
    return Path.cwd() / NAME


def read(file: Path | None = None) -> dict[str, str]:
    """Every `NAME=value` line of `file` (default: path()) as a mapping; a leading `export ` and one pair of
    quotes around the value are dropped. {} when there is no such file."""
    file = path() if file is None else Path(file)
    if not file.is_file():
        return {}
    out: dict[str, str] = {}
    for line in file.read_text().splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        k, sep, v = line.partition("=")
        k = k.strip()
        if sep and k and not k.startswith("#"):
            out[k] = v.strip().strip('"').strip("'")
    return out


def load(file: Path | None = None) -> list[str]:
    """Read `file` (default: path()), set every `RGYM_*` variable of it that is not set yet, and keep the file's
    mapping for key(). Returns the names set."""
    global _file, _copied
    _file = read(file)
    added = []
    for k, v in _file.items():
        if k.startswith(PREFIX) and not os.environ.get(k):
            os.environ[k] = v
            added.append(k)
    _copied = set(added)
    return added


def key(name: str, env: Mapping[str, str] | None = None) -> str:
    """The value of the key variable `name`, "" when it is set nowhere: `RGYM_UPSTREAM_<name>`, then `name`, each
    looked for in the shell and then in the `.env` that load() read. A mapping given as `env` stands for the
    whole environment: nothing else is consulted (the process's own environment still brings the file)."""
    sources: tuple[Mapping[str, str], ...] = (os.environ, _file) if env is None or env is os.environ else (env,)
    for n in (OVERRIDE + name, name):
        for src in sources:
            v = src.get(n)
            if v:
                return v
    return ""


def where(name: str) -> str | None:
    """Where key(name) finds its value, in words (`in the shell`, `in .env`, `as RGYM_UPSTREAM_<name> in .env`);
    None when it is set nowhere. The value itself is never returned. An `RGYM_*` variable that load() copied from
    the file into the environment is the file's, as long as it still holds the file's value."""
    for n in (OVERRIDE + name, name):
        if os.environ.get(n):
            copied = n in _copied and os.environ[n] == _file.get(n)
            label = f"in {NAME}" if copied else "in the shell"
        elif _file.get(n):
            label = f"in {NAME}"
        else:
            continue
        return label if n == name else f"as {n} {label}"
    return None
