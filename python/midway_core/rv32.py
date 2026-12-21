"""Pure RV32IMAC_Zifencei + Zicsr + Hazard3 Xh3irq + pseudo encoder & sizer."""

from __future__ import annotations

from typing import Callable

from .errors import MidwayError, SourceLoc
from .parser import Expr, ExprOperand, InsnStmt, MemOperand, Operand, PathExpr

REGS: dict[str, int] = {
    "zero": 0,
    "ra": 1,
    "sp": 2,
    "gp": 3,
    "tp": 4,
    "t0": 5,
    "t1": 6,
    "t2": 7,
    "s0": 8,
    "fp": 8,
    "s1": 9,
    "a0": 10,
    "a1": 11,
    "a2": 12,
    "a3": 13,
    "a4": 14,
    "a5": 15,
    "a6": 16,
    "a7": 17,
    "s2": 18,
    "s3": 19,
    "s4": 20,
    "s5": 21,
    "s6": 22,
    "s7": 23,
    "s8": 24,
    "s9": 25,
    "s10": 26,
    "s11": 27,
    "t3": 28,
    "t4": 29,
    "t5": 30,
    "t6": 31,
}
for _i in range(32):
    REGS[f"x{_i}"] = _i

CSRS: dict[str, int] = {
    "mstatus": 0x300,
    "misa": 0x301,
    "mie": 0x304,
    "mtvec": 0x305,
    "mscratch": 0x340,
    "mepc": 0x341,
    "mcause": 0x342,
    "mtval": 0x343,
    "mip": 0x344,
    "mcycle": 0xB00,
    "minstret": 0xB02,
    "mcycleh": 0xB80,
    "minstreth": 0xB82,
    "mhartid": 0xF14,
    # Hazard3 Xh3irq CSRs
    "meiea": 0xBE0,
    "meipa": 0xBE1,
    "meifa": 0xBE2,
    "meipra": 0xBE3,
    "meinext": 0xBE4,
    "meicontext": 0xBE5,
}

# R-type (opcode, funct3, funct7)
_R_TYPE: dict[str, tuple[int, int, int]] = {
    "add": (0x33, 0x0, 0x00),
    "sub": (0x33, 0x0, 0x20),
    "sll": (0x33, 0x1, 0x00),
    "slt": (0x33, 0x2, 0x00),
    "sltu": (0x33, 0x3, 0x00),
    "xor": (0x33, 0x4, 0x00),
    "srl": (0x33, 0x5, 0x00),
    "sra": (0x33, 0x5, 0x20),
    "or": (0x33, 0x6, 0x00),
    "and": (0x33, 0x7, 0x00),
    # RV32M
    "mul": (0x33, 0x0, 0x01),
    "mulh": (0x33, 0x1, 0x01),
    "mulhsu": (0x33, 0x2, 0x01),
    "mulhu": (0x33, 0x3, 0x01),
    "div": (0x33, 0x4, 0x01),
    "divu": (0x33, 0x5, 0x01),
    "rem": (0x33, 0x6, 0x01),
    "remu": (0x33, 0x7, 0x01),
}

_I_ALU: dict[str, int] = {
    "addi": 0x0,
    "slti": 0x2,
    "sltiu": 0x3,
    "xori": 0x4,
    "ori": 0x6,
    "andi": 0x7,
}

_I_SHIFT: dict[str, tuple[int, int]] = {
    "slli": (0x1, 0x00),
    "srli": (0x5, 0x00),
    "srai": (0x5, 0x20),
}

_LOADS: dict[str, int] = {
    "lb": 0x0,
    "lh": 0x1,
    "lw": 0x2,
    "lbu": 0x4,
    "lhu": 0x5,
}

_STORES: dict[str, int] = {
    "sb": 0x0,
    "sh": 0x1,
    "sw": 0x2,
}

_BRANCHES: dict[str, int] = {
    "beq": 0x0,
    "bne": 0x1,
    "blt": 0x4,
    "bge": 0x5,
    "bltu": 0x6,
    "bgeu": 0x7,
}

_AMOS: dict[str, int] = {
    "lr.w": 0x02,
    "sc.w": 0x03,
    "amoswap.w": 0x01,
    "amoadd.w": 0x00,
    "amoxor.w": 0x04,
    "amoand.w": 0x0C,
    "amoor.w": 0x08,
    "amomin.w": 0x10,
    "amomax.w": 0x14,
    "amominu.w": 0x18,
    "amomaxu.w": 0x1C,
}

_CSR_REG: dict[str, int] = {
    "csrrw": 0x1,
    "csrrs": 0x2,
    "csrrc": 0x3,
}

_CSR_IMM: dict[str, int] = {
    "csrrwi": 0x5,
    "csrrsi": 0x6,
    "csrrci": 0x7,
}

