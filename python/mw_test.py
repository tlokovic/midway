#!/usr/bin/env python3
"""Data-driven black-box conformance test runner for Midway (.mwtest).

Reads CP437-encoded `.mwtest` files (default: `../tests/*.mwtest` relative to
this script) and runs each @TEST in an isolated temporary directory via
subprocess, asserting exact output bytes (@EXPECT_HEX with `//` comments and
rich offset + word/XOR diff reporting) or normative diagnostics
(@EXPECT_ERR <E###> <line> [<file>]).

Usage:
  python mw_test.py [--cmd "python mw_core.py"] [--level core|plus|all]
                    [--filter SUBSTR] [--parse-only] [--self-test] [-v]
                    [test_file_or_glob ...]

The assembler command can also be set via the MIDWAY_CMD environment variable.
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from rv32_sim import SimTrap, run_rv32

_HERE = Path(__file__).resolve().parent
_DEFAULT_CORE = [sys.executable, str(_HERE / "mw_core.py")]
_DEFAULT_PLUS = [sys.executable, str(_HERE / "mw_plus.py")]
_DEFAULT_TESTS = _HERE.parent / "tests" / "*.mwtest"

_ERR_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):\s*error\s*\[(?P<code>E\d{3})\]"
)
_CODE_RE = re.compile(r"^E[1-8]\d\d$")
_FORBIDDEN_EXPANDED_RE = re.compile(r"(?<![A-Za-z0-9_])@(?:if|elif|else|tmpl|inst)\b")
_STR_OR_COMMENT_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*')

_HARNESS_DIRECTIVES = (
    b"@TEST",
    b"@LEVEL",
    b"@FILE_HEX",
    b"@FILE",
    b"@EXPECT_HEX",
    b"@EXPECT_ERR",
    b"@EXPECT_RET",
    b"@EXPECT_OUT",
    b"@RUN",
    b"@END",
)


@dataclass
class HexSpan:
    start: int
    end: int
    line_no: int
    text: str


@dataclass
class ExpectedHex:
    outfile: str
    data: bytes
    spans: list[HexSpan] = field(default_factory=list)


@dataclass
class ExpectedErr:
    code: str
    line: int
    file: str | None = None


@dataclass
class RunSpec:
    outfile: str
    load_addr: int
    entry_addr: int | None = None


@dataclass
class TestCase:
    source_path: Path
    line_no: int
    name: str
    level: str
    entry: str
    files: dict[str, bytes]
    expect_hex: list[ExpectedHex] = field(default_factory=list)
    expect_err: ExpectedErr | None = None
    run_spec: RunSpec | None = None
    expect_ret: int | None = None
    expect_out: bytes | None = None


def _strip_eol(line: bytes) -> bytes:
    if line.endswith(b"\r\n"):
        return line[:-2]
    if line.endswith(b"\n"):
        return line[:-1]
    return line


def _norm_lf(line: bytes) -> bytes:
    if line.endswith(b"\r\n"):
        return line[:-2] + b"\n"
    return line


def _match_directive(stripped: bytes) -> tuple[bytes, bytes] | None:
    """Match one of the exact .mwtest harness directives (not Midway @ directives)."""
    for kw in _HARNESS_DIRECTIVES:
        if stripped == kw:
            return kw, b""
        if stripped.startswith(kw + b" ") or stripped.startswith(kw + b"\t"):
            return kw, stripped[len(kw) :].strip()
    return None


def _validate_rel_path(rel: str, path: Path, line_no: int) -> str:
    norm = rel.replace("\\", "/")
    p = Path(norm)
    if p.is_absolute() or ".." in p.parts or not norm:
        raise ValueError(f"{path}:{line_no}: invalid relative path {rel!r}")
    return norm


def _parse_int_arg(raw: str, path: Path, line_no: int, label: str) -> int:
    try:
        return int(raw, 0)
    except ValueError as exc:
        raise ValueError(f"{path}:{line_no}: invalid {label} {raw!r}") from exc


def _s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v >= 0x80000000 else v


def parse_test_file(path: Path) -> list[TestCase]:
    raw_lines = path.read_bytes().splitlines(keepends=True)
    tests: list[TestCase] = []
    i = 0
    n = len(raw_lines)

    while i < n:
        stripped = _strip_eol(raw_lines[i])
        if not stripped or stripped.startswith(b"#"):
            i += 1
            continue

        dm = _match_directive(stripped)
        if not dm or dm[0] != b"@TEST":
            raise ValueError(
                f"{path}:{i + 1}: expected '@TEST <name>', got {stripped!r}"
            )

        start_line = i + 1
        name = dm[1].decode("cp437")
        if not name:
            raise ValueError(f"{path}:{start_line}: @TEST missing test name")
        i += 1

        level: str | None = None
        entry: str | None = None
        files: dict[str, bytearray] = {}
        expect_hex: list[ExpectedHex] = []
        expect_err: ExpectedErr | None = None
        run_spec: RunSpec | None = None
        expect_ret: int | None = None
        expect_out: bytearray | None = None

        mode: str | None = None  # "file" | "file_hex" | "hex" | "out" | None
        cur_file: str | None = None
        cur_hex_out: str | None = None
        cur_hex_buf = bytearray()
        cur_hex_spans: list[HexSpan] = []
        ended = False

        def flush_hex() -> None:
            nonlocal cur_hex_out, cur_hex_buf, cur_hex_spans
            if cur_hex_out is not None:
                expect_hex.append(
                    ExpectedHex(
                        outfile=cur_hex_out,
                        data=bytes(cur_hex_buf),
                        spans=list(cur_hex_spans),
                    )
                )
                cur_hex_out = None
                cur_hex_buf = bytearray()
                cur_hex_spans = []

        while i < n:
            line = raw_lines[i]
            s = _strip_eol(line)
            dm = _match_directive(s)

            if dm is not None:
                kw, arg_b = dm
                arg = arg_b.decode("cp437")

                if kw == b"@END":
                    flush_hex()
                    ended = True
                    i += 1
                    break

                if kw == b"@TEST":
                    raise ValueError(
                        f"{path}:{i + 1}: unexpected @TEST before @END "
                        f"(test {name!r} started at line {start_line})"
                    )

                if kw == b"@LEVEL":
                    if mode is not None:
                        raise ValueError(
                            f"{path}:{i + 1}: @LEVEL must appear before @FILE/@EXPECT"
                        )
                    if arg not in ("core", "plus"):
                        raise ValueError(
                            f"{path}:{i + 1}: invalid @LEVEL {arg!r} (expected core or plus)"
                        )
                    level = arg
                    i += 1
                    continue

                if kw == b"@FILE":
                    flush_hex()
                    rel = _validate_rel_path(arg, path, i + 1)
                    if rel in files:
                        raise ValueError(
                            f"{path}:{i + 1}: duplicate @FILE {rel!r} in test {name!r}"
                        )
                    if entry is None:
                        entry = rel
                    cur_file = rel
                    files[rel] = bytearray()
                    mode = "file"
                    i += 1
                    continue

                if kw == b"@FILE_HEX":
                    flush_hex()
                    rel = _validate_rel_path(arg, path, i + 1)
                    if rel in files:
                        raise ValueError(
                            f"{path}:{i + 1}: duplicate @FILE_HEX {rel!r} in test {name!r}"
                        )
                    cur_file = rel
                    files[rel] = bytearray()
                    mode = "file_hex"
                    i += 1
                    continue

                if kw == b"@EXPECT_HEX":
                    flush_hex()
                    rel = _validate_rel_path(arg, path, i + 1)
                    cur_hex_out = rel
                    cur_hex_buf = bytearray()
                    cur_hex_spans = []
                    mode = "hex"
                    i += 1
                    continue

                if kw == b"@EXPECT_ERR":
                    flush_hex()
                    parts = arg.split()
                    if len(parts) not in (2, 3):
                        raise ValueError(
                            f"{path}:{i + 1}: @EXPECT_ERR expects '<E###> <line> [<file>]'"
                        )
                    code = parts[0]
                    if not _CODE_RE.match(code):
                        raise ValueError(
                            f"{path}:{i + 1}: invalid error code {code!r}"
                        )
                    try:
                        err_line = int(parts[1])
                    except ValueError as exc:
                        raise ValueError(
                            f"{path}:{i + 1}: invalid line number {parts[1]!r}"
                        ) from exc
                    if err_line <= 0:
                        raise ValueError(
                            f"{path}:{i + 1}: error line must be > 0, got {err_line}"
                        )
                    err_file = (
                        _validate_rel_path(parts[2], path, i + 1)
                        if len(parts) == 3
                        else None
                    )
                    if expect_err is not None:
                        raise ValueError(
                            f"{path}:{i + 1}: multiple @EXPECT_ERR in test {name!r}"
                        )
                    expect_err = ExpectedErr(code=code, line=err_line, file=err_file)
                    mode = None
                    i += 1
                    continue

                if kw == b"@RUN":
                    flush_hex()
                    if run_spec is not None:
                        raise ValueError(
                            f"{path}:{i + 1}: multiple @RUN in test {name!r}"
                        )
                    parts = arg.split()
                    if len(parts) not in (2, 3):
                        raise ValueError(
                            f"{path}:{i + 1}: @RUN expects '<outfile> <load_addr> [<entry_addr>]'"
                        )
                    rel = _validate_rel_path(parts[0], path, i + 1)
                    load_addr = _parse_int_arg(parts[1], path, i + 1, "load_addr")
                    if load_addr < 0 or load_addr > 0xFFFFFFFF:
                        raise ValueError(
                            f"{path}:{i + 1}: @RUN load_addr out of 32-bit range: {parts[1]!r}"
                        )
                    entry_addr: int | None = None
                    if len(parts) == 3:
                        entry_addr = _parse_int_arg(parts[2], path, i + 1, "entry_addr")
                        if entry_addr < 0 or entry_addr > 0xFFFFFFFF:
                            raise ValueError(
                                f"{path}:{i + 1}: @RUN entry_addr out of 32-bit range: {parts[2]!r}"
                            )
                    run_spec = RunSpec(outfile=rel, load_addr=load_addr, entry_addr=entry_addr)
                    mode = None
                    i += 1
                    continue

                if kw == b"@EXPECT_RET":
                    flush_hex()
                    if expect_ret is not None:
                        raise ValueError(
                            f"{path}:{i + 1}: multiple @EXPECT_RET in test {name!r}"
                        )
                    if not arg:
                        raise ValueError(f"{path}:{i + 1}: @EXPECT_RET expects an integer")
                    rval = _parse_int_arg(arg, path, i + 1, "@EXPECT_RET value")
                    if rval < -0x80000000 or rval > 0xFFFFFFFF:
                        raise ValueError(
                            f"{path}:{i + 1}: @EXPECT_RET value out of 32-bit range: {arg!r}"
                        )
                    expect_ret = rval & 0xFFFFFFFF
                    mode = None
                    i += 1
                    continue

                if kw == b"@EXPECT_OUT":
                    flush_hex()
                    if expect_out is not None:
                        raise ValueError(
                            f"{path}:{i + 1}: multiple @EXPECT_OUT in test {name!r}"
                        )
                    if arg:
                        raise ValueError(
                            f"{path}:{i + 1}: @EXPECT_OUT takes no arguments on its header line"
                        )
                    expect_out = bytearray()
                    mode = "out"
                    i += 1
                    continue

            # Body lines
            if mode == "file":
                assert cur_file is not None
                files[cur_file].extend(_norm_lf(line))
            elif mode == "file_hex":
                assert cur_file is not None
                text = s.decode("cp437")
                code_part = text.split("//", 1)[0].strip()
                if code_part:
                    for tok in code_part.split():
                        if len(tok) != 2:
                            raise ValueError(
                                f"{path}:{i + 1}: invalid hex byte {tok!r}"
                            )
                        try:
                            files[cur_file].append(int(tok, 16))
                        except ValueError as exc:
                            raise ValueError(
                                f"{path}:{i + 1}: invalid hex byte {tok!r}"
                            ) from exc
            elif mode == "hex":
                text = s.decode("cp437")
                code_part = text.split("//", 1)[0].strip()
                if code_part:
                    start_off = len(cur_hex_buf)
                    for tok in code_part.split():
                        if len(tok) != 2:
                            raise ValueError(
                                f"{path}:{i + 1}: invalid hex byte {tok!r}"
                            )
                        try:
                            cur_hex_buf.append(int(tok, 16))
                        except ValueError as exc:
                            raise ValueError(
                                f"{path}:{i + 1}: invalid hex byte {tok!r}"
                            ) from exc
                    cur_hex_spans.append(
                        HexSpan(
                            start=start_off,
                            end=len(cur_hex_buf),
                            line_no=i + 1,
                            text=text.strip(),
                        )
                    )
            elif mode == "out":
                assert expect_out is not None
                expect_out.extend(_norm_lf(line))
            else:
                if s and not s.startswith(b"#"):
                    raise ValueError(
                        f"{path}:{i + 1}: unexpected line outside @FILE/@EXPECT_HEX: {s!r}"
                    )
            i += 1

        if not ended:
            raise ValueError(
                f"{path}:{start_line}: unterminated @TEST {name!r} (missing @END)"
            )
        if level is None:
            raise ValueError(
                f"{path}:{start_line}: @TEST {name!r} missing @LEVEL"
            )
        if entry is None:
            raise ValueError(
                f"{path}:{start_line}: @TEST {name!r} missing @FILE"
            )
        has_run_expect = expect_ret is not None or expect_out is not None
        if has_run_expect and run_spec is None:
            raise ValueError(
                f"{path}:{start_line}: @TEST {name!r} has @EXPECT_RET/@EXPECT_OUT without @RUN"
            )
        if run_spec is not None and not has_run_expect:
            raise ValueError(
                f"{path}:{start_line}: @TEST {name!r} has @RUN without @EXPECT_RET or @EXPECT_OUT"
            )
        if expect_err is not None and (expect_hex or run_spec is not None):
            raise ValueError(
                f"{path}:{start_line}: @TEST {name!r} cannot combine @EXPECT_ERR with @EXPECT_HEX or @RUN"
            )
        if not expect_hex and expect_err is None and run_spec is None:
            raise ValueError(
                f"{path}:{start_line}: @TEST {name!r} must have @EXPECT_HEX, @RUN, or @EXPECT_ERR"
            )

        tests.append(
            TestCase(
                source_path=path,
                line_no=start_line,
                name=name,
                level=level,
                entry=entry,
                files={k: bytes(v) for k, v in files.items()},
                expect_hex=expect_hex,
                expect_err=expect_err,
                run_spec=run_spec,
                expect_ret=expect_ret,
                expect_out=bytes(expect_out) if expect_out is not None else None,
            )
        )

    return tests


def format_hex_mismatch(exp: ExpectedHex, actual: bytes) -> str:
    """Format a rich diff with offset, little-endian word/XOR diff, and // comment."""
    expected = exp.data
    min_len = min(len(expected), len(actual))
    diff_off = None
    for idx in range(min_len):
        if expected[idx] != actual[idx]:
            diff_off = idx
            break

    lines = [
        f"  output {exp.outfile!r}: expected {len(expected)} bytes, got {len(actual)} bytes"
    ]

    if diff_off is None:
        diff_off = min_len
        lines.append(
            f"  first length divergence at offset 0x{diff_off:04X} ({diff_off})"
        )
    else:
        lines.append(
            f"  first mismatch at offset 0x{diff_off:04X} ({diff_off}): "
            f"expected 0x{expected[diff_off]:02X}, got 0x{actual[diff_off]:02X}"
        )
        # Show 32-bit word (or 16-bit halfword) LE comparison + XOR diff
        w_off = diff_off & ~3
        if w_off + 4 <= len(expected) and w_off + 4 <= len(actual):
            ew = int.from_bytes(expected[w_off : w_off + 4], "little")
            aw = int.from_bytes(actual[w_off : w_off + 4], "little")
            lines.append(
                f"  word @ 0x{w_off:04X}: expected 0x{ew:08X}, "
                f"actual 0x{aw:08X}, xor 0x{ew ^ aw:08X}"
            )
        else:
            h_off = diff_off & ~1
            if h_off + 2 <= len(expected) and h_off + 2 <= len(actual):
                eh = int.from_bytes(expected[h_off : h_off + 2], "little")
                ah = int.from_bytes(actual[h_off : h_off + 2], "little")
                lines.append(
                    f"  half @ 0x{h_off:04X}: expected 0x{eh:04X}, "
                    f"actual 0x{ah:04X}, xor 0x{eh ^ ah:04X}"
                )

    for sp in exp.spans:
        if sp.start <= diff_off < sp.end:
            lines.append(
                f"  expect line {sp.line_no} [0x{sp.start:04X}..0x{sp.end:04X}): {sp.text}"
            )
            break

    # Compact hex snippet around diff_off
    lo = max(0, (diff_off & ~7) - 8)
    hi_e = min(len(expected), lo + 24)
    hi_a = min(len(actual), lo + 24)
    lines.append(
        f"  exp[0x{lo:04X}..]: {' '.join(f'{b:02X}' for b in expected[lo:hi_e])}"
    )
    lines.append(
        f"  act[0x{lo:04X}..]: {' '.join(f'{b:02X}' for b in actual[lo:hi_a])}"
    )
    return "\n".join(lines)


