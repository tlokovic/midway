#!/usr/bin/env python3
"""Midway Core (RV32IMAC_Zifencei) reference assembler CLI.

Usage:
  python mw_core.py <entry.mw> [-I DIR ...] [--out-dir DIR] [--emit-expanded]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from midway_core import MidwayError, assemble_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Midway Core reference assembler.")
    parser.add_argument("entry", help="Entry .mw source file")
    parser.add_argument(
        "-I",
        dest="include_dirs",
        action="append",
        default=[],
        help="Add @import search directory",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Override base directory for relative @output paths",
    )
    parser.add_argument(
        "--emit-expanded",
        action="store_true",
        help="Print post-elaboration (@if/@inst-free) structure to stdout",
    )
    args = parser.parse_args(argv)

    try:
        outputs, expanded = assemble_file(
            Path(args.entry),
            search_dirs=[Path(d) for d in args.include_dirs],
            out_dir=Path(args.out_dir) if args.out_dir else None,
            emit_expanded=args.emit_expanded,
        )
    except MidwayError as exc:
        sys.stderr.write(exc.format() + "\n")
        return 1

    if expanded is not None:
        sys.stdout.write(expanded)

    for out_path, data in outputs.items():
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
