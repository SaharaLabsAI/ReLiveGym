"""``python -m rgym.restore <plan.json>``: one JSON line of counts on stdout and exit 0, or a message on
stderr and exit 1."""

import json
import sys

from . import run


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -m rgym.restore <plan.json>", file=sys.stderr)
        return 1
    try:
        with open(argv[0], encoding="utf-8") as f:
            plan = json.load(f)
        counts = run(plan)
    except Exception as e:                            # noqa: BLE001 — every failure is one line and exit 1
        print(f"restore: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    print(json.dumps(counts, separators=(",", ":")), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
