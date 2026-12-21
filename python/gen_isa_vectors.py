#!/usr/bin/env python3
"""Host-only RV32IMAC_Zifencei ISA oracle generator using GNU gas/ld/objcopy.

Assembles canonical RV32I, M, A, C, Zifencei, Zicsr, Hazard3 Xh3irq CSR, and
pseudoinstruction test cases with GNU `as` + `ld` + `objcopy` and bakes the
portable, tool-free `../tests/isa.mwtest` conformance file.

Usage:
  python gen_isa_vectors.py [--as PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_DEFAULT_OUT = _HERE.parent / "tests" / "isa.mwtest"
_BASE_ADDR = 0x20010000

_XH3IRQ_CSRS = {
    "meiea": "0xBE0",
    "meipa": "0xBE1",
    "meifa": "0xBE2",
    "meipra": "0xBE3",
    "meinext": "0xBE4",
    "meicontext": "0xBE5",
}


@dataclass
class InsnItem:
    mw: str
    gas: str | None = None  # defaults to mw
    label_only: bool = False


@dataclass
class IsaGroup:
    name: str
    items: list[InsnItem]
    rvc: bool = False


def find_toolchain(as_override: str | None = None) -> tuple[Path, Path, Path]:
    """Locate (as, ld, objcopy) matching Oasis32/cmake/riscv32_toolchain.cmake."""
    if as_override:
        as_path = Path(as_override)
        if not as_path.is_file():
            raise FileNotFoundError(f"Specified --as not found: {as_path}")
    else:
        hints: list[Path] = []
        pico_tc = os.environ.get("PICO_TOOLCHAIN_PATH")
        if pico_tc:
            hints.append(Path(pico_tc) / "bin")
        home = Path.home()
        for d in sorted(glob.glob(str(home / ".pico-sdk" / "toolchain" / "*" / "bin"))):
            hints.append(Path(d))

        names = ("riscv32-pico-elf-as", "riscv32-unknown-elf-as", "riscv-none-elf-as")
        as_path = None
        for name in names:
            found = shutil.which(name)
            if found:
                as_path = Path(found)
                break
        if as_path is None:
            for d in hints:
                for name in names:
                    for ext in ("", ".exe"):
                        cand = d / (name + ext)
                        if cand.is_file():
                            as_path = cand
                            break
                    if as_path is not None:
                        break
                if as_path is not None:
                    break
        if as_path is None:
            raise FileNotFoundError(
                "Could not find riscv32-pico-elf-as or riscv32-unknown-elf-as. "
                "Pass --as <path> or set PICO_TOOLCHAIN_PATH."
            )

    tc_dir = as_path.parent
    stem = as_path.stem
    if not stem.endswith("-as"):
        raise ValueError(f"Unexpected assembler name {as_path.name!r} (expected *-as)")
    prefix = stem[:-3]
    ext = as_path.suffix

    ld_path = tc_dir / f"{prefix}-ld{ext}"
    objcopy_path = tc_dir / f"{prefix}-objcopy{ext}"
    nm_path = tc_dir / f"{prefix}-nm{ext}"
    for p in (ld_path, objcopy_path, nm_path):
        if not p.is_file():
            raise FileNotFoundError(f"Missing companion tool: {p}")
    return as_path, ld_path, objcopy_path


def _gas_line(item: InsnItem) -> str:
    s = item.gas if item.gas is not None else item.mw
    return s


def assemble_group(
    group: IsaGroup, as_path: Path, ld_path: Path, objcopy_path: Path
) -> tuple[bytes, list[tuple[int, int, str]]]:
    """Assemble group with gas/ld/objcopy, returning (raw_bytes, [(off, end, comment)])."""
    nm_path = as_path.parent / (as_path.stem[:-3] + "-nm" + as_path.suffix)

    gas_lines = [
        ".section .text",
        ".option norelax",
        ".option rvc" if group.rvc else ".option norvc",
        ".global _start",
        "_start:",
    ]

    insn_indices: list[tuple[int, str]] = []
    for idx, item in enumerate(group.items):
        if item.label_only:
            gas_lines.append(_gas_line(item))
        else:
            gas_lines.append(f"__v_{idx}:")
            gas_lines.append(f"    {_gas_line(item)}")
            insn_indices.append((idx, item.mw))
    gas_lines.append("__v_end:")

    with tempfile.TemporaryDirectory(prefix="mw_isa_") as tmp:
        tmp_p = Path(tmp)
        s_file = tmp_p / "vec.s"
        o_file = tmp_p / "vec.o"
        elf_file = tmp_p / "vec.elf"
        bin_file = tmp_p / "vec.bin"

        s_file.write_text("\n".join(gas_lines) + "\n", encoding="ascii")

        as_cmd = [
            str(as_path),
            "-march=rv32imac_zifencei_zicsr",
            "-mabi=ilp32",
            "-o",
            str(o_file),
            str(s_file),
        ]
        r = subprocess.run(as_cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(
                f"gas failed on {group.name}:\n{r.stderr}\n--- source ---\n"
                + "\n".join(gas_lines)
            )

        ld_cmd = [
            str(ld_path),
            "-Ttext",
            hex(_BASE_ADDR),
            "-o",
            str(elf_file),
            str(o_file),
        ]
        r = subprocess.run(ld_cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"ld failed on {group.name}:\n{r.stderr}")

        oc_cmd = [str(objcopy_path), "-O", "binary", str(elf_file), str(bin_file)]
        r = subprocess.run(oc_cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"objcopy failed on {group.name}:\n{r.stderr}")

        nm_cmd = [str(nm_path), "-n", str(elf_file)]
        r = subprocess.run(nm_cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"nm failed on {group.name}:\n{r.stderr}")

        sym_addr: dict[str, int] = {}
        for ln in r.stdout.splitlines():
            parts = ln.split()
            if len(parts) >= 3:
                sym_addr[parts[2]] = int(parts[0], 16)

        raw = bin_file.read_bytes()
        spans: list[tuple[int, int, str]] = []
        for pos, (idx, comment) in enumerate(insn_indices):
            start = sym_addr[f"__v_{idx}"] - _BASE_ADDR
            if pos + 1 < len(insn_indices):
                next_idx = insn_indices[pos + 1][0]
                end = sym_addr[f"__v_{next_idx}"] - _BASE_ADDR
            else:
                end = sym_addr["__v_end"] - _BASE_ADDR
            spans.append((start, end, comment))

        return raw, spans


def build_groups() -> list[IsaGroup]:
    def I(mw: str, gas: str | None = None) -> InsnItem:
        return InsnItem(mw=mw, gas=gas)

    def L(lbl: str) -> InsnItem:
        return InsnItem(mw=lbl, label_only=True)

    return [
        IsaGroup(
            name="isa_rv32i_alu_reg",
            items=[
                I("add t0, t1, t2"),
                I("sub s0, s1, s2"),
                I("sll a0, a1, a2"),
                I("slt a3, a4, a5"),
                I("sltu a6, a7, t3"),
                I("xor t4, t5, t6"),
                I("srl s3, s4, s5"),
                I("sra s6, s7, s8"),
                I("or s9, s10, s11"),
                I("and zero, ra, sp"),
                I("add gp, tp, fp"),
                I("add x31, x0, x1"),
            ],
        ),
        IsaGroup(
            name="isa_rv32i_alu_imm",
            items=[
                I("addi t0, zero, 0"),
                I("addi t1, ra, 1"),
                I("addi t2, sp, -1"),
                I("addi a0, a1, 2047"),
                I("addi a2, a3, -2048"),
                I("slti s0, s1, 42"),
                I("sltiu s2, s3, -1"),
                I("xori t3, t4, 0x55"),
                I("ori t5, t6, -128"),
                I("andi a4, a5, 0x7FF"),
                I("slli a0, a1, 0"),
                I("slli a2, a3, 1"),
                I("slli a4, a5, 31"),
                I("srli s0, s1, 0"),
                I("srli s2, s3, 16"),
                I("srli s4, s5, 31"),
                I("srai t0, t1, 0"),
                I("srai t2, t3, 7"),
                I("srai t4, t5, 31"),
            ],
        ),
        IsaGroup(
            name="isa_rv32i_upper_mem",
            items=[
                I("lui t0, 0"),
                I("lui t1, 1"),
                I("lui t2, 0x12345"),
                I("lui a0, 0xFFFFF"),
                I("auipc a1, 0"),
                I("auipc a2, 0xABCDE"),
                I("lb t0, 0(sp)"),
                I("lh t1, 2(sp)"),
                I("lw t2, 4(sp)"),
                I("lbu t3, -1(s0)"),
                I("lhu t4, 2046(s1)"),
                I("lw a0, -2048(fp)"),
                I("lw a1, (16 + 4)(sp)", "lw a1, 20(sp)"),
                I("sb t0, 0(sp)"),
                I("sh t1, -2(sp)"),
                I("sw t2, 12(sp)"),
                I("sw a0, 2044(s0)"),
                I("sw a1, -2048(s1)"),
            ],
        ),
        IsaGroup(
            name="isa_rv32i_branch_jump",
            items=[
                L("b_top:"),
                I("beq a0, a1, b_fwd"),
                I("bne a2, a3, b_fwd"),
                I("blt t0, t1, b_fwd"),
                I("bge t2, t3, b_fwd"),
                I("bltu s0, s1, b_fwd"),
                I("bgeu s2, s3, b_fwd"),
                I("jal ra, b_fwd"),
                I("jal zero, b_top"),
                I("jalr ra, 0(t0)"),
                I("jalr zero, 4(ra)"),
                I("jalr t1, -4(s0)"),
                I("jalr a0, 2047(a1)"),
                I("jalr a2, -2048(a3)"),
                L("b_fwd:"),
                I("beq t0, t1, b_top"),
                I("bne t2, t3, b_top"),
                I("blt s0, s1, b_top"),
                I("bge s2, s3, b_top"),
                I("bltu a0, a1, b_top"),
                I("bgeu a2, a3, b_top"),
            ],
        ),
        IsaGroup(
            name="isa_rv32i_fence_sys",
            items=[
                I("fence"),
                I("fence rw, rw"),
                I("fence w, o"),
                I("fence iorw, iorw"),
                I("fence.i"),
                I("ecall"),
                I("ebreak"),
                I("mret"),
                I("wfi"),
            ],
        ),
        IsaGroup(
            name="isa_rv32m",
            items=[
                I("mul a0, a1, a2"),
                I("mulh a3, a4, a5"),
                I("mulhsu t0, t1, t2"),
                I("mulhu t3, t4, t5"),
                I("div s0, s1, s2"),
                I("divu s3, s4, s5"),
                I("rem s6, s7, s8"),
                I("remu s9, s10, s11"),
            ],
        ),
        IsaGroup(
            name="isa_rv32a",
            items=[
                I("lr.w t0, (s0)"),
                I("lr.w.aq t1, (s1)"),
                I("lr.w.rl t2, (s2)"),
                I("lr.w.aqrl t3, (s3)"),
                I("sc.w a0, t0, (s0)"),
                I("sc.w.aq a1, t1, (s1)"),
                I("sc.w.rl a2, t2, (s2)"),
                I("sc.w.aqrl a3, t3, (s3)"),
                I("amoswap.w a0, a1, (s0)"),
                I("amoadd.w.aq a1, a2, (s1)"),
                I("amoxor.w.rl a2, a3, (s2)"),
                I("amoand.w.aqrl a3, a4, (s3)"),
                I("amoor.w t0, t1, (s4)"),
                I("amomin.w t1, t2, (s5)"),
                I("amomax.w t2, t3, (s6)"),
                I("amominu.w t3, t4, (s7)"),
                I("amomaxu.w.aqrl t4, t5, (s8)"),
            ],
        ),
        IsaGroup(
            name="isa_csr_standard_and_xh3irq",
            items=[
                I("csrrw t0, mstatus, t1"),
                I("csrrs t2, mie, t3"),
                I("csrrc t4, mip, t5"),
                I("csrrwi a0, mscratch, 0"),
                I("csrrsi a1, mstatus, 8"),
                I("csrrci a2, mie, 31"),
                I("csrr t0, misa"),
                I("csrw mtvec, t1"),
                I("csrs mepc, t2"),
                I("csrc mcause, t3"),
                I("csrwi mtval, 5"),
                I("csrsi mstatus, 8"),
                I("csrci mstatus, 8"),
                I("csrr a0, mcycle"),
                I("csrr a1, mcycleh"),
                I("csrr a2, minstret"),
                I("csrr a3, minstreth"),
                I("csrr a4, mhartid"),
                # Hazard3 Xh3irq CSRs (encoded via numeric CSR IDs in gas oracle)
                I("csrs meiea, t0", f"csrs {_XH3IRQ_CSRS['meiea']}, t0"),
                I("csrr t1, meipa", f"csrr t1, {_XH3IRQ_CSRS['meipa']}"),
                I("csrw meifa, t2", f"csrw {_XH3IRQ_CSRS['meifa']}, t2"),
                I("csrr t3, meipra", f"csrr t3, {_XH3IRQ_CSRS['meipra']}"),
                I("csrr t4, meinext", f"csrr t4, {_XH3IRQ_CSRS['meinext']}"),
                I("csrrw t5, meicontext, t6", f"csrrw t5, {_XH3IRQ_CSRS['meicontext']}, t6"),
                # Raw 12-bit numeric CSR IDs
                I("csrr a0, 0x300"),
                I("csrrw zero, 0xFFF, a1"),
            ],
        ),
        IsaGroup(
            name="isa_rv32c_compressed",
            rvc=True,
            items=[
                L("c_top:"),
                # Quadrant 0
                I("c.addi4spn s0, sp, 4"),
                I("c.addi4spn a5, sp, 1020"),
                I("c.lw a0, 0(s0)"),
                I("c.lw a5, 124(a1)"),
                I("c.sw a2, 0(s1)"),
                I("c.sw a4, 124(a3)"),
                # Quadrant 1
                I("c.nop"),
                I("c.addi a0, 1"),
                I("c.addi a1, 31"),
                I("c.addi a2, -1"),
                I("c.addi a3, -32"),
                I("c.jal c_fwd"),
                I("c.li t0, 0"),
                I("c.li t1, 31"),
                I("c.li t2, -32"),
                I("c.addi16sp sp, 16"),
                I("c.addi16sp sp, 496"),
                I("c.addi16sp sp, -16"),
                I("c.addi16sp sp, -512"),
                I("c.lui t0, 1"),
                I("c.lui t1, 31"),
                I("c.lui t2, 0xFFFFF", "c.lui t2, 0xFFFFF"),
                I("c.lui t3, 0xFFFE0", "c.lui t3, 0xFFFE0"),
                I("c.srli s0, 1"),
                I("c.srli a5, 31"),
                I("c.srai s1, 1"),
                I("c.srai a4, 31"),
                I("c.andi a0, 0"),
                I("c.andi a1, 31"),
                I("c.andi a2, -32"),
                I("c.sub s0, s1"),
                I("c.xor a0, a1"),
                I("c.or a2, a3"),
                I("c.and a4, a5"),
                I("c.j c_fwd"),
                I("c.beqz a0, c_fwd"),
                I("c.bnez a1, c_fwd"),
                # Quadrant 2
                I("c.slli t0, 1"),
                I("c.slli ra, 31"),
                I("c.lwsp ra, 0(sp)"),
                I("c.lwsp s0, 252(sp)"),
                I("c.jr ra"),
                I("c.mv a0, a1"),
                I("c.ebreak"),
                I("c.jalr t0"),
                I("c.add a0, a1"),
                I("c.swsp ra, 0(sp)"),
                I("c.swsp s0, 252(sp)"),
                L("c_fwd:"),
                I("c.j c_top"),
                I("c.jal c_top"),
                I("c.beqz s0, c_top"),
                I("c.bnez a5, c_top"),
            ],
        ),
        IsaGroup(
            name="isa_pseudos",
            items=[
                L("p_top:"),
                # 1-instruction pseudos
                I("mv a0, a1"),
                I("nop"),
                I("not t0, t1"),
                I("neg t2, t3"),
                I("seqz a0, a1"),
                I("snez a2, a3"),
                I("sltz s0, s1"),
                I("sgtz s2, s3"),
                I("j p_fwd"),
                I("jr t0"),
                I("ret"),
                I("jal p_fwd"),
                I("jalr t1"),
                I("beqz a0, p_fwd"),
                I("bnez a1, p_fwd"),
                I("blez a2, p_fwd"),
                I("bgez a3, p_fwd"),
                I("bltz a4, p_fwd"),
                I("bgtz a5, p_fwd"),
                I("bgt t0, t1, p_fwd"),
                I("ble t2, t3, p_fwd"),
                I("bgtu s0, s1, p_fwd"),
                I("bleu s2, s3, p_fwd"),
                # Multi-instruction li (layout-time constants)
                I("li a0, 0"),
                I("li a1, 2047"),
                I("li a2, -2048"),
                I("li a3, -1"),
                I("li t0, 0x12345000"),
                I("li t1, 0x12345678"),
                I("li t2, 0x12345800"),
                I("li t3, 0x20010800"),
                I("li s0, -0x80000000"),
                # Multi-instruction PC-relative pseudos
                I("la a0, p_fwd"),
                I("call p_fwd"),
                I("tail p_fwd"),
                L("p_fwd:"),
                I("la a1, p_top"),
                I("call p_top"),
                I("tail p_top"),
            ],
        ),
    ]


def format_mwtest(
    groups: list[IsaGroup], as_path: Path, ld_path: Path, objcopy_path: Path
) -> str:
    out_lines = [
        "# Midway Core RV32IMAC_Zifencei ISA Conformance Vectors",
        "# Generated by python/gen_isa_vectors.py using GNU gas/ld/objcopy.",
        "# Zero external tools are required at test time.",
        "",
    ]

    for g in groups:
        raw, spans = assemble_group(g, as_path, ld_path, objcopy_path)
        out_lines.append(f"@TEST {g.name}")
        out_lines.append("@LEVEL core")
        out_lines.append("@FILE main.mw")
        out_lines.append(f"code @at 0x{_BASE_ADDR:08X} {{")
        for item in g.items:
            if item.label_only:
                out_lines.append(f"    {item.mw}")
            else:
                out_lines.append(f"        {item.mw}")
        out_lines.append("}")
        out_lines.append('@output "out.bin" code')
        out_lines.append("@EXPECT_HEX out.bin")
        for start, end, comment in spans:
            chunk = raw[start:end]
            hex_str = " ".join(f"{b:02X}" for b in chunk)
            out_lines.append(f"{hex_str:<24} // {comment}")
        out_lines.append("@END")
        out_lines.append("")

    return "\n".join(out_lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate tests/isa.mwtest from GNU gas."
    )
    parser.add_argument("--as", dest="as_path", default=None, help="Path to riscv32 *-as")
    parser.add_argument(
        "--out",
        default=str(_DEFAULT_OUT),
        help="Output .mwtest path (default: ../tests/isa.mwtest)",
    )
    args = parser.parse_args(argv)

    as_path, ld_path, objcopy_path = find_toolchain(args.as_path)
    groups = build_groups()
    content = format_mwtest(groups, as_path, ld_path, objcopy_path)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="ascii")
    print(f"Wrote {out_path} ({len(groups)} test groups) using {as_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
