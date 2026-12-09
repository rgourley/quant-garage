#!/usr/bin/env python3
"""
CLI wrapper for the pitch-comps skill.

Compute lives in quant_garage/skills/pitch_comps.py.

    from quant_garage.skills.pitch_comps import run, render
    payload = run("CRM")
    payload = run("ALLO", peers=["BEAM","NTLA","CRSP","EDIT"])

CLI usage:
    python3 examples/run-pitch-comps.py CRM
    python3 examples/run-pitch-comps.py ALLO --peers BEAM,NTLA,CRSP,EDIT --format render

Reads MASSIVE_API_KEY from env.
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

from quant_garage.skills.pitch_comps import run, render


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="run-pitch-comps",
        description="Bloomberg RV / CapIQ-style peer-comp table with regression-adjusted multiples.",
    )
    ap.add_argument("ticker", nargs="?", default="CRM",
                    help="Subject ticker (default: CRM)")
    ap.add_argument("--peers", default=None,
                    help="Comma-separated peer override (skips curated map + related-companies fallback).")
    ap.add_argument("--format", choices=["render", "json", "both"], default=None,
                    help="stdout format. Default: json.")
    ap.add_argument("--out", default=None,
                    help="Optional path to write a markdown file with JSON + rendered layers.")
    args = ap.parse_args()

    fmt = args.format or os.environ.get("QUANT_GARAGE_OUTPUT_FORMAT", "json")
    if fmt not in ("render", "json", "both"):
        print(f"ERROR: --format must be render|json|both, got {fmt!r}", file=sys.stderr)
        return 2

    try:
        payload = run(args.ticker, peers=args.peers)
    except (ValueError, RuntimeError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    rendered = render(payload)
    if fmt == "render":
        print(rendered)
    elif fmt == "json":
        print(json.dumps(payload, indent=2, default=str))
    else:
        print(rendered)
        print()
        print(json.dumps(payload, indent=2, default=str))

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(f"# pitch-comps: {payload['subject']['ticker']}\n\n")
            f.write(f"Generated: {payload['run_at']}\n\n")
            f.write("## Rendered\n\n```\n")
            f.write(rendered)
            f.write("\n```\n\n## Canonical JSON\n\n```json\n")
            f.write(json.dumps(payload, indent=2, default=str))
            f.write("\n```\n")
        print(f"Wrote {args.out}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    sys.exit(main())
