"""Minimal, headless pure-Python RV32IMC CPU runner for Midway conformance tests.

Strictly for executing portable `@LEVEL plus` (and `@LEVEL core`) compiler tests:
  - Flat zero-initialized RAM window `[load_addr, load_addr + ram_size)` (64 KB default)
  - Top 4 KB (`[load_addr + ram_size - 0x1000, load_addr + ram_size)`) is a
    zero-initialized output capture buffer: `{ len: u32, data: [u8; 4092] }`.
  - 16-byte-aligned `sp` starts just below the capture buffer; `ra = 0xFFFF_FFF0`
    return sentinel.
  - Enforces 16-byte `sp` alignment on calls (`jal`/`jalr` with `rd == ra`),
    `sp == initial_sp` and `s0-s11`/`gp`/`tp` callee-saved sentinels on return,
    unaligned/OOB memory & fetch traps, illegal opcodes, and step limit.
  - Zero `ecall` / Oasis32 hardware / BIOS / DOS emulation.
"""

from __future__ import annotations

from dataclasses import dataclass

RET_SENTINEL = 0xFFFF_FFF0
DEFAULT_RAM_SIZE = 0x10000  # 64 KB
OUT_BUF_SIZE = 0x1000       # Top 4 KB: { len: u32, data: [u8; 4092] }
OUT_BUF_MAX_LEN = OUT_BUF_SIZE - 4
DEFAULT_MAX_STEPS = 1_000_000

_CALLEE_SAVED = (
    (3, "gp"),
    (4, "tp"),
    (8, "s0"),
    (9, "s1"),
    (18, "s2"),
    (19, "s3"),
    (20, "s4"),
    (21, "s5"),
    (22, "s6"),
    (23, "s7"),
    (24, "s8"),
    (25, "s9"),
    (26, "s10"),
    (27, "s11"),
)


class SimTrap(Exception):
    """Raised on any architectural, memory, or ABI contract violation."""

    def __init__(self, message: str, *, stdout: bytes = b"") -> None:
        super().__init__(message)
        self.stdout = stdout


@dataclass(frozen=True)
class SimResult:
    ret_u32: int
    ret_i32: int
    stdout: bytes
    steps: int


def _u32(v: int) -> int:
    return v & 0xFFFFFFFF


def _s32(v: int) -> int:
    v &= 0xFFFFFFFF
    return v - 0x100000000 if v >= 0x80000000 else v


def _sext(v: int, bits: int) -> int:
    sign = 1 << (bits - 1)
    return (v & (sign - 1)) - (v & sign)


def run_rv32(
    image: bytes,
    load_addr: int,
    entry_addr: int | None = None,
    *,
    ram_size: int = DEFAULT_RAM_SIZE,
    max_steps: int = DEFAULT_MAX_STEPS,
) -> SimResult:
    """Execute a flat RV32IMC binary image and return its exit value & stdout."""
    load_addr = _u32(load_addr)
    entry = load_addr if entry_addr is None else _u32(entry_addr)

    # Ensure at least 32 KB headroom above image (and at least ram_size total)
    min_ram = max(ram_size, ((len(image) + 0x8000 + 0xFFF) & ~0xFFF))
    if load_addr + min_ram > 0xFFFF_0000:
        raise SimTrap(
            f"RAM window [0x{load_addr:08X}, +0x{min_ram:X}) collides with return sentinel"
        )

    mem = bytearray(min_ram)
    mem[: len(image)] = image
    ram_end = load_addr + min_ram
    out_buf_addr = ram_end - OUT_BUF_SIZE

    def _read_partial_stdout() -> bytes:
        out_off = out_buf_addr - load_addr
        raw_len = (
            mem[out_off]
            | (mem[out_off + 1] << 8)
            | (mem[out_off + 2] << 16)
            | (mem[out_off + 3] << 24)
        )
        clamped = min(raw_len, OUT_BUF_MAX_LEN)
        return bytes(mem[out_off + 4 : out_off + 4 + clamped])

    try:
        return _exec_rv32(
            mem=mem,
            load_addr=load_addr,
            ram_end=ram_end,
            out_buf_addr=out_buf_addr,
            entry=entry,
            max_steps=max_steps,
        )
    except SimTrap as exc:
        if not exc.stdout:
            exc.stdout = _read_partial_stdout()
        raise


