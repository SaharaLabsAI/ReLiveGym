"""`python -m rgym.viewer serve --run DIR [--volumes DIR] [--bind HOST] [--port N] [--no-follow] [--poll S]
[--parts-url URL] [--allow-host NAME]…`: the viewer of one run directory, until Ctrl-C.

The viewer answers a request only when its Host header names this machine itself (127.0.0.1, localhost, [::1]),
so that a page of another site cannot read a run through the reader's browser. `--allow-host` adds a name, for a
viewer that is reached under another one.

An archived run directory (src/rgym/runarchive.py) is served from a checked view
in the view cache, removed on exit; the run directory is not touched.

`--parts-url`: the run directory holds a packed record's hot part
only, and the viewer asks that URL for the other parts when a page needs them, with the token from the
environment variable RGYM_VIEWER_PARTS_TOKEN. Finished mode only: it implies --no-follow and is refused with
--volumes.

Public: `main`.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PARTS_TOKEN_ENV = "RGYM_VIEWER_PARTS_TOKEN"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rgym.viewer", description="The episode viewer (read-only).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="serve one episode's record over HTTP")
    s.add_argument("--run", required=True, type=Path, help="the run directory (runs/<episode>)")
    s.add_argument("--volumes", type=Path, help="the mount root of the episode's volumes (live mode)")
    s.add_argument("--bind", default="127.0.0.1")
    s.add_argument("--port", type=int, default=7070)
    s.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                   help="a name the viewer is reached under, beside 127.0.0.1 and localhost (repeatable)")
    s.add_argument("--no-follow", action="store_true", help="read the record once; do not follow it")
    s.add_argument("--poll", type=float, default=1.0, help="seconds between two looks at the record")
    s.add_argument("--parts-url", help="ask this URL for the parts of a packed record that are not on disk "
                                       f"(finished mode; token in ${PARTS_TOKEN_ENV})")
    args = ap.parse_args(argv)
    if not (args.run / "episode.json").is_file():
        print(f"rgym: viewer: {args.run} is not a run directory (no episode.json)", file=sys.stderr)
        return 2
    if args.volumes is not None and not args.volumes.is_dir():
        print(f"rgym: viewer: {args.volumes} is not a directory", file=sys.stderr)
        return 2
    token = ""
    if args.parts_url is not None:
        if args.volumes is not None:
            print("rgym: viewer: --parts-url serves a finished record; it does not go with --volumes", file=sys.stderr)
            return 2
        if not args.parts_url.startswith(("http://", "https://")):
            print(f"rgym: viewer: --parts-url is not an http(s) URL: {args.parts_url!r:.200}", file=sys.stderr)
            return 2
        token = os.environ.get(PARTS_TOKEN_ENV, "")
        if not token:
            print(f"rgym: viewer: --parts-url needs the token in ${PARTS_TOKEN_ENV}", file=sys.stderr)
            return 2
    from rgym.viewer.server import serve
    if args.volumes is None and args.parts_url is None and any(
            os.path.lexists(args.run / n) for n in ("archive.json", "archive.tar.zst", ".archive.tar.zst.tmp")):
        return _serve_archived(args, serve)     # imported only here: the live viewer's image needs no zstandard
    serve(args.run, volumes=args.volumes, bind=args.bind, port=args.port,
          follow=False if args.no_follow or args.parts_url is not None else None, poll_s=args.poll,
          parts_url=args.parts_url, parts_token=token, hosts=args.allow_host)
    return 0


def _serve_archived(args: argparse.Namespace, serve) -> int:
    """An archived run (src/rgym/runarchive.py): a checked view of it, removed on exit."""
    from rgym import runarchive
    st = runarchive.state(args.run)
    if st != "archived":
        print(f"rgym: viewer: {args.run}: an archive is there but not a whole one ({st})", file=sys.stderr)
        return 2
    try:
        with runarchive.view(args.run) as vd:
            print(f"rgym: viewer: archived run, serving the view {vd} (removed on exit)", file=sys.stderr, flush=True)
            try:
                serve(vd, bind=args.bind, port=args.port, follow=False, poll_s=args.poll, hosts=args.allow_host)
            except KeyboardInterrupt:
                pass
    except KeyboardInterrupt:
        return 0
    except (runarchive.ArchiveError, OSError) as e:
        print(f"rgym: viewer: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