def _match_err_file(actual_file: str, expected_file: str) -> bool:
    norm_act = actual_file.replace("\\", "/")
    norm_exp = expected_file.replace("\\", "/")
    return norm_act == norm_exp or norm_act.endswith("/" + norm_exp)


def _strip_strings_and_comments(text: str) -> str:
    return _STR_OR_COMMENT_RE.sub("", text)


def run_test(
    tc: TestCase,
    cmd_override: list[str] | None,
    check_expanded: bool = True,
) -> tuple[bool, str]:
    cmd = (
        list(cmd_override)
        if cmd_override is not None
        else (list(_DEFAULT_CORE) if tc.level == "core" else list(_DEFAULT_PLUS))
    )

    with tempfile.TemporaryDirectory(prefix="mwtest_") as tmp:
        tmp_path = Path(tmp)
        for rel, content in tc.files.items():
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        proc = subprocess.run(
            [*cmd, tc.entry],
            cwd=tmp_path,
            capture_output=True,
        )
        stderr_txt = proc.stderr.decode("cp437", errors="replace")
        stdout_txt = proc.stdout.decode("cp437", errors="replace")
        combined = stderr_txt + ("\n" if stderr_txt and stdout_txt else "") + stdout_txt

        if tc.expect_err is not None:
            exp_e = tc.expect_err
            if proc.returncode == 0:
                return (
                    False,
                    f"  expected error {exp_e.code} at line {exp_e.line}, "
                    f"but assembler exited with 0",
                )
            parsed: list[tuple[str, int, str, str]] = []
            for ln in combined.splitlines():
                m = _ERR_RE.match(ln.strip())
                if m:
                    parsed.append(
                        (m.group("file"), int(m.group("line")), m.group("code"), ln.strip())
                    )
            for a_file, a_line, a_code, _ in parsed:
                if a_code == exp_e.code and a_line == exp_e.line:
                    if exp_e.file is None or _match_err_file(a_file, exp_e.file):
                        return True, ""
            want_file = f" in {exp_e.file}" if exp_e.file else ""
            got = (
                "\n    ".join(p[3] for p in parsed)
                if parsed
                else (combined.strip() or "<no diagnostic output>")
            )
            return (
                False,
                f"  expected {exp_e.code} at line {exp_e.line}{want_file}\n"
                f"  got (rc={proc.returncode}):\n    {got}",
            )

        # Positive test
        if proc.returncode != 0:
            msg = combined.strip() or "<no output>"
            return (
                False,
                f"  expected exit 0, got rc={proc.returncode}:\n    {msg}",
            )

        for exp in tc.expect_hex:
            out_path = tmp_path / exp.outfile
            if not out_path.is_file():
                return False, f"  expected output file {exp.outfile!r} was not created"
            actual = out_path.read_bytes()
            if actual != exp.data:
                return False, format_hex_mismatch(exp, actual)

        if tc.run_spec is not None:
            rs = tc.run_spec
            run_path = tmp_path / rs.outfile
            if not run_path.is_file():
                return False, f"  @RUN output file {rs.outfile!r} was not created"
            try:
                sim_res = run_rv32(run_path.read_bytes(), rs.load_addr, rs.entry_addr)
            except SimTrap as exc:
                return False, f"  runtime trap in {rs.outfile!r}: {exc}"
            if tc.expect_ret is not None and sim_res.ret_u32 != tc.expect_ret:
                return (
                    False,
                    f"  return value mismatch: expected 0x{tc.expect_ret:08X} ({_s32(tc.expect_ret)}), "
                    f"got 0x{sim_res.ret_u32:08X} ({sim_res.ret_i32})",
                )
            if tc.expect_out is not None and sim_res.stdout != tc.expect_out:
                return (
                    False,
                    f"  stdout mismatch:\n"
                    f"    expected: {tc.expect_out!r}\n"
                    f"    actual:   {sim_res.stdout!r}",
                )

        # Invariant check: single-file positive Core tests must round-trip via --emit-expanded
        if check_expanded and tc.level == "core" and len(tc.files) == 1:
            exp_proc = subprocess.run(
                [*cmd, "--emit-expanded", tc.entry],
                cwd=tmp_path,
                capture_output=True,
            )
            if exp_proc.returncode != 0:
                emsg = exp_proc.stderr.decode("cp437", errors="replace").strip()
                return False, f"  --emit-expanded failed (rc={exp_proc.returncode}):\n    {emsg}"
            exp_src = exp_proc.stdout.decode("cp437", errors="replace")
            m_bad = _FORBIDDEN_EXPANDED_RE.search(_strip_strings_and_comments(exp_src))
            if m_bad:
                return (
                    False,
                    f"  --emit-expanded output still contains {m_bad.group(0)!r}",
                )
            rt_dir = tmp_path / "__expanded_rt"
            rt_entry = rt_dir / tc.entry
            rt_entry.parent.mkdir(parents=True, exist_ok=True)
            rt_entry.write_bytes(exp_proc.stdout)
            rt_proc = subprocess.run(
                [*cmd, tc.entry],
                cwd=rt_dir,
                capture_output=True,
            )
            if rt_proc.returncode != 0:
                rmsg = rt_proc.stderr.decode("cp437", errors="replace").strip()
                return (
                    False,
                    f"  --emit-expanded re-assembly failed (rc={rt_proc.returncode}):\n    {rmsg}",
                )
            for exp in tc.expect_hex:
                rt_out = rt_dir / exp.outfile
                if not rt_out.is_file():
                    return (
                        False,
                        f"  --emit-expanded re-assembly did not create {exp.outfile!r}",
                    )
                rt_actual = rt_out.read_bytes()
                if rt_actual != exp.data:
                    return (
                        False,
                        "  --emit-expanded round-trip byte mismatch:\n"
                        + format_hex_mismatch(exp, rt_actual),
                    )

        return True, ""


