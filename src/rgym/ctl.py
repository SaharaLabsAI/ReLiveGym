"""One-shot HTTP client for in-container healthchecks.

    python -m rgym.ctl <METHOD> <URL> [<json-body>] [--timeout S]

Prints the response body on stdout and exits 0 when the status is 2xx.
Anything else exits 22 with the response body (or, when there is no
response, a one-line reason) on stderr. A malformed command line exits 2.

Standard library only: this module runs as the Compose healthcheck of every
harness container and must not pull in aiohttp or anything else from `rgym`.
"""

from __future__ import annotations

import argparse
import sys
import urllib.error
import urllib.request
from typing import Sequence

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_FAIL = 22          # same code as `curl --fail`
DEFAULT_TIMEOUT_S = 10.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # a 3xx is "not 2xx": report it instead of following it
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) ignores http_proxy/https_proxy/no_proxy: the target is
    # always a harness server addressed directly.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def request(method: str, url: str, body: bytes | None = None,
            timeout: float = DEFAULT_TIMEOUT_S) -> tuple[int, bytes]:
    """Send one request. Returns (status, body) for any HTTP response;
    raises OSError (URLError, timeout, connection errors) when there is none."""
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with _opener().open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m rgym.ctl",
        description="One-shot HTTP request: body on stdout, exit 0 on 2xx, 22 otherwise.")
    p.add_argument("method", metavar="METHOD")
    p.add_argument("url", metavar="URL")
    p.add_argument("body", metavar="json-body", nargs="?", default=None)
    p.add_argument("--timeout", metavar="S", type=float, default=DEFAULT_TIMEOUT_S,
                   help="socket timeout in seconds (default %(default)g)")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:             # argparse: 2 on a usage error, 0 on --help
        return e.code if isinstance(e.code, int) else EXIT_USAGE
    method = args.method.upper()
    if not method.isalpha():
        parser.print_usage(sys.stderr)
        print(f"python -m rgym.ctl: error: bad method {args.method!r}", file=sys.stderr)
        return EXIT_USAGE
    if not args.url.lower().startswith(("http://", "https://")):
        parser.print_usage(sys.stderr)
        print(f"python -m rgym.ctl: error: URL must be http:// or https://, got {args.url!r}",
              file=sys.stderr)
        return EXIT_USAGE
    if not args.timeout > 0:
        parser.print_usage(sys.stderr)
        print("python -m rgym.ctl: error: --timeout must be > 0", file=sys.stderr)
        return EXIT_USAGE

    body = args.body.encode("utf-8") if args.body is not None else None
    try:
        status, payload = request(method, args.url, body, args.timeout)
    except (OSError, ValueError) as e:  # refused, unreachable, timeout, bad URL, bad status line
        reason = getattr(e, "reason", None) or e
        print(f"rgym.ctl: {method} {args.url}: {reason}", file=sys.stderr)
        return EXIT_FAIL
    except Exception as e:              # http.client.HTTPException and friends
        print(f"rgym.ctl: {method} {args.url}: {type(e).__name__}: {e}", file=sys.stderr)
        return EXIT_FAIL

    ok = 200 <= status < 300
    out = sys.stdout if ok else sys.stderr
    out.flush()
    out.buffer.write(payload)
    out.flush()
    return EXIT_OK if ok else EXIT_FAIL


if __name__ == "__main__":
    sys.exit(main())
