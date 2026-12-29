"""Command line entry point for the EMR pipeline slice."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .engine import run


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="emr-pipeline")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="ingest an input directory")
    run_parser.add_argument("--input", required=True, type=Path)
    run_parser.add_argument("--out", required=True, type=Path)
    run_parser.add_argument("--state", required=True, type=Path)
    run_parser.add_argument("--config", type=Path, default=None)
    run_parser.add_argument("--deid", action="store_true")
    run_parser.add_argument(
        "--fail-after",
        type=int,
        default=None,
        metavar="N",
        help="checkpoint after N files and exit 75 (fault-injection test hook)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.fail_after is not None and args.fail_after < 0:
            parser.error("--fail-after must be non-negative")
        try:
            return run(
                input_dir=args.input,
                out_dir=args.out,
                state_dir=args.state,
                config_path=args.config,
                deid=bool(args.deid),
                fail_after=args.fail_after,
            )
        except (OSError, ValueError, KeyError) as exc:
            print(f"emr-pipeline: error: {exc}", file=sys.stderr)
            return 1
    parser.error("unknown command")
    return 2