def _exec_rv32(
    *,
    mem: bytearray,
    load_addr: int,
    ram_end: int,
    out_buf_addr: int,
    entry: int,
    max_steps: int,
) -> SimResult:
    regs = [0] * 32
    initial_sp = out_buf_addr & ~0xF
    regs[1] = RET_SENTINEL  # ra
    regs[2] = initial_sp    # sp
    sentinels: dict[int, int] = {}
    for idx, _ in _CALLEE_SAVED:
        val = 0x5000_0000 | idx
        regs[idx] = val
        sentinels[idx] = val

    pc = entry
    steps = 0

    def read_u8(addr: int, cur_pc: int) -> int:
        if addr < load_addr or addr >= ram_end:
            raise SimTrap(f"OOB byte read at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        return mem[addr - load_addr]

    def read_u16(addr: int, cur_pc: int, is_fetch: bool = False) -> int:
        if addr & 1:
            kind = "instruction fetch" if is_fetch else "halfword read"
            raise SimTrap(f"unaligned {kind} at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        if addr < load_addr or addr + 2 > ram_end:
            kind = "instruction fetch" if is_fetch else "halfword read"
            raise SimTrap(f"OOB {kind} at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        off = addr - load_addr
        return mem[off] | (mem[off + 1] << 8)

    def read_u32(addr: int, cur_pc: int) -> int:
        if addr & 3:
            raise SimTrap(f"unaligned word read at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        if addr < load_addr or addr + 4 > ram_end:
            raise SimTrap(f"OOB word read at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        off = addr - load_addr
        return (
            mem[off]
            | (mem[off + 1] << 8)
            | (mem[off + 2] << 16)
            | (mem[off + 3] << 24)
        )

    def write_u8(addr: int, val: int, cur_pc: int) -> None:
        if addr < load_addr or addr >= ram_end:
            raise SimTrap(f"OOB byte write at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        mem[addr - load_addr] = val & 0xFF

    def write_u16(addr: int, val: int, cur_pc: int) -> None:
        if addr & 1:
            raise SimTrap(f"unaligned halfword write at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        if addr < load_addr or addr + 2 > ram_end:
            raise SimTrap(f"OOB halfword write at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        off = addr - load_addr
        mem[off] = val & 0xFF
        mem[off + 1] = (val >> 8) & 0xFF

    def write_u32(addr: int, val: int, cur_pc: int) -> None:
        if addr & 3:
            raise SimTrap(f"unaligned word write at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        if addr < load_addr or addr + 4 > ram_end:
            raise SimTrap(f"OOB word write at 0x{addr:08X} (pc=0x{cur_pc:08X})")
        off = addr - load_addr
        mem[off] = val & 0xFF
        mem[off + 1] = (val >> 8) & 0xFF
        mem[off + 2] = (val >> 16) & 0xFF
        mem[off + 3] = (val >> 24) & 0xFF

    def check_call_sp(cur_pc: int) -> None:
        if regs[2] & 0xF:
            raise SimTrap(
                f"unaligned sp=0x{regs[2]:08X} (not 16-byte aligned) at call pc=0x{cur_pc:08X}"
            )

    while pc != RET_SENTINEL:
        if steps >= max_steps:
            raise SimTrap(f"step limit ({max_steps}) exceeded at pc=0x{pc:08X}")
        steps += 1

        hw = read_u16(pc, pc, is_fetch=True)
        if (hw & 0x3) != 0x3:
            # --- 16-bit RV32C instruction ---
            next_pc = _u32(pc + 2)
            op = hw & 0x3
            f3 = (hw >> 13) & 0x7

            if op == 0:
                if f3 == 0:  # c.addi4spn
                    nzuimm = (
                        (((hw >> 6) & 1) << 2)
                        | (((hw >> 5) & 1) << 3)
                        | (((hw >> 11) & 3) << 4)
                        | (((hw >> 7) & 0xF) << 6)
                    )
                    if nzuimm == 0:
                        raise SimTrap(f"illegal compressed instruction 0x{hw:04X} at pc=0x{pc:08X}")
                    rd = 8 + ((hw >> 2) & 7)
                    regs[rd] = _u32(regs[2] + nzuimm)
                elif f3 == 2:  # c.lw
                    rs1 = 8 + ((hw >> 7) & 7)
                    rd = 8 + ((hw >> 2) & 7)
                    uimm = (
                        (((hw >> 6) & 1) << 2)
                        | (((hw >> 10) & 7) << 3)
                        | (((hw >> 5) & 1) << 6)
                    )
                    regs[rd] = read_u32(_u32(regs[rs1] + uimm), pc)
                elif f3 == 6:  # c.sw
                    rs1 = 8 + ((hw >> 7) & 7)
                    rs2 = 8 + ((hw >> 2) & 7)
                    uimm = (
                        (((hw >> 6) & 1) << 2)
                        | (((hw >> 10) & 7) << 3)
                        | (((hw >> 5) & 1) << 6)
                    )
                    write_u32(_u32(regs[rs1] + uimm), regs[rs2], pc)
                else:
                    raise SimTrap(f"illegal compressed instruction 0x{hw:04X} at pc=0x{pc:08X}")

            elif op == 1:
                if f3 == 0:  # c.nop / c.addi
                    rd = (hw >> 7) & 0x1F
                    imm = _sext((((hw >> 12) & 1) << 5) | ((hw >> 2) & 0x1F), 6)
                    if rd != 0:
                        regs[rd] = _u32(regs[rd] + imm)
                elif f3 == 1 or f3 == 5:  # c.jal (f3==1) / c.j (f3==5)
                    imm = _sext(
                        (((hw >> 3) & 7) << 1)
                        | (((hw >> 11) & 1) << 4)
                        | (((hw >> 2) & 1) << 5)
                        | (((hw >> 7) & 1) << 6)
                        | (((hw >> 6) & 1) << 7)
                        | (((hw >> 9) & 3) << 8)
                        | (((hw >> 8) & 1) << 10)
                        | (((hw >> 12) & 1) << 11),
                        12,
                    )
                    if f3 == 1:
                        check_call_sp(pc)
                        regs[1] = next_pc
                    next_pc = _u32(pc + imm)
                elif f3 == 2:  # c.li
                    rd = (hw >> 7) & 0x1F
                    imm = _sext((((hw >> 12) & 1) << 5) | ((hw >> 2) & 0x1F), 6)
                    if rd != 0:
                        regs[rd] = _u32(imm)
                elif f3 == 3:  # c.addi16sp / c.lui
                    rd = (hw >> 7) & 0x1F
                    if rd == 2:
                        imm = _sext(
                            (((hw >> 6) & 1) << 4)
                            | (((hw >> 2) & 1) << 5)
                            | (((hw >> 5) & 1) << 6)
                            | (((hw >> 3) & 3) << 7)
                            | (((hw >> 12) & 1) << 9),
                            10,
                        )
                        if imm == 0:
                            raise SimTrap(f"illegal c.addi16sp imm=0 at pc=0x{pc:08X}")
                        regs[2] = _u32(regs[2] + imm)
                    elif rd != 0:
                        imm = _sext((((hw >> 12) & 1) << 17) | (((hw >> 2) & 0x1F) << 12), 18)
                        if imm == 0:
                            raise SimTrap(f"illegal c.lui imm=0 at pc=0x{pc:08X}")
                        regs[rd] = _u32(imm)
                    else:
                        raise SimTrap(f"illegal compressed instruction 0x{hw:04X} at pc=0x{pc:08X}")
                elif f3 == 4:  # c.srli / c.srai / c.andi / c.sub / c.xor / c.or / c.and
                    subop = (hw >> 10) & 3
                    rd = 8 + ((hw >> 7) & 7)
                    bit12 = (hw >> 12) & 1
                    imm5 = (hw >> 2) & 0x1F
                    if subop == 0:  # c.srli
                        if bit12 != 0:
                            raise SimTrap(f"illegal c.srli shamt>=32 at pc=0x{pc:08X}")
                        regs[rd] = _u32(regs[rd] >> imm5)
                    elif subop == 1:  # c.srai
                        if bit12 != 0:
                            raise SimTrap(f"illegal c.srai shamt>=32 at pc=0x{pc:08X}")
                        regs[rd] = _u32(_s32(regs[rd]) >> imm5)
                    elif subop == 2:  # c.andi
                        imm = _sext((bit12 << 5) | imm5, 6)
                        regs[rd] = _u32(regs[rd] & _u32(imm))
                    else:
                        if bit12 != 0:
                            raise SimTrap(f"illegal compressed instruction 0x{hw:04X} at pc=0x{pc:08X}")
                        rs2 = 8 + ((hw >> 2) & 7)
                        f2 = (hw >> 5) & 3
                        if f2 == 0:
                            regs[rd] = _u32(regs[rd] - regs[rs2])
                        elif f2 == 1:
                            regs[rd] = regs[rd] ^ regs[rs2]
                        elif f2 == 2:
                            regs[rd] = regs[rd] | regs[rs2]
                        else:
                            regs[rd] = regs[rd] & regs[rs2]
                elif f3 == 6 or f3 == 7:  # c.beqz / c.bnez
                    rs1 = 8 + ((hw >> 7) & 7)
                    imm = _sext(
                        (((hw >> 3) & 3) << 1)
                        | (((hw >> 10) & 3) << 3)
                        | (((hw >> 2) & 1) << 5)
                        | (((hw >> 5) & 3) << 6)
                        | (((hw >> 12) & 1) << 8),
                        9,
                    )
                    cond = (regs[rs1] == 0) if f3 == 6 else (regs[rs1] != 0)
                    if cond:
                        next_pc = _u32(pc + imm)
                else:
                    raise SimTrap(f"illegal compressed instruction 0x{hw:04X} at pc=0x{pc:08X}")

            else:  # op == 2
                if f3 == 0:  # c.slli
                    rd = (hw >> 7) & 0x1F
                    if (hw >> 12) & 1:
                        raise SimTrap(f"illegal c.slli shamt>=32 at pc=0x{pc:08X}")
                    shamt = (hw >> 2) & 0x1F
                    if rd != 0:
                        regs[rd] = _u32(regs[rd] << shamt)
                elif f3 == 2:  # c.lwsp
                    rd = (hw >> 7) & 0x1F
                    if rd == 0:
                        raise SimTrap(f"illegal c.lwsp rd=x0 at pc=0x{pc:08X}")
                    uimm = (
                        (((hw >> 4) & 7) << 2)
                        | (((hw >> 12) & 1) << 5)
                        | (((hw >> 2) & 3) << 6)
                    )
                    regs[rd] = read_u32(_u32(regs[2] + uimm), pc)
                elif f3 == 4:  # c.jr / c.mv / c.ebreak / c.jalr / c.add
                    bit12 = (hw >> 12) & 1
                    rs1 = (hw >> 7) & 0x1F
                    rs2 = (hw >> 2) & 0x1F
                    if bit12 == 0:
                        if rs2 == 0:  # c.jr
                            if rs1 == 0:
                                raise SimTrap(f"illegal c.jr rs1=x0 at pc=0x{pc:08X}")
                            next_pc = regs[rs1] & ~1
                        else:  # c.mv
                            if rs1 != 0:
                                regs[rs1] = regs[rs2]
                    else:
                        if rs1 == 0 and rs2 == 0:
                            raise SimTrap(f"c.ebreak at pc=0x{pc:08X}")
                        if rs2 == 0:  # c.jalr
                            check_call_sp(pc)
                            target = regs[rs1] & ~1
                            regs[1] = next_pc
                            next_pc = target
                        else:  # c.add
                            if rs1 != 0:
                                regs[rs1] = _u32(regs[rs1] + regs[rs2])
                elif f3 == 6:  # c.swsp
                    rs2 = (hw >> 2) & 0x1F
                    uimm = (((hw >> 9) & 0xF) << 2) | (((hw >> 7) & 3) << 6)
                    write_u32(_u32(regs[2] + uimm), regs[rs2], pc)
                else:
                    raise SimTrap(f"illegal compressed instruction 0x{hw:04X} at pc=0x{pc:08X}")

            regs[0] = 0
            pc = next_pc
            continue

        # --- 32-bit RV32IM instruction ---
        hi = read_u16(_u32(pc + 2), pc, is_fetch=True)
        insn = hw | (hi << 16)
        next_pc = _u32(pc + 4)

        opcode = insn & 0x7F
        rd = (insn >> 7) & 0x1F
        f3 = (insn >> 12) & 0x7
        rs1 = (insn >> 15) & 0x1F
        rs2 = (insn >> 20) & 0x1F
        f7 = (insn >> 25) & 0x7F

        if opcode == 0x37:  # LUI
            regs[rd] = insn & 0xFFFFF000

        elif opcode == 0x17:  # AUIPC
            regs[rd] = _u32(pc + (insn & 0xFFFFF000))

        elif opcode == 0x6F:  # JAL
            imm = _sext(
                (((insn >> 21) & 0x3FF) << 1)
                | (((insn >> 20) & 1) << 11)
                | (((insn >> 12) & 0xFF) << 12)
                | (((insn >> 31) & 1) << 20),
                21,
            )
            if rd == 1:
                check_call_sp(pc)
            regs[rd] = next_pc
            next_pc = _u32(pc + imm)

        elif opcode == 0x67:  # JALR
            if f3 != 0:
                raise SimTrap(f"illegal jalr funct3={f3} at pc=0x{pc:08X}")
            imm = _sext(insn >> 20, 12)
            if rd == 1:
                check_call_sp(pc)
            target = _u32(regs[rs1] + imm) & ~1
            regs[rd] = next_pc
            next_pc = target

        elif opcode == 0x63:  # BRANCH
            imm = _sext(
                (((insn >> 8) & 0xF) << 1)
                | (((insn >> 25) & 0x3F) << 5)
                | (((insn >> 7) & 1) << 11)
                | (((insn >> 31) & 1) << 12),
                13,
            )
            a, b = regs[rs1], regs[rs2]
            if f3 == 0:
                take = a == b
            elif f3 == 1:
                take = a != b
            elif f3 == 4:
                take = _s32(a) < _s32(b)
            elif f3 == 5:
                take = _s32(a) >= _s32(b)
            elif f3 == 6:
                take = a < b
            elif f3 == 7:
                take = a >= b
            else:
                raise SimTrap(f"illegal branch funct3={f3} at pc=0x{pc:08X}")
            if take:
                next_pc = _u32(pc + imm)

        elif opcode == 0x03:  # LOAD
            imm = _sext(insn >> 20, 12)
            addr = _u32(regs[rs1] + imm)
            if f3 == 0:  # lb
                regs[rd] = _u32(_sext(read_u8(addr, pc), 8))
            elif f3 == 1:  # lh
                regs[rd] = _u32(_sext(read_u16(addr, pc), 16))
            elif f3 == 2:  # lw
                regs[rd] = read_u32(addr, pc)
            elif f3 == 4:  # lbu
                regs[rd] = read_u8(addr, pc)
            elif f3 == 5:  # lhu
                regs[rd] = read_u16(addr, pc)
            else:
                raise SimTrap(f"illegal load funct3={f3} at pc=0x{pc:08X}")

        elif opcode == 0x23:  # STORE
            imm = _sext(((insn >> 7) & 0x1F) | (((insn >> 25) & 0x7F) << 5), 12)
            addr = _u32(regs[rs1] + imm)
            if f3 == 0:  # sb
                write_u8(addr, regs[rs2], pc)
            elif f3 == 1:  # sh
                write_u16(addr, regs[rs2], pc)
            elif f3 == 2:  # sw
                write_u32(addr, regs[rs2], pc)
            else:
                raise SimTrap(f"illegal store funct3={f3} at pc=0x{pc:08X}")

        elif opcode == 0x13:  # OP-IMM
            imm = _sext(insn >> 20, 12)
            a = regs[rs1]
            if f3 == 0:  # addi
                regs[rd] = _u32(a + imm)
            elif f3 == 2:  # slti
                regs[rd] = 1 if _s32(a) < imm else 0
            elif f3 == 3:  # sltiu
                regs[rd] = 1 if a < _u32(imm) else 0
            elif f3 == 4:  # xori
                regs[rd] = a ^ _u32(imm)
            elif f3 == 6:  # ori
                regs[rd] = a | _u32(imm)
            elif f3 == 7:  # andi
                regs[rd] = a & _u32(imm)
            elif f3 == 1:  # slli
                if f7 != 0:
                    raise SimTrap(f"illegal slli funct7=0x{f7:02X} at pc=0x{pc:08X}")
                regs[rd] = _u32(a << rs2)
            elif f3 == 5:  # srli / srai
                if f7 == 0x00:
                    regs[rd] = _u32(a >> rs2)
                elif f7 == 0x20:
                    regs[rd] = _u32(_s32(a) >> rs2)
                else:
                    raise SimTrap(f"illegal shift-imm funct7=0x{f7:02X} at pc=0x{pc:08X}")

        elif opcode == 0x33:  # OP / MULDIV
            a, b = regs[rs1], regs[rs2]
            if f7 == 0x01:  # RV32M
                if f3 == 0:  # mul
                    regs[rd] = _u32(_s32(a) * _s32(b))
                elif f3 == 1:  # mulh
                    regs[rd] = _u32((_s32(a) * _s32(b)) >> 32)
                elif f3 == 2:  # mulhsu
                    regs[rd] = _u32((_s32(a) * b) >> 32)
                elif f3 == 3:  # mulhu
                    regs[rd] = _u32((a * b) >> 32)
                elif f3 == 4:  # div
                    sa, sb = _s32(a), _s32(b)
                    if sb == 0:
                        regs[rd] = 0xFFFFFFFF
                    elif sa == -0x80000000 and sb == -1:
                        regs[rd] = 0x80000000
                    else:
                        q = abs(sa) // abs(sb)
                        if (sa < 0) ^ (sb < 0):
                            q = -q
                        regs[rd] = _u32(q)
                elif f3 == 5:  # divu
                    regs[rd] = 0xFFFFFFFF if b == 0 else _u32(a // b)
                elif f3 == 6:  # rem
                    sa, sb = _s32(a), _s32(b)
                    if sb == 0:
                        regs[rd] = a
                    elif sa == -0x80000000 and sb == -1:
                        regs[rd] = 0
                    else:
                        q = abs(sa) // abs(sb)
                        if (sa < 0) ^ (sb < 0):
                            q = -q
                        regs[rd] = _u32(sa - q * sb)
                else:  # f3 == 7: remu
                    regs[rd] = a if b == 0 else _u32(a % b)
            elif f7 == 0x00:
                if f3 == 0:
                    regs[rd] = _u32(a + b)
                elif f3 == 1:
                    regs[rd] = _u32(a << (b & 31))
                elif f3 == 2:
                    regs[rd] = 1 if _s32(a) < _s32(b) else 0
                elif f3 == 3:
                    regs[rd] = 1 if a < b else 0
                elif f3 == 4:
                    regs[rd] = a ^ b
                elif f3 == 5:
                    regs[rd] = _u32(a >> (b & 31))
                elif f3 == 6:
                    regs[rd] = a | b
                else:
                    regs[rd] = a & b
            elif f7 == 0x20:
                if f3 == 0:
                    regs[rd] = _u32(a - b)
                elif f3 == 5:
                    regs[rd] = _u32(_s32(a) >> (b & 31))
                else:
                    raise SimTrap(f"illegal OP funct7=0x20 funct3={f3} at pc=0x{pc:08X}")
            else:
                raise SimTrap(f"illegal OP funct7=0x{f7:02X} at pc=0x{pc:08X}")

        elif opcode == 0x0F:  # FENCE / FENCE.I
            if f3 not in (0, 1):
                raise SimTrap(f"illegal MISC-MEM funct3={f3} at pc=0x{pc:08X}")

        elif opcode == 0x73:  # SYSTEM
            if insn == 0x00000073:  # ecall
                raise SimTrap(f"unsupported ecall a7=0x{regs[17]:X} at pc=0x{pc:08X}")
            elif insn == 0x00100073:  # ebreak
                raise SimTrap(f"ebreak at pc=0x{pc:08X}")
            else:
                raise SimTrap(f"unsupported SYSTEM instruction 0x{insn:08X} at pc=0x{pc:08X}")

        else:
            raise SimTrap(f"illegal instruction 0x{insn:08X} at pc=0x{pc:08X}")

        regs[0] = 0
        pc = next_pc

    # --- Return ABI verification ---
    if regs[2] != initial_sp:
        raise SimTrap(
            f"sp mismatch on return: expected 0x{initial_sp:08X}, got 0x{regs[2]:08X}"
        )
    for idx, rname in _CALLEE_SAVED:
        if regs[idx] != sentinels[idx]:
            raise SimTrap(
                f"callee-saved register {rname} (x{idx}) clobbered: "
                f"expected 0x{sentinels[idx]:08X}, got 0x{regs[idx]:08X}"
            )

    out_len = read_u32(out_buf_addr, RET_SENTINEL)
    if out_len > OUT_BUF_MAX_LEN:
        raise SimTrap(
            f"output capture buffer length {out_len} exceeds max {OUT_BUF_MAX_LEN}"
        )
    out_off = out_buf_addr - load_addr
    stdout = bytes(mem[out_off + 4 : out_off + 4 + out_len])

    return SimResult(
        ret_u32=regs[10],
        ret_i32=_s32(regs[10]),
        stdout=stdout,
        steps=steps,
    )
