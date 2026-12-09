#!/usr/bin/env python3
"""
CLI wrapper for the corp-actions-reconciler skill.

    from quant_garage.skills.corp_actions import run, render
    payload = run("examples/sample-positions.csv")

CLI:
    python3 examples/run-corp-actions.py examples/sample-positions.csv --format render
"""
from __future__ import annotations

import argparse
import json
import os
import sys

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from quant_garage.output import use_utf8_output  # noqa: E402

use_utf8_output()

from quant_garage.skills.corp_actions import run, render


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="run-corp-actions",
        description="Reconcile a positions CSV against Massive splits + dividends.",
    )
    ap.add_argument("csv_path", help="Path to positions CSV.")
    ap.add_argument("--spinoffs", default=None,
                    help="Optional path to spinoff overrides JSON.")
    ap.add_argument("--format", choices=["render", "json", "both"], default=None)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    fmt = args.format or os.environ.get("QUANT_GARAGE_OUTPUT_FORMAT", "json")
    if fmt not in ("render", "json", "both"):
        return 2

    try:
        payload = run(args.csv_path, spinoffs_path=args.spinoffs)
    except (ValueError, RuntimeError, FileNotFoundError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    rendered = render(payload)
    if fmt == "render":
        print(rendered)
    elif fmt == "json":
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(rendered); print(); print(json.dumps(payload, indent=2, default=str))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write("# corp-actions-reconciler\n\n## Rendered\n\n```\n")
            f.write(rendered)
            f.write("\n```\n\n## JSON\n\n```json\n")
            f.write(json.dumps(payload, indent=2, default=str))
            f.write("\n```\n")
        print(f"Wrote {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