def run_self_test() -> int:
    """Verify mw_test.py parsing, multi-file staging, hex diff/XOR, and error matching."""
    mock_script = r"""
import sys
from pathlib import Path
src = Path(sys.argv[1]).read_text(encoding="cp437")
if "FAIL_ERR" in src:
    sys.stderr.write("sub/mod.mw:7: error [E301]: Undefined symbol\n")
    sys.exit(1)
if "BAD_HEX" in src:
    Path("out.bin").write_bytes(bytes([0x4F, 0x41, 0x45, 0x58, 0x02, 0x00, 0x00, 0x00]))
    sys.exit(0)
if "GOOD_HEX" in src:
    assert (Path("sub/inc.mw")).is_file()
    Path("out.bin").write_bytes(bytes([0x4F, 0x41, 0x45, 0x58, 0x01, 0x00, 0x00, 0x00]))
    sys.exit(0)
sys.exit(2)
"""
    sample_mwtest = """\
# Comment line
@TEST pass_multi_file_hex
@LEVEL core
@FILE main.mw
// GOOD_HEX
@const X = 1
@output "out.bin" app
@FILE sub/inc.mw
@const Y = 2
@EXPECT_HEX out.bin
4F 41 45 58  // "OAEX" magic
01 00 00 00  // version = 1
@END

@TEST fail_hex_xor_report
@LEVEL core
@FILE main.mw
// BAD_HEX
@EXPECT_HEX out.bin
4F 41 45 58  // "OAEX" magic
01 00 00 00  // version = 1
@END

@TEST pass_expected_err
@LEVEL core
@FILE main.mw
// FAIL_ERR
@EXPECT_ERR E301 7 sub/mod.mw
@END

@TEST fail_wrong_err_line
@LEVEL core
@FILE main.mw
// FAIL_ERR
@EXPECT_ERR E301 99 sub/mod.mw
@END
"""
    with tempfile.TemporaryDirectory(prefix="mwtest_self_") as tmp:
        tmp_p = Path(tmp)
        mock_p = tmp_p / "mock.py"
        mock_p.write_text(mock_script, encoding="utf-8")
        test_p = tmp_p / "self.mwtest"
        test_p.write_text(sample_mwtest, encoding="cp437")

        cases = parse_test_file(test_p)
        assert len(cases) == 4, f"expected 4 cases, got {len(cases)}"
        cmd = [sys.executable, str(mock_p)]

        ok0, detail0 = run_test(cases[0], cmd, check_expanded=False)
        assert ok0, f"pass_multi_file_hex failed: {detail0}"

        ok1, detail1 = run_test(cases[1], cmd, check_expanded=False)
        assert not ok1, "fail_hex_xor_report unexpectedly passed"
        assert "offset 0x0004" in detail1, detail1
        assert "xor 0x00000003" in detail1, detail1
        assert "version = 1" in detail1, detail1

        ok2, detail2 = run_test(cases[2], cmd, check_expanded=False)
        assert ok2, f"pass_expected_err failed: {detail2}"

        ok3, detail3 = run_test(cases[3], cmd, check_expanded=False)
        assert not ok3, "fail_wrong_err_line unexpectedly passed"
        assert "expected E301 at line 99" in detail3, detail3

        # Verify mw_core.py --depfile tracks transitive @import and @incbin
        dep_dir = tmp_p / "dep test"
        (dep_dir / "sub").mkdir(parents=True)
        (dep_dir / "sub" / "asset.bin").write_bytes(b"\xAA\xBB")
        (dep_dir / "sub" / "mod.mw").write_text(
            'blob @at ? {\n    @incbin "asset.bin"\n}\n',
            encoding="cp437",
        )
        (dep_dir / "entry.mw").write_text(
            'm @import "sub/mod.mw"\nimg @at 0 {\n    @place m::blob\n}\n@output "out.bin" img\n',
            encoding="cp437",
        )
        dep_file = dep_dir / "out.bin.d"
        out_bin = dep_dir / "out.bin"
        proc = subprocess.run(
            [
                *_DEFAULT_CORE,
                "--out-dir",
                str(dep_dir),
                "--depfile",
                str(dep_file),
                "--depfile-target",
                str(out_bin),
                str(dep_dir / "entry.mw"),
            ],
            capture_output=True,
        )
        assert proc.returncode == 0, proc.stderr.decode("cp437", errors="replace")
        assert out_bin.read_bytes() == b"\xAA\xBB"
        dep_txt = dep_file.read_text(encoding="utf-8")
        assert "dep\\ test/out.bin:" in dep_txt, dep_txt
        assert "entry.mw" in dep_txt and "sub/mod.mw" in dep_txt and "sub/asset.bin" in dep_txt, dep_txt

        # Verify headless RV32IMC simulator & @RUN / @EXPECT_RET / @EXPECT_OUT
        sim_mwtest = """\
@TEST sim_rv32im_and_outbuf
@LEVEL core
@FILE main.mw
app @at 0x2006_0000 {
    entry:
        addi sp, sp, -16
        sw ra, 12(sp)
        sw s0, 8(sp)

        // Store/load byte, halfword, word in virtual BSS above app
        la t0, bss::buf
        li t1, 0xFF
        sb t1, 0(t0)
        lb t2, 0(t0)            // -1
        lbu t3, 0(t0)           // 255
        add s0, t2, t3          // 254

        li t1, 0x8001
        sh t1, 2(t0)
        lh t2, 2(t0)            // -32767
        lhu t3, 2(t0)           // 32769
        add t2, t2, t3          // 2
        add s0, s0, t2          // 256

        // RV32M: mul, mulh, mulhsu, mulhu, div/rem edge cases
        li t1, -7
        li t2, 3
        mul t3, t1, t2          // -21
        add s0, s0, t3          // 235
        div t3, t1, t2          // -2 (trunc toward zero)
        rem t4, t1, t2          // -1
        add s0, s0, t3          // 233
        add s0, s0, t4          // 232

        // div/rem by zero (RISC-V spec: div->-1, divu->-1, rem->a, remu->a)
        li t1, 7
        div t2, t1, zero        // -1
        divu t3, t1, zero       // -1
        rem t4, t1, zero        // 7
        remu t5, t1, zero       // 7
        add s0, s0, t2          // 231
        add s0, s0, t3          // 230
        add s0, s0, t4          // 237
        add s0, s0, t5          // 244

        // INT32_MIN / -1 -> INT32_MIN, rem -> 0
        lui t1, 0x80000         // -2^31
        li t2, -1
        div t3, t1, t2
        bne t3, t1, fail
        rem t4, t1, t2
        bnez t4, fail

        // mulh / mulhu / mulhsu
        li t1, -1
        li t2, 2
        mulhu t3, t1, t2        // 1
        mulhsu t4, t1, t2       // -1
        add s0, s0, t3          // 245
        add s0, s0, t4          // 244

        // fence / fence.i no-ops
        fence
        fence.i

        // Write "hello!\\n" to output capture buffer at 0x2006_F000
        la t0, msg
        li t1, 0x2006_F000
        lw t2, 0(t1)
    copy_loop:
        lbu t3, 0(t0)
        beqz t3, copy_done
        add t4, t1, t2
        sb t3, 4(t4)
        addi t2, t2, 1
        addi t0, t0, 1
        j copy_loop
    copy_done:
        sw t2, 0(t1)

        mv a0, s0               // 244
        lw s0, 8(sp)
        lw ra, 12(sp)
        addi sp, sp, 16
        ret
    fail:
        li a0, -999
        lw s0, 8(sp)
        lw ra, 12(sp)
        addi sp, sp, 16
        ret
    msg:
        @text "hello!\\n\\0"
}
bss @at app::end {
    @align 4
    buf: @fill 16, 0
}
@output "out.bin" app
@RUN out.bin 0x2006_0000
@EXPECT_RET 244
@EXPECT_OUT
hello!
@END

@TEST sim_rv32c_compressed
@LEVEL core
@FILE main.mw
app @at 0x2006_0000 {
    entry:
        c.addi16sp sp, -16
        c.swsp ra, 12(sp)
        c.swsp s0, 8(sp)
        c.li a0, 10
        c.addi a0, 5            // 15
        c.mv s0, a0             // s0 = 15
        c.slli s0, 1            // 30
        c.srli s0, 1            // 15
        c.addi4spn a1, sp, 4    // a1 = sp + 4
        c.sw s0, 0(a1)
        c.lw a2, 0(a1)          // 15
        c.li a3, 3
        c.sub a2, a3            // 12
        c.xor a2, a3            // 15
        c.andi a2, 7            // 7
        c.or a2, a3             // 7
        c.and a2, a3            // 3
        c.add a0, a2            // 18
        // 32-bit instruction at 2-byte aligned PC + c.jal / c.bnez / c.beqz / c.j
        c.jal add_ten           // 28
        c.beqz a0, bad
        c.bnez a0, ok
    bad:
        c.li a0, 0
        c.j done
    ok:
        c.lui a1, 1             // 0x1000
        c.srli a1, 8            // 16
        c.add a0, a1            // 44
    done:
        c.lwsp s0, 8(sp)
        c.lwsp ra, 12(sp)
        c.addi16sp sp, 16
        c.jr ra
    add_ten:
        c.addi a0, 10
        c.jr ra
}
@output "out.bin" app
@RUN out.bin 0x2006_0000
@EXPECT_RET 44
@END
"""
        sim_p = tmp_p / "sim_self.mwtest"
        sim_p.write_text(sim_mwtest, encoding="cp437")
        sim_cases = parse_test_file(sim_p)
        assert len(sim_cases) == 2
        for sc in sim_cases:
            ok_s, det_s = run_test(sc, _DEFAULT_CORE, check_expanded=False)
            assert ok_s, f"{sc.name} failed: {det_s}"

        # Verify ABI & memory traps directly
        trap_progs = [
            ("unaligned_sp_call", "addi sp, sp, -8\ncall f\naddi sp, sp, 8\nret\nf:\nret\n", "not 16-byte aligned"),
            ("sp_leak_ret", "addi sp, sp, -16\nret\n", "sp mismatch on return"),
            ("clobber_s0", "li s0, 1\nret\n", "callee-saved register s0"),
            ("clobber_gp", "li gp, 1\nret\n", "callee-saved register gp"),
            ("clobber_tp", "li tp, 1\nret\n", "callee-saved register tp"),
            ("unaligned_lw", "li t0, 0x20060002\nlw a0, 0(t0)\nret\n", "unaligned word read"),
            ("unaligned_sh", "li t0, 0x20060001\nsh zero, 0(t0)\nret\n", "unaligned halfword write"),
            ("oob_read", "li t0, 0x10000000\nlw a0, 0(t0)\nret\n", "OOB word read"),
            ("step_limit", "loop:\nj loop\n", "step limit"),
            ("bad_ecall", "li a7, 0x9999\necall\nret\n", "unsupported ecall"),
        ]
        for tname, body, expect_substr in trap_progs:
            src_f = tmp_p / f"trap_{tname}.mw"
            bin_f = tmp_p / f"trap_{tname}.bin"
            src_f.write_text(
                f'app @at 0x2006_0000 {{\n{body}}}\n@output "{bin_f.name}" app\n',
                encoding="cp437",
            )
            p = subprocess.run(
                [*_DEFAULT_CORE, "--out-dir", str(tmp_p), str(src_f)],
                capture_output=True,
            )
            assert p.returncode == 0, f"{tname} assemble failed: {p.stderr.decode('cp437', 'replace')}"
            trapped = False
            try:
                run_rv32(bin_f.read_bytes(), 0x2006_0000, max_steps=1000)
            except SimTrap as exc:
                assert expect_substr in str(exc), f"{tname}: expected {expect_substr!r} in {str(exc)!r}"
                trapped = True
            assert trapped, f"{tname}: expected SimTrap({expect_substr!r}) but exited cleanly"

    print("mw_test.py self-test: PASS (17/17 assertions)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run Midway .mwtest conformance suites."
    )
    parser.add_argument(
        "--cmd",
        default=os.environ.get("MIDWAY_CMD"),
        help="Override assembler command (e.g. 'python mw_core.py')",
    )
    parser.add_argument(
        "--level",
        choices=("core", "plus", "all"),
        default="all",
        help="Filter tests by @LEVEL (default: all)",
    )
    parser.add_argument(
        "--filter",
        default=None,
        help="Only run tests whose name contains this substring",
    )
    parser.add_argument(
        "--parse-only",
        action="store_true",
        help="Parse and validate .mwtest files without running an assembler",
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="Run built-in unit self-tests for mw_test.py",
    )
    parser.add_argument(
        "--no-check-expanded",
        action="store_true",
        help="Skip --emit-expanded round-trip verification on single-file positive tests",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("files", nargs="*", help=".mwtest files or globs")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    paths: list[Path] = []
    if args.files:
        for pat in args.files:
            matches = sorted(glob.glob(pat))
            if matches:
                paths.extend(Path(m) for m in matches)
            elif mode == "out":
                assert expect_out is not None
                expect_out.extend(_norm_lf(line))
            else:
                paths.append(Path(pat))
    else:
        paths = [Path(m) for m in sorted(glob.glob(str(_DEFAULT_TESTS)))]

    if not paths:
        print("No .mwtest files found.", file=sys.stderr)
        return 1

    cmd_override = shlex.split(args.cmd) if args.cmd else None

    total = 0
    passed = 0
    failed = 0

    for path in paths:
        try:
            cases = parse_test_file(path)
        except Exception as exc:
            print(f"PARSE ERROR: {exc}", file=sys.stderr)
            return 2

        for tc in cases:
            if args.level != "all" and tc.level != args.level:
                continue
            if args.filter and args.filter not in tc.name:
                continue
            total += 1
            if args.parse_only:
                passed += 1
                if args.verbose:
                    print(f"PARSED {path.name}::{tc.name} ({tc.level})")
                continue

            ok, detail = run_test(
                tc, cmd_override, check_expanded=not args.no_check_expanded
            )
            # Permanent --opt basic differential oracle: run positive @LEVEL plus tests under both basic and size
            if ok and cmd_override is None and tc.level == "plus" and tc.expect_err is None:
                ok0, detail0 = run_test(
                    tc, [*_DEFAULT_PLUS, "--opt", "basic"], check_expanded=False
                )
                if not ok0:
                    ok = False
                    detail = f"  [--opt basic oracle failed]\n{detail0}"
            if ok:
                passed += 1
                if args.verbose:
                    print(f"PASS {path.name}::{tc.name}")
            else:
                failed += 1
                print(f"FAIL {path.name}::{tc.name} ({path}:{tc.line_no})")
                print(detail)

    if args.parse_only:
        print(f"Parsed {passed} tests across {len(paths)} file(s): OK")
        return 0

    print(f"\nSummary: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
