#!/usr/bin/env python3
"""Midway Plus (RV32IMAC_Zifencei) reference compiler CLI.

Two-stage pipeline preserving the Normative Lowerability Invariant:
  Stage A: Midway Plus (.mw) -> pure Midway Core (.core.mw) with @line tags
  Stage B: Midway Core (.core.mw) -> @output binary artifact(s)

Usage:
  python mw_plus.py <entry.mw> [-I DIR ...] [--out-dir DIR] [--emit-core]
                    [--emit-expanded] [--opt basic|size] [--depfile FILE]
                    [--depfile-target TARGET]
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

from midway_core import Assembler, MidwayError
from midway_plus import PlusCompiler
from mw_core import _write_depfile


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Midway Plus reference compiler.")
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
        "--emit-core",
        action="store_true",
        help="Print lowered pure Midway Core (.core.mw) source to stdout",
    )
    parser.add_argument(
        "--emit-expanded",
        action="store_true",
        help="Print post-elaboration Core structure to stdout",
    )
    parser.add_argument(
        "--opt",
        choices=("basic", "size"),
        default="size",
        help="Codegen optimization mode (basic=unoptimized oracle, size=compact default)",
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

    entry_path = Path(args.entry)
    entry_dir = entry_path.resolve().parent
    search_dirs = [Path(d) for d in args.include_dirs]
    out_dir = Path(args.out_dir) if args.out_dir else entry_dir

    try:
        compiler = PlusCompiler(search_dirs=search_dirs, opt_mode=args.opt)
        core_src = compiler.compile_to_core(entry_path)

        if args.emit_core:
            sys.stdout.write(core_src)

        with tempfile.TemporaryDirectory(prefix="mw_plus_") as tmp:
            core_path = Path(tmp) / (entry_path.stem + ".core.mw")
            core_path.write_bytes(core_src.encode("cp437"))

            asm = Assembler(
                search_dirs=[entry_dir, *search_dirs],
                out_dir=out_dir,
            )
            outputs, expanded = asm.assemble(
                core_path,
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
        deps = list(compiler.input_files())
        seen = {str(p.resolve()) for p in deps}
        for p in asm.incbin_files:
            rp = str(p.resolve())
            if rp not in seen:
                seen.add(rp)
                deps.append(p)
        _write_depfile(Path(args.depfile), targets, deps)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