_RVC_MNEMONICS = frozenset(
    {
        "c.addi4spn",
        "c.lw",
        "c.sw",
        "c.nop",
        "c.addi",
        "c.jal",
        "c.li",
        "c.addi16sp",
        "c.lui",
        "c.srli",
        "c.srai",
        "c.andi",
        "c.sub",
        "c.xor",
        "c.or",
        "c.and",
        "c.j",
        "c.beqz",
        "c.bnez",
        "c.slli",
        "c.lwsp",
        "c.jr",
        "c.mv",
        "c.ebreak",
        "c.jalr",
        "c.add",
        "c.swsp",
    }
)

_PSEUDO_1_OPS = frozenset(
    {
        "mv",
        "nop",
        "not",
        "neg",
        "seqz",
        "snez",
        "sltz",
        "sgtz",
        "j",
        "jr",
        "ret",
        "beqz",
        "bnez",
        "blez",
        "bgez",
        "bltz",
        "bgtz",
        "bgt",
        "ble",
        "bgtu",
        "bleu",
        "csrr",
        "csrw",
        "csrs",
        "csrc",
        "csrwi",
        "csrsi",
        "csrci",
    }
)


def _split_amo(mn: str) -> tuple[str, int, int] | None:
    """Split RV32A mnemonic into (base, aq, rl) or None."""
    aq = 0
    rl = 0
    base = mn
    if mn.endswith(".aqrl"):
        base = mn[:-5]
        aq = 1
        rl = 1
    elif mn.endswith(".aq"):
        base = mn[:-3]
        aq = 1
    elif mn.endswith(".rl"):
        base = mn[:-3]
        rl = 1
    if base in _AMOS:
        return base, aq, rl
    return None


def is_known_mnemonic(mn: str) -> bool:
    if (
        mn in _R_TYPE
        or mn in _I_ALU
        or mn in _I_SHIFT
        or mn in _LOADS
        or mn in _STORES
        or mn in _BRANCHES
        or mn in _CSR_REG
        or mn in _CSR_IMM
        or mn in _RVC_MNEMONICS
        or mn in _PSEUDO_1_OPS
        or mn in ("lui", "auipc", "jal", "jalr", "fence", "fence.i", "ecall", "ebreak", "mret", "wfi", "li", "la", "call", "tail")
    ):
        return True
    return _split_amo(mn) is not None


def is_reserved_word(name: str) -> bool:
    return name in REGS or name in CSRS or is_known_mnemonic(name)


def _w32(v: int) -> bytes:
    return (v & 0xFFFFFFFF).to_bytes(4, "little")


def _w16(v: int) -> bytes:
    return (v & 0xFFFF).to_bytes(2, "little")


