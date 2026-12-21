#!/usr/bin/env python3
"""Midway Core (RV32IMAC_Zifencei) reference assembler CLI.

Usage:
  python mw_core.py <entry.mw> [-I DIR ...] [--out-dir DIR] [--emit-expanded]
                    [--depfile FILE] [--depfile-target TARGET]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from midway_core import Assembler, MidwayError


def _escape_dep_path(p: Path | str) -> str:
    s = str(p).replace("\\", "/")
    s = s.replace("$", "$$").replace(" ", "\\ ").replace("#", "\\#")
    return s


def _write_depfile(
    depfile: Path,
    targets: list[str],
    deps: list[Path],
) -> None:
    depfile.parent.mkdir(parents=True, exist_ok=True)
    lhs = " ".join(_escape_dep_path(t) for t in targets)
    rhs = " ".join(_escape_dep_path(d) for d in deps)
    depfile.write_text(f"{lhs}: {rhs}\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Midway Core reference assembler.")
    parser.add_argument("entry", help="Entry .mw source file")
    parser.add_argument(
        "-I",
        dest="include_dirs",
        action="append",
        default=[],
        help="Add @import/@incbin search directory",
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
    parser.add_argument(
        "--depfile",
        default=None,
        help="Write Ninja/Make dependency file (.d) listing entry, @import, and @incbin inputs",
    )
    parser.add_argument(
        "--depfile-target",
        default=None,
        help="Override target path written on the LHS of --depfile (default: @output paths)",
    )
    args = parser.parse_args(argv)

    try:
        asm = Assembler(
            search_dirs=[Path(d) for d in args.include_dirs],
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
        outputs, expanded = asm.assemble(
            Path(args.entry),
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

    if args.depfile:
        targets = (
            [args.depfile_target]
            if args.depfile_target
            else [str(p) for p in outputs.keys()]
        )
        _write_depfile(Path(args.depfile), targets, asm.input_files())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