def _enc_r(opcode: int, rd: int, funct3: int, rs1: int, rs2: int, funct7: int) -> bytes:
    return _w32((funct7 << 25) | (rs2 << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode)


def _enc_i(opcode: int, rd: int, funct3: int, rs1: int, imm12: int) -> bytes:
    return _w32(((imm12 & 0xFFF) << 20) | (rs1 << 15) | (funct3 << 12) | (rd << 7) | opcode)


def _enc_s(opcode: int, funct3: int, rs1: int, rs2: int, imm12: int) -> bytes:
    imm = imm12 & 0xFFF
    return _w32(
        (((imm >> 5) & 0x7F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | ((imm & 0x1F) << 7)
        | opcode
    )


def _enc_b(funct3: int, rs1: int, rs2: int, offset: int, loc: SourceLoc) -> bytes:
    if (offset & 1) != 0 or offset < -4096 or offset > 4094:
        raise MidwayError("E608", loc, f"branch offset {offset} out of range")
    imm = offset & 0x1FFF
    b12 = (imm >> 12) & 1
    b11 = (imm >> 11) & 1
    b10_5 = (imm >> 5) & 0x3F
    b4_1 = (imm >> 1) & 0xF
    return _w32(
        (b12 << 31)
        | (b10_5 << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (funct3 << 12)
        | (b4_1 << 8)
        | (b11 << 7)
        | 0x63
    )


def _enc_u(opcode: int, rd: int, imm20: int) -> bytes:
    return _w32(((imm20 & 0xFFFFF) << 12) | (rd << 7) | opcode)


def _enc_j(rd: int, offset: int, loc: SourceLoc) -> bytes:
    if (offset & 1) != 0 or offset < -1048576 or offset > 1048574:
        raise MidwayError("E608", loc, f"jump offset {offset} out of range")
    imm = offset & 0x1FFFFF
    b20 = (imm >> 20) & 1
    b19_12 = (imm >> 12) & 0xFF
    b11 = (imm >> 11) & 1
    b10_1 = (imm >> 1) & 0x3FF
    return _w32((b20 << 31) | (b10_1 << 21) | (b11 << 20) | (b19_12 << 12) | (rd << 7) | 0x6F)


def _split_hi_lo(val: int) -> tuple[int, int]:
    """Compute canonical RISC-V hi20 and signed lo12 with +0x800 rounding."""
    v32 = val & 0xFFFFFFFF
    hi20 = ((v32 + 0x800) >> 12) & 0xFFFFF
    lo12 = v32 & 0xFFF
    if lo12 >= 0x800:
        lo12 -= 0x1000
    return hi20, lo12


def _parse_reg(
    op: Operand,
    resolve_reg: Callable[[str, SourceLoc], str | None] | None = None,
) -> int:
    if isinstance(op, ExprOperand) and isinstance(op.expr, PathExpr) and not op.expr.rooted and len(op.expr.parts) == 1:
        name = op.expr.parts[0]
        if name in REGS:
            return REGS[name]
        if resolve_reg is not None:
            mapped = resolve_reg(name, op.loc)
            if mapped is not None and mapped in REGS:
                return REGS[mapped]
    raise MidwayError("E605", op.loc, "expected register operand")


def _parse_prime_reg(
    op: Operand,
    resolve_reg: Callable[[str, SourceLoc], str | None] | None = None,
) -> int:
    r = _parse_reg(op, resolve_reg)
    if 8 <= r <= 15:
        return r - 8
    raise MidwayError("E605", op.loc, "expected compressed register x8-x15 (s0-s1, a0-a5)")


def _parse_reg_name(
    name: str,
    loc: SourceLoc,
    resolve_reg: Callable[[str, SourceLoc], str | None] | None = None,
) -> int:
    if name in REGS:
        return REGS[name]
    if resolve_reg is not None:
        mapped = resolve_reg(name, loc)
        if mapped is not None and mapped in REGS:
            return REGS[mapped]
    raise MidwayError("E604", loc, f"unknown register {name!r}")


def _parse_expr_op(op: Operand) -> Expr:
    if isinstance(op, ExprOperand):
        return op.expr
    raise MidwayError("E605", op.loc, "expected expression operand")


def _parse_csr(op: Operand, eval_int: Callable[[Expr], int]) -> int:
    if isinstance(op, ExprOperand) and isinstance(op.expr, PathExpr) and not op.expr.rooted and len(op.expr.parts) == 1:
        name = op.expr.parts[0]
        if name in CSRS:
            return CSRS[name]
        # Could still be a @const holding a numeric CSR ID, so fall through to eval_int
    val = eval_int(_parse_expr_op(op))
    if val < 0 or val > 0xFFF:
        raise MidwayError("E609", op.loc, f"CSR id {val} out of range 0..0xFFF")
    return val


def _check_s12(val: int, loc: SourceLoc) -> int:
    if val < -2048 or val > 2047:
        raise MidwayError("E609", loc, f"signed 12-bit immediate {val} out of range")
    return val


def _check_u5(val: int, loc: SourceLoc) -> int:
    if val < 0 or val > 31:
        raise MidwayError("E609", loc, f"5-bit unsigned immediate {val} out of range")
    return val


def _check_u20(val: int, loc: SourceLoc) -> int:
    if val < 0 or val > 0xFFFFF:
        raise MidwayError("E609", loc, f"20-bit upper immediate {val} out of range")
    return val


def _parse_fence_bits(op: Operand) -> int:
    if not (isinstance(op, ExprOperand) and isinstance(op.expr, PathExpr) and not op.expr.rooted and len(op.expr.parts) == 1):
        raise MidwayError("E605", op.loc, "expected fence pred/succ (subset of iorw)")
    s = op.expr.parts[0]
    bits = 0
    mapping = {"i": 8, "o": 4, "r": 2, "w": 1}
    for ch in s:
        if ch not in mapping:
            raise MidwayError("E605", op.loc, f"invalid fence flag {ch!r}")
        bits |= mapping[ch]
    if bits == 0:
        raise MidwayError("E605", op.loc, "empty fence flags")
    return bits


def insn_size(
    stmt: InsnStmt,
    norvc: bool,
    try_eval_int: Callable[[Expr], int | None],
) -> int:
    """Validate mnemonic / @norvc and return instruction byte size."""
    mn = stmt.mnemonic
    if not is_known_mnemonic(mn):
        raise MidwayError("E604", stmt.loc, f"unknown mnemonic {mn!r}")
    if mn in _RVC_MNEMONICS:
        if norvc:
            raise MidwayError("E607", stmt.loc, f"{mn} inside @norvc")
        return 2
    if mn in ("la", "call", "tail"):
        return 8
    if mn == "li":
        if len(stmt.operands) != 2:
            raise MidwayError("E605", stmt.loc, "li expects 2 operands")
        imm = try_eval_int(_parse_expr_op(stmt.operands[1]))
        if imm is None:
            return 8  # Stage 1 bring-up: fixed 2-instruction width for forward li
        if imm < -0x80000000 or imm > 0xFFFFFFFF:
            raise MidwayError("E609", stmt.loc, f"li immediate {imm} out of 32-bit range")
        s32 = imm - 0x100000000 if imm >= 0x80000000 else imm
        if -2048 <= s32 <= 2047:
            return 4
        _, lo12 = _split_hi_lo(s32)
        return 4 if lo12 == 0 else 8
    return 4


def encode_insn(
    stmt: InsnStmt,
    pc: int,
    norvc: bool,
    expected_size: int,
    eval_int: Callable[[Expr], int],
    resolve_reg: Callable[[str, SourceLoc], str | None] | None = None,
) -> bytes:
    """Encode an InsnStmt at `pc` into exact little-endian bytes."""
    mn = stmt.mnemonic
    ops = stmt.operands
    loc = stmt.loc

    if not is_known_mnemonic(mn):
        raise MidwayError("E604", loc, f"unknown mnemonic {mn!r}")
    if mn in _RVC_MNEMONICS and norvc:
        raise MidwayError("E607", loc, f"{mn} inside @norvc")

    def need(n: int) -> None:
        if len(ops) != n:
            raise MidwayError("E605", loc, f"{mn} expects {n} operand(s), got {len(ops)}")

    def reg(op: Operand) -> int:
        return _parse_reg(op, resolve_reg)

    def reg_name(name: str, rloc: SourceLoc) -> int:
        return _parse_reg_name(name, rloc, resolve_reg)

    # R-type (RV32I + RV32M)
    if mn in _R_TYPE:
        need(3)
        opcode, f3, f7 = _R_TYPE[mn]
        return _enc_r(opcode, reg(ops[0]), f3, reg(ops[1]), reg(ops[2]), f7)

    # I-type ALU
    if mn in _I_ALU:
        need(3)
        imm = _check_s12(eval_int(_parse_expr_op(ops[2])), ops[2].loc)
        return _enc_i(0x13, reg(ops[0]), _I_ALU[mn], reg(ops[1]), imm)

    # I-type shifts
    if mn in _I_SHIFT:
        need(3)
        f3, f7 = _I_SHIFT[mn]
        shamt = _check_u5(eval_int(_parse_expr_op(ops[2])), ops[2].loc)
        return _enc_i(0x13, reg(ops[0]), f3, reg(ops[1]), (f7 << 5) | shamt)

    # Upper immediates
    if mn in ("lui", "auipc"):
        need(2)
        imm20 = _check_u20(eval_int(_parse_expr_op(ops[1])), ops[1].loc)
        return _enc_u(0x37 if mn == "lui" else 0x17, reg(ops[0]), imm20)

    # Loads
    if mn in _LOADS:
        need(2)
        if not isinstance(ops[1], MemOperand):
            raise MidwayError("E605", ops[1].loc, f"{mn} expects offset(rs1)")
        off = _check_s12(eval_int(ops[1].offset) if ops[1].offset is not None else 0, ops[1].loc)
        return _enc_i(0x03, reg(ops[0]), _LOADS[mn], reg_name(ops[1].base, ops[1].loc), off)

    # Stores
    if mn in _STORES:
        need(2)
        if not isinstance(ops[1], MemOperand):
            raise MidwayError("E605", ops[1].loc, f"{mn} expects offset(rs1)")
        off = _check_s12(eval_int(ops[1].offset) if ops[1].offset is not None else 0, ops[1].loc)
        return _enc_s(0x23, _STORES[mn], reg_name(ops[1].base, ops[1].loc), reg(ops[0]), off)

    # Branches
    if mn in _BRANCHES:
        need(3)
        target = eval_int(_parse_expr_op(ops[2]))
        return _enc_b(_BRANCHES[mn], reg(ops[0]), reg(ops[1]), target - pc, loc)

    # jal (1-op or 2-op)
    if mn == "jal":
        if len(ops) == 1:
            target = eval_int(_parse_expr_op(ops[0]))
            return _enc_j(1, target - pc, loc)
        if len(ops) == 2:
            target = eval_int(_parse_expr_op(ops[1]))
            return _enc_j(reg(ops[0]), target - pc, loc)
        raise MidwayError("E605", loc, "jal expects 1 or 2 operands")

    # jalr (1-op, 2-op `rd, off(rs1)`, or 3-op `rd, rs1, imm`)
    if mn == "jalr":
        if len(ops) == 1:
            return _enc_i(0x67, 1, 0, reg(ops[0]), 0)
        if len(ops) == 2 and isinstance(ops[1], MemOperand):
            off = _check_s12(eval_int(ops[1].offset) if ops[1].offset is not None else 0, ops[1].loc)
            return _enc_i(0x67, reg(ops[0]), 0, reg_name(ops[1].base, ops[1].loc), off)
        if len(ops) == 3:
            off = _check_s12(eval_int(_parse_expr_op(ops[2])), ops[2].loc)
            return _enc_i(0x67, reg(ops[0]), 0, reg(ops[1]), off)
        raise MidwayError("E605", loc, "invalid jalr operand form")

    # Fence & System
    if mn == "fence":
        if len(ops) == 0:
            pred, succ = 0xF, 0xF
        elif len(ops) == 2:
            pred = _parse_fence_bits(ops[0])
            succ = _parse_fence_bits(ops[1])
        else:
            raise MidwayError("E605", loc, "fence expects 0 or 2 operands")
        return _enc_i(0x0F, 0, 0, 0, (pred << 4) | succ)
    if mn == "fence.i":
        need(0)
        return _enc_i(0x0F, 0, 1, 0, 0)
    if mn == "ecall":
        need(0)
        return _w32(0x00000073)
    if mn == "ebreak":
        need(0)
        return _w32(0x00100073)
    if mn == "mret":
        need(0)
        return _w32(0x30200073)
    if mn == "wfi":
        need(0)
        return _w32(0x10500073)

    # RV32A
    amo = _split_amo(mn)
    if amo is not None:
        base, aq, rl = amo
        funct5 = _AMOS[base]
        f7 = (funct5 << 2) | (aq << 1) | rl
        if base == "lr.w":
            need(2)
            if not isinstance(ops[1], MemOperand) or ops[1].offset is not None:
                raise MidwayError("E605", ops[1].loc, "lr.w expects (rs1)")
            return _enc_r(0x2F, reg(ops[0]), 0x2, reg_name(ops[1].base, ops[1].loc), 0, f7)
        need(3)
        if not isinstance(ops[2], MemOperand) or ops[2].offset is not None:
            raise MidwayError("E605", ops[2].loc, f"{mn} expects (rs1)")
        return _enc_r(0x2F, reg(ops[0]), 0x2, reg_name(ops[2].base, ops[2].loc), reg(ops[1]), f7)

    # CSR instructions
    if mn in _CSR_REG:
        need(3)
        csr = _parse_csr(ops[1], eval_int)
        return _enc_i(0x73, reg(ops[0]), _CSR_REG[mn], reg(ops[2]), csr)
    if mn in _CSR_IMM:
        need(3)
        csr = _parse_csr(ops[1], eval_int)
        uimm = _check_u5(eval_int(_parse_expr_op(ops[2])), ops[2].loc)
        return _enc_i(0x73, reg(ops[0]), _CSR_IMM[mn], uimm, csr)

    # CSR pseudos
    if mn == "csrr":
        need(2)
        return _enc_i(0x73, reg(ops[0]), 0x2, 0, _parse_csr(ops[1], eval_int))
    if mn == "csrw":
        need(2)
        return _enc_i(0x73, 0, 0x1, reg(ops[1]), _parse_csr(ops[0], eval_int))
    if mn == "csrs":
        need(2)
        return _enc_i(0x73, 0, 0x2, reg(ops[1]), _parse_csr(ops[0], eval_int))
    if mn == "csrc":
        need(2)
        return _enc_i(0x73, 0, 0x3, reg(ops[1]), _parse_csr(ops[0], eval_int))
    if mn == "csrwi":
        need(2)
        return _enc_i(0x73, 0, 0x5, _check_u5(eval_int(_parse_expr_op(ops[1])), ops[1].loc), _parse_csr(ops[0], eval_int))
    if mn == "csrsi":
        need(2)
        return _enc_i(0x73, 0, 0x6, _check_u5(eval_int(_parse_expr_op(ops[1])), ops[1].loc), _parse_csr(ops[0], eval_int))
    if mn == "csrci":
        need(2)
        return _enc_i(0x73, 0, 0x7, _check_u5(eval_int(_parse_expr_op(ops[1])), ops[1].loc), _parse_csr(ops[0], eval_int))

    # 1-instruction pseudos
    if mn == "nop":
        need(0)
        return _enc_i(0x13, 0, 0, 0, 0)
    if mn == "ret":
        need(0)
        return _enc_i(0x67, 0, 0, 1, 0)
    if mn == "mv":
        need(2)
        return _enc_i(0x13, reg(ops[0]), 0, reg(ops[1]), 0)
    if mn == "not":
        need(2)
        return _enc_i(0x13, reg(ops[0]), 0x4, reg(ops[1]), -1)
    if mn == "neg":
        need(2)
        return _enc_r(0x33, reg(ops[0]), 0x0, 0, reg(ops[1]), 0x20)
    if mn == "seqz":
        need(2)
        return _enc_i(0x13, reg(ops[0]), 0x3, reg(ops[1]), 1)
    if mn == "snez":
        need(2)
        return _enc_r(0x33, reg(ops[0]), 0x3, 0, reg(ops[1]), 0x00)
    if mn == "sltz":
        need(2)
        return _enc_r(0x33, reg(ops[0]), 0x2, reg(ops[1]), 0, 0x00)
    if mn == "sgtz":
        need(2)
        return _enc_r(0x33, reg(ops[0]), 0x2, 0, reg(ops[1]), 0x00)
    if mn == "j":
        need(1)
        return _enc_j(0, eval_int(_parse_expr_op(ops[0])) - pc, loc)
    if mn == "jr":
        need(1)
        return _enc_i(0x67, 0, 0, reg(ops[0]), 0)
    if mn == "beqz":
        need(2)
        return _enc_b(0x0, reg(ops[0]), 0, eval_int(_parse_expr_op(ops[1])) - pc, loc)
    if mn == "bnez":
        need(2)
        return _enc_b(0x1, reg(ops[0]), 0, eval_int(_parse_expr_op(ops[1])) - pc, loc)
    if mn == "blez":
        need(2)
        return _enc_b(0x5, 0, reg(ops[0]), eval_int(_parse_expr_op(ops[1])) - pc, loc)
    if mn == "bgez":
        need(2)
        return _enc_b(0x5, reg(ops[0]), 0, eval_int(_parse_expr_op(ops[1])) - pc, loc)
    if mn == "bltz":
        need(2)
        return _enc_b(0x4, reg(ops[0]), 0, eval_int(_parse_expr_op(ops[1])) - pc, loc)
    if mn == "bgtz":
        need(2)
        return _enc_b(0x4, 0, reg(ops[0]), eval_int(_parse_expr_op(ops[1])) - pc, loc)
    if mn == "bgt":
        need(3)
        return _enc_b(0x4, reg(ops[1]), reg(ops[0]), eval_int(_parse_expr_op(ops[2])) - pc, loc)
    if mn == "ble":
        need(3)
        return _enc_b(0x5, reg(ops[1]), reg(ops[0]), eval_int(_parse_expr_op(ops[2])) - pc, loc)
    if mn == "bgtu":
        need(3)
        return _enc_b(0x6, reg(ops[1]), reg(ops[0]), eval_int(_parse_expr_op(ops[2])) - pc, loc)
    if mn == "bleu":
        need(3)
        return _enc_b(0x7, reg(ops[1]), reg(ops[0]), eval_int(_parse_expr_op(ops[2])) - pc, loc)

    # Multi-instruction pseudos
    if mn == "li":
        need(2)
        rd = reg(ops[0])
        imm = eval_int(_parse_expr_op(ops[1]))
        if imm < -0x80000000 or imm > 0xFFFFFFFF:
            raise MidwayError("E609", ops[1].loc, f"li immediate {imm} out of 32-bit range")
        s32 = imm - 0x100000000 if imm >= 0x80000000 else imm
        hi20, lo12 = _split_hi_lo(s32)
        if expected_size == 4:
            if -2048 <= s32 <= 2047:
                return _enc_i(0x13, rd, 0, 0, s32)
            return _enc_u(0x37, rd, hi20)
        return _enc_u(0x37, rd, hi20) + _enc_i(0x13, rd, 0, rd, lo12)

    if mn == "la":
        need(2)
        rd = reg(ops[0])
        hi20, lo12 = _split_hi_lo(eval_int(_parse_expr_op(ops[1])) - pc)
        return _enc_u(0x17, rd, hi20) + _enc_i(0x13, rd, 0, rd, lo12)

    if mn == "call":
        need(1)
        hi20, lo12 = _split_hi_lo(eval_int(_parse_expr_op(ops[0])) - pc)
        return _enc_u(0x17, 1, hi20) + _enc_i(0x67, 1, 0, 1, lo12)

    if mn == "tail":
        need(1)
        hi20, lo12 = _split_hi_lo(eval_int(_parse_expr_op(ops[0])) - pc)
        return _enc_u(0x17, 6, hi20) + _enc_i(0x67, 0, 0, 6, lo12)

    # --- RV32C compressed instructions ---
    return _encode_rvc(mn, ops, pc, loc, eval_int, resolve_reg)


def _encode_rvc(
    mn: str,
    ops: tuple[Operand, ...],
    pc: int,
    loc: SourceLoc,
    eval_int: Callable[[Expr], int],
    resolve_reg: Callable[[str, SourceLoc], str | None] | None = None,
) -> bytes:
    def need(n: int) -> None:
        if len(ops) != n:
            raise MidwayError("E605", loc, f"{mn} expects {n} operand(s), got {len(ops)}")

    def reg(op: Operand) -> int:
        return _parse_reg(op, resolve_reg)

    def preg(op: Operand) -> int:
        return _parse_prime_reg(op, resolve_reg)

    def reg_name(name: str, rloc: SourceLoc) -> int:
        return _parse_reg_name(name, rloc, resolve_reg)

    if mn == "c.addi4spn":
        need(3)
        rdp = preg(ops[0])
        if reg(ops[1]) != 2:
            raise MidwayError("E605", ops[1].loc, "c.addi4spn requires sp as second operand")
        imm = eval_int(_parse_expr_op(ops[2]))
        if imm <= 0 or imm > 1020 or (imm & 3) != 0:
            raise MidwayError("E609", ops[2].loc, f"c.addi4spn imm {imm} out of range")
        # nzuimm[5:4|9:6|2|3] -> bits [12:11|10:7|6|5]
        b5_4 = (imm >> 4) & 0x3
        b9_6 = (imm >> 6) & 0xF
        b2 = (imm >> 2) & 1
        b3 = (imm >> 3) & 1
        return _w16((0b000 << 13) | (b5_4 << 11) | (b9_6 << 7) | (b2 << 6) | (b3 << 5) | (rdp << 2) | 0b00)

    if mn in ("c.lw", "c.sw"):
        need(2)
        rp = preg(ops[0])
        if not isinstance(ops[1], MemOperand):
            raise MidwayError("E605", ops[1].loc, f"{mn} expects offset(rs1')")
        base = reg_name(ops[1].base, ops[1].loc)
        if not (8 <= base <= 15):
            raise MidwayError("E605", ops[1].loc, f"{mn} requires x8-x15 base")
        basep = base - 8
        imm = eval_int(ops[1].offset) if ops[1].offset is not None else 0
        if imm < 0 or imm > 124 or (imm & 3) != 0:
            raise MidwayError("E609", ops[1].loc, f"{mn} offset {imm} out of range")
        # uimm[5:3] -> [12:10], uimm[2|6] -> [6|5]
        b5_3 = (imm >> 3) & 0x7
        b2 = (imm >> 2) & 1
        b6 = (imm >> 6) & 1
        f3 = 0b010 if mn == "c.lw" else 0b110
        return _w16((f3 << 13) | (b5_3 << 10) | (basep << 7) | (b2 << 6) | (b6 << 5) | (rp << 2) | 0b00)

    if mn == "c.nop":
        need(0)
        return _w16(0x0001)

    if mn == "c.addi":
        need(2)
        rd = reg(ops[0])
        imm = eval_int(_parse_expr_op(ops[1]))
        if rd == 0 or imm == 0 or imm < -32 or imm > 31:
            raise MidwayError("E609", loc, f"c.addi invalid rd/imm ({rd}, {imm})")
        i5 = (imm >> 5) & 1
        i4_0 = imm & 0x1F
        return _w16((0b000 << 13) | (i5 << 12) | (rd << 7) | (i4_0 << 2) | 0b01)

    if mn in ("c.jal", "c.j"):
        need(1)
        off = eval_int(_parse_expr_op(ops[0])) - pc
        if (off & 1) != 0 or off < -2048 or off > 2046:
            raise MidwayError("E608", loc, f"{mn} offset {off} out of range")
        # offset[11|4|9:8|10|6|7|3:1|5] -> bits [12:2]
        o = off & 0xFFF
        bits = (
            (((o >> 11) & 1) << 12)
            | (((o >> 4) & 1) << 11)
            | (((o >> 8) & 3) << 9)
            | (((o >> 10) & 1) << 8)
            | (((o >> 6) & 1) << 7)
            | (((o >> 7) & 1) << 6)
            | (((o >> 1) & 7) << 3)
            | (((o >> 5) & 1) << 2)
        )
        f3 = 0b001 if mn == "c.jal" else 0b101
        return _w16((f3 << 13) | bits | 0b01)

    if mn == "c.li":
        need(2)
        rd = reg(ops[0])
        imm = eval_int(_parse_expr_op(ops[1]))
        if rd == 0 or imm < -32 or imm > 31:
            raise MidwayError("E609", loc, f"c.li invalid rd/imm ({rd}, {imm})")
        return _w16((0b010 << 13) | (((imm >> 5) & 1) << 12) | (rd << 7) | ((imm & 0x1F) << 2) | 0b01)

    if mn == "c.addi16sp":
        need(2)
        if reg(ops[0]) != 2:
            raise MidwayError("E605", ops[0].loc, "c.addi16sp requires sp")
        imm = eval_int(_parse_expr_op(ops[1]))
        if imm == 0 or imm < -512 or imm > 496 or (imm & 15) != 0:
            raise MidwayError("E609", ops[1].loc, f"c.addi16sp imm {imm} out of range")
        # nzimm[9] -> 12, nzimm[4|6|8:7|5] -> [6|5|4:3|2]
        o = imm & 0x3FF
        return _w16(
            (0b011 << 13)
            | (((o >> 9) & 1) << 12)
            | (2 << 7)
            | (((o >> 4) & 1) << 6)
            | (((o >> 6) & 1) << 5)
            | (((o >> 7) & 3) << 3)
            | (((o >> 5) & 1) << 2)
            | 0b01
        )

    if mn == "c.lui":
        need(2)
        rd = reg(ops[0])
        imm = eval_int(_parse_expr_op(ops[1]))
        if rd in (0, 2):
            raise MidwayError("E605", ops[0].loc, "c.lui rd cannot be zero or sp")
        # Accept signed -32..-1 or 1..31 or 20-bit unsigned 0xFFFE0..0xFFFFF
        if 0xFFFE0 <= imm <= 0xFFFFF:
            imm -= 0x100000
        if imm == 0 or imm < -32 or imm > 31:
            raise MidwayError("E609", ops[1].loc, f"c.lui imm {imm} out of range")
        return _w16((0b011 << 13) | (((imm >> 5) & 1) << 12) | (rd << 7) | ((imm & 0x1F) << 2) | 0b01)

    if mn in ("c.srli", "c.srai"):
        need(2)
        rdp = preg(ops[0])
        shamt = eval_int(_parse_expr_op(ops[1]))
        if shamt < 1 or shamt > 31:
            raise MidwayError("E609", ops[1].loc, f"{mn} shamt {shamt} out of range 1..31")
        sub = 0b00 if mn == "c.srli" else 0b01
        return _w16((0b100 << 13) | (sub << 10) | (rdp << 7) | (shamt << 2) | 0b01)

    if mn == "c.andi":
        need(2)
        rdp = preg(ops[0])
        imm = eval_int(_parse_expr_op(ops[1]))
        if imm < -32 or imm > 31:
            raise MidwayError("E609", ops[1].loc, f"c.andi imm {imm} out of range")
        return _w16((0b100 << 13) | (((imm >> 5) & 1) << 12) | (0b10 << 10) | (rdp << 7) | ((imm & 0x1F) << 2) | 0b01)

    if mn in ("c.sub", "c.xor", "c.or", "c.and"):
        need(2)
        rdp = preg(ops[0])
        rs2p = preg(ops[1])
        f2 = {"c.sub": 0b00, "c.xor": 0b01, "c.or": 0b10, "c.and": 0b11}[mn]
        return _w16((0b100 << 13) | (0b11 << 10) | (rdp << 7) | (f2 << 5) | (rs2p << 2) | 0b01)

    if mn in ("c.beqz", "c.bnez"):
        need(2)
        rs1p = preg(ops[0])
        off = eval_int(_parse_expr_op(ops[1])) - pc
        if (off & 1) != 0 or off < -256 or off > 254:
            raise MidwayError("E608", loc, f"{mn} offset {off} out of range")
        # offset[8|4:3] -> [12|11:10], offset[7:6|2:1|5] -> [6:5|4:3|2]
        o = off & 0x1FF
        f3 = 0b110 if mn == "c.beqz" else 0b111
        return _w16(
            (f3 << 13)
            | (((o >> 8) & 1) << 12)
            | (((o >> 3) & 3) << 10)
            | (rs1p << 7)
            | (((o >> 6) & 3) << 5)
            | (((o >> 1) & 3) << 3)
            | (((o >> 5) & 1) << 2)
            | 0b01
        )

    if mn == "c.slli":
        need(2)
        rd = reg(ops[0])
        shamt = eval_int(_parse_expr_op(ops[1]))
        if rd == 0 or shamt < 1 or shamt > 31:
            raise MidwayError("E609", loc, f"c.slli invalid rd/shamt ({rd}, {shamt})")
        return _w16((0b000 << 13) | (rd << 7) | (shamt << 2) | 0b10)

    if mn == "c.lwsp":
        need(2)
        rd = reg(ops[0])
        if rd == 0:
            raise MidwayError("E605", ops[0].loc, "c.lwsp rd cannot be zero")
        if not isinstance(ops[1], MemOperand) or reg_name(ops[1].base, ops[1].loc) != 2:
            raise MidwayError("E605", ops[1].loc, "c.lwsp expects offset(sp)")
        imm = eval_int(ops[1].offset) if ops[1].offset is not None else 0
        if imm < 0 or imm > 252 or (imm & 3) != 0:
            raise MidwayError("E609", ops[1].loc, f"c.lwsp offset {imm} out of range")
        # uimm[5] -> 12, uimm[4:2|7:6] -> [6:4|3:2]
        return _w16(
            (0b010 << 13)
            | (((imm >> 5) & 1) << 12)
            | (rd << 7)
            | (((imm >> 2) & 7) << 4)
            | (((imm >> 6) & 3) << 2)
            | 0b10
        )

    if mn == "c.swsp":
        need(2)
        rs2 = reg(ops[0])
        if not isinstance(ops[1], MemOperand) or reg_name(ops[1].base, ops[1].loc) != 2:
            raise MidwayError("E605", ops[1].loc, "c.swsp expects offset(sp)")
        imm = eval_int(ops[1].offset) if ops[1].offset is not None else 0
        if imm < 0 or imm > 252 or (imm & 3) != 0:
            raise MidwayError("E609", ops[1].loc, f"c.swsp offset {imm} out of range")
        # uimm[5:2|7:6] -> [12:9|8:7]
        return _w16(
            (0b110 << 13)
            | (((imm >> 2) & 0xF) << 9)
            | (((imm >> 6) & 3) << 7)
            | (rs2 << 2)
            | 0b10
        )

    if mn == "c.jr":
        need(1)
        rs1 = reg(ops[0])
        if rs1 == 0:
            raise MidwayError("E605", ops[0].loc, "c.jr rs1 cannot be zero")
        return _w16((0b100 << 13) | (rs1 << 7) | 0b10)

    if mn == "c.jalr":
        need(1)
        rs1 = reg(ops[0])
        if rs1 == 0:
            raise MidwayError("E605", ops[0].loc, "c.jalr rs1 cannot be zero")
        return _w16((0b100 << 13) | (1 << 12) | (rs1 << 7) | 0b10)

    if mn == "c.mv":
        need(2)
        rd = reg(ops[0])
        rs2 = reg(ops[1])
        if rd == 0 or rs2 == 0:
            raise MidwayError("E605", loc, "c.mv operands cannot be zero")
        return _w16((0b100 << 13) | (rd << 7) | (rs2 << 2) | 0b10)

    if mn == "c.add":
        need(2)
        rd = reg(ops[0])
        rs2 = reg(ops[1])
        if rd == 0 or rs2 == 0:
            raise MidwayError("E605", loc, "c.add operands cannot be zero")
        return _w16((0b100 << 13) | (1 << 12) | (rd << 7) | (rs2 << 2) | 0b10)

    if mn == "c.ebreak":
        need(0)
        return _w16(0x9002)

    raise MidwayError("E604", loc, f"unhandled mnemonic {mn!r}")
