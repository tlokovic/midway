"""Midway Plus `@fn` `-O1` compact RV32IM codegen (register allocation & folding).

Keeps `-O0` (`fn_codegen.py`) completely intact as a permanent differential
oracle. Key optimizations in this module:
  - Leaf `@fn` detection: zero-frame when no stack locals/spills; params stay
    in `a0-a7`, scalar locals in free `a0-a7`/`t3-t6`, bare `ret`.
  - Non-leaf `@fn`: non-address-taken scalar locals/params pinned in `s0-s11`
    (prioritizing `s0-s1` for RV32C), saving only used `s`-regs + `ra`, using
    `sp`-relative offsets (no `fp` needed).
  - `t3-t6` expression temp register pool (spilling to `sp` only on deep
    nesting or across `FnCallExpr`).
  - Immediate ALU (`addi`/`andi`/`ori`/`xori`/`slli`/`srli`/`srai`), struct/
    array offset (`off(reg)`), compare-branch (`beq`/`bne`/`blt`/`bge`), and
    in-place register compound-assignment folding.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from midway_core.errors import MidwayError, SourceLoc
from midway_core.parser import PathExpr
from midway_core.pretty import escape_bytes

from .ast_nodes import NamedTypeExpr
from .fn_codegen import _FnLowererO0, _LocalConst, _LocalStatic, _PoolStatic
from .fn_parser import (
    FnAssignStmt,
    FnBinaryExpr,
    FnBlockStmt,
    FnBoolLit,
    FnBreakStmt,
    FnCallExpr,
    FnContinueStmt,
    FnConvertExpr,
    FnExpr,
    FnExprStmt,
    FnFieldExpr,
    FnForStmt,
    FnIfStmt,
    FnIndexExpr,
    FnIntLit,
    FnLetStmt,
    FnLocalConstStmt,
    FnLocalStaticStmt,
    FnLoopStmt,
    FnMatchStmt,
    FnNewExpr,
    FnNullLit,
    FnParser,
    FnPathExpr,
    FnReturnStmt,
    FnSizeofExpr,
    FnStmtNode,
    FnStrLit,
    FnStructLitExpr,
    FnUnaryExpr,
    FnWhileStmt,
    tokenize_fn,
)
from .types import (
    MType,
    TArray,
    TFn,
    TPrim,
    TPtr,
    TStruct,
    align_up,
    int_range,
    is_assignable,
    is_ptr_eq_compatible,
)

if TYPE_CHECKING:
    from .compiler import FnSym, PlusCompiler

_CALLEE_SAVED_POOL = ("s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7", "s8", "s9", "s10", "s11")
_TEMP_POOL = ("t3", "t4", "t5", "t6")
_RVC_PRIME = frozenset({"s0", "s1", "a0", "a1", "a2", "a3", "a4", "a5"})


def _est_insn_max_bytes(text: str) -> int:
    s = text.strip()
    if not s or s.endswith(":"):
        return 0
    op = s.split(None, 1)[0]
    if op in ("li", "la", "call", "tail"):
        return 8
    return 4


def _peephole(insns: list[tuple[SourceLoc | None, str]]) -> list[tuple[SourceLoc | None, str]]:
    """2-instruction peephole optimizer on lowered Midway Core RV32IM instructions."""
    import re

    out = list(insns)
    changed = True
    while changed:
        changed = False
        nxt: list[tuple[SourceLoc | None, str]] = []
        i = 0
        n = len(out)
        while i < n:
            loc, s = out[i]
            t = s.strip()

            # Single-instruction cleanups
            m_mv = re.fullmatch(r"mv\s+(\w+),\s*(\w+)", t)
            if m_mv and m_mv.group(1) == m_mv.group(2):
                changed = True
                i += 1
                continue
            m_addi0 = re.fullmatch(r"addi\s+(\w+),\s*(\w+),\s*0", t)
            if m_addi0 and m_addi0.group(1) == m_addi0.group(2):
                changed = True
                i += 1
                continue
            m_bne0 = re.fullmatch(r"bne\s+(\w+),\s*zero,\s*(\w+)", t)
            if m_bne0:
                nxt.append((loc, f"bnez {m_bne0.group(1)}, {m_bne0.group(2)}"))
                changed = True
                i += 1
                continue
            m_beq0 = re.fullmatch(r"beq\s+(\w+),\s*zero,\s*(\w+)", t)
            if m_beq0:
                nxt.append((loc, f"beqz {m_beq0.group(1)}, {m_beq0.group(2)}"))
                changed = True
                i += 1
                continue

            if i + 1 < n:
                loc2, s2 = out[i + 1]
                t2 = s2.strip()

                # 1. `j L` followed immediately by `L:`
                m_j = re.fullmatch(r"j\s+(\w+)", t)
                if m_j and t2 == f"{m_j.group(1)}:":
                    changed = True
                    i += 1
                    continue

                # 2. `mv a, b` followed by `mv b, a` -> drop second
                m_mv2 = re.fullmatch(r"mv\s+(\w+),\s*(\w+)", t2)
                if m_mv and m_mv2 and m_mv.group(1) == m_mv2.group(2) and m_mv.group(2) == m_mv2.group(1):
                    nxt.append((loc, s))
                    changed = True
                    i += 2
                    continue

                # 3. `sw r, off(base)` followed by `lw r, off(base)` -> drop lw
                m_sw = re.fullmatch(r"sw\s+(\w+),\s*(-?\d+\(\w+\))", t)
                m_lw = re.fullmatch(r"lw\s+(\w+),\s*(-?\d+\(\w+\))", t2)
                if m_sw and m_lw and m_sw.group(1) == m_lw.group(1) and m_sw.group(2) == m_lw.group(2):
                    nxt.append((loc, s))
                    changed = True
                    i += 2
                    continue

                # 4. `lbu r, ...` followed by `andi r, r, 255` -> drop redundant mask
                m_lbu = re.fullmatch(r"lbu\s+(\w+),.*", t)
                m_mask8 = re.fullmatch(r"andi\s+(\w+),\s*(\w+),\s*255", t2)
                if m_lbu and m_mask8 and m_lbu.group(1) == m_mask8.group(1) == m_mask8.group(2):
                    nxt.append((loc, s))
                    changed = True
                    i += 2
                    continue

                # 5. `li t0, IMM` followed by `mv dst, t0` (when next insn doesn't read t0)
                m_li = re.fullmatch(r"li\s+t0,\s*(-?\d+)", t)
                if m_li and m_mv2 and m_mv2.group(2) == "t0" and m_mv2.group(1) != "t0":
                    if _t0_dead_at(out, i + 2):
                        nxt.append((loc, f"li {m_mv2.group(1)}, {m_li.group(1)}"))
                        changed = True
                        i += 2
                        continue

                # 6. `mv t0, src` followed by `mv dst, t0` (when t0 is dead after)
                if m_mv and m_mv.group(1) == "t0" and m_mv2 and m_mv2.group(2) == "t0" and m_mv2.group(1) != "t0":
                    if _t0_dead_at(out, i + 2):
                        nxt.append((loc, f"mv {m_mv2.group(1)}, {m_mv.group(2)}"))
                        changed = True
                        i += 2
                        continue

            nxt.append((loc, s))
            i += 1
        out = nxt
    return out


def _t0_dead_at(insns: list[tuple[SourceLoc | None, str]], idx: int) -> bool:
    """Conservative check that `t0` is definitely overwritten or unused starting at `idx`."""
    if idx >= len(insns):
        return True
    t = insns[idx][1].strip()
    if t.endswith(":") or t.startswith(("j ", "ret", "call ", "lw t0,", "lbu t0,", "lb t0,", "lhu t0,", "lh t0,", "li t0,", "la t0,", "mv t0,", "addi sp,")):
        return True
    return False


def _compress_rvc(insns: list[tuple[SourceLoc | None, str]]) -> list[tuple[SourceLoc | None, str]]:
    """Direct RV32C (`c.*`) compression pass for `@fn` instructions (when not inside `@norvc`)."""
    import re

    # Precompute conservative byte offsets for intra-function labels
    offsets: list[int] = []
    label_off: dict[str, int] = {}
    cur = 0
    for _, s in insns:
        offsets.append(cur)
        st = s.strip()
        if st.endswith(":"):
            label_off[st[:-1]] = cur
        cur += _est_insn_max_bytes(st)

    out: list[tuple[SourceLoc | None, str]] = []
    for idx, (loc, s) in enumerate(insns):
        t = s.strip()
        c = _try_compress_one(t, offsets[idx], label_off, re)
        out.append((loc, c if c is not None else s))
    return out


def _try_compress_one(t: str, cur_off: int, label_off: dict[str, int], re: Any) -> str | None:
    if t == "ret":
        return "c.jr ra"

    m = re.fullmatch(r"mv\s+(\w+),\s*(\w+)", t)
    if m and m.group(1) != "zero" and m.group(2) != "zero":
        return f"c.mv {m.group(1)}, {m.group(2)}"

    m = re.fullmatch(r"li\s+(\w+),\s*(-?\d+)", t)
    if m and m.group(1) != "zero":
        imm = int(m.group(2))
        if -32 <= imm <= 31:
            return f"c.li {m.group(1)}, {imm}"

    m = re.fullmatch(r"addi\s+(\w+),\s*(\w+),\s*(-?\d+)", t)
    if m:
        rd, rs1, imm = m.group(1), m.group(2), int(m.group(3))
        if rd == "sp" and rs1 == "sp" and imm != 0 and (imm % 16) == 0 and -512 <= imm <= 496:
            return f"c.addi16sp sp, {imm}"
        if rd == rs1 and rd != "zero" and imm != 0 and -32 <= imm <= 31:
            return f"c.addi {rd}, {imm}"
        if rs1 == "sp" and rd in _RVC_PRIME and (imm % 4) == 0 and 4 <= imm <= 1020:
            return f"c.addi4spn {rd}, sp, {imm}"

    m = re.fullmatch(r"add\s+(\w+),\s*(\w+),\s*(\w+)", t)
    if m:
        rd, rs1, rs2 = m.group(1), m.group(2), m.group(3)
        if rd != "zero" and rd == rs1 and rs2 != "zero":
            return f"c.add {rd}, {rs2}"
        if rd != "zero" and rd == rs2 and rs1 != "zero":
            return f"c.add {rd}, {rs1}"

    m = re.fullmatch(r"(sub|and|or|xor)\s+(\w+),\s*(\w+),\s*(\w+)", t)
    if m:
        op, rd, rs1, rs2 = m.group(1), m.group(2), m.group(3), m.group(4)
        if rd in _RVC_PRIME and rd == rs1 and rs2 in _RVC_PRIME:
            return f"c.{op} {rd}, {rs2}"
        if op != "sub" and rd in _RVC_PRIME and rd == rs2 and rs1 in _RVC_PRIME:
            return f"c.{op} {rd}, {rs1}"

    m = re.fullmatch(r"andi\s+(\w+),\s*(\w+),\s*(-?\d+)", t)
    if m and m.group(1) == m.group(2) and m.group(1) in _RVC_PRIME:
        imm = int(m.group(3))
        if -32 <= imm <= 31:
            return f"c.andi {m.group(1)}, {imm}"

    m = re.fullmatch(r"slli\s+(\w+),\s*(\w+),\s*(\d+)", t)
    if m and m.group(1) == m.group(2) and m.group(1) != "zero":
        sh = int(m.group(3))
        if 1 <= sh <= 31:
            return f"c.slli {m.group(1)}, {sh}"

    m = re.fullmatch(r"(srli|srai)\s+(\w+),\s*(\w+),\s*(\d+)", t)
    if m and m.group(2) == m.group(3) and m.group(2) in _RVC_PRIME:
        sh = int(m.group(4))
        if 1 <= sh <= 31:
            return f"c.{m.group(1)} {m.group(2)}, {sh}"

    m = re.fullmatch(r"lw\s+(\w+),\s*(\d+)\((\w+)\)", t)
    if m:
        rd, off, base = m.group(1), int(m.group(2)), m.group(3)
        if base == "sp" and rd != "zero" and (off % 4) == 0 and 0 <= off <= 252:
            return f"c.lwsp {rd}, {off}(sp)"
        if rd in _RVC_PRIME and base in _RVC_PRIME and (off % 4) == 0 and 0 <= off <= 124:
            return f"c.lw {rd}, {off}({base})"

    m = re.fullmatch(r"sw\s+(\w+),\s*(\d+)\((\w+)\)", t)
    if m:
        rs2, off, base = m.group(1), int(m.group(2)), m.group(3)
        if base == "sp" and (off % 4) == 0 and 0 <= off <= 252:
            return f"c.swsp {rs2}, {off}(sp)"
        if rs2 in _RVC_PRIME and base in _RVC_PRIME and (off % 4) == 0 and 0 <= off <= 124:
            return f"c.sw {rs2}, {off}({base})"

    m = re.fullmatch(r"jalr\s+ra,\s*(\w+),\s*0", t)
    if m and m.group(1) != "zero":
        return f"c.jalr {m.group(1)}"

    m = re.fullmatch(r"jr\s+(\w+)", t)
    if m and m.group(1) != "zero":
        return f"c.jr {m.group(1)}"

    m = re.fullmatch(r"(beqz|bnez)\s+(\w+),\s*(\w+)", t)
    if m and m.group(2) in _RVC_PRIME and m.group(3) in label_off:
        if abs(label_off[m.group(3)] - cur_off) <= 240:
            return f"c.{m.group(1)} {m.group(2)}, {m.group(3)}"

    m = re.fullmatch(r"j\s+(\w+)", t)
    if m and m.group(1) in label_off:
        if abs(label_off[m.group(1)] - cur_off) <= 2000:
            return f"c.j {m.group(1)}"

    return None


def emit_save_restore_stubs(
    stub_counts: set[int], pad: str, add_line: Any, compress: bool = True
) -> None:
    """Emit shared `-msave-restore` prologue/epilogue stubs for a layout scope."""
    for k in sorted(stub_counts):
        # k = number of s-regs (s0..s{k-1}) + ra
        save_regs = ["ra", *[f"s{i}" for i in range(k)]]
        frame_sz = align_up(4 * len(save_regs), 16)
        add_line(f"{pad}@align 4")
        add_line(f"{pad}__mw_save_s{k}:")
        save_insns: list[tuple[SourceLoc | None, str]] = [
            (None, f"addi sp, sp, -{frame_sz}"),
            *[(None, f"sw {r}, {frame_sz - 4 * (i + 1)}(sp)") for i, r in enumerate(save_regs)],
            (None, "jr t0"),
        ]
        if compress:
            save_insns = _compress_rvc(save_insns)
        for _, insn in save_insns:
            add_line(f"{pad}  {insn}")

        add_line(f"{pad}__mw_restore_s{k}:")
        rest_insns: list[tuple[SourceLoc | None, str]] = [
            *[(None, f"lw {r}, {frame_sz - 4 * (i + 1)}(sp)") for i, r in enumerate(save_regs)],
            (None, f"addi sp, sp, {frame_sz}"),
            (None, "ret"),
        ]
        if compress:
            rest_insns = _compress_rvc(rest_insns)
        for _, insn in rest_insns:
            add_line(f"{pad}  {insn}")


@dataclass
class _O1Var:
    name: str
    ty: MType
    reg: str | None       # pinned register (scalar only), or None if on stack
    sp_offset: int | None  # non-negative offset from sp if on stack
    loc: SourceLoc


def lower_fn_o1(
    compiler: PlusCompiler,
    sym: FnSym,
    pad: str,
    multi: bool,
    add_line: Any,
    emit_line_tag: Any,
    *,
    in_norvc: bool = False,
    opt_ctx: Any = None,
) -> None:
    """Parse, type-check, and lower a single `@fn` at `--opt size` to Midway Core."""
    tokens = tokenize_fn(sym.stmt.body_text, sym.stmt.body_loc)
    body = FnParser(tokens).parse_body()
    lowerer = _FnLowererO1(compiler, sym, multi, in_norvc=in_norvc, opt_ctx=opt_ctx)
    lowerer.compile_o1(body, pad, add_line, emit_line_tag)


def _prescan_body(body: FnBlockStmt) -> tuple[bool, set[str]]:
    """Scan `@fn` AST for `has_call` and set of variable names with `&name`."""
    has_call = False
    addr_taken: set[str] = set()

    def visit_expr(e: FnExpr | None) -> None:
        nonlocal has_call
        if e is None:
            return
        if isinstance(e, FnCallExpr):
            has_call = True
            visit_expr(e.callee)
            for a in e.args:
                visit_expr(a)
        elif isinstance(e, FnUnaryExpr):
            if e.op == "&" and isinstance(e.operand, FnPathExpr):
                if not e.operand.rooted and len(e.operand.parts) == 1:
                    addr_taken.add(e.operand.parts[0])
            visit_expr(e.operand)
        elif isinstance(e, FnBinaryExpr):
            visit_expr(e.left)
            visit_expr(e.right)
        elif isinstance(e, FnIndexExpr):
            visit_expr(e.base)
            visit_expr(e.index)
        elif isinstance(e, FnFieldExpr):
            visit_expr(e.base)
        elif isinstance(e, FnConvertExpr):
            visit_expr(e.operand)
        elif isinstance(e, FnNewExpr):
            has_call = True
            visit_expr(e.count)
        elif isinstance(e, FnStructLitExpr):
            for f in e.fields:
                visit_expr(f.value)

    def visit_stmt(s: FnStmtNode | None) -> None:
        if s is None:
            return
        if isinstance(s, FnBlockStmt):
            for sub in s.stmts:
                visit_stmt(sub)
        elif isinstance(s, FnLetStmt):
            visit_expr(s.init)
        elif isinstance(s, FnLocalStaticStmt):
            visit_expr(s.init)
        elif isinstance(s, FnIfStmt):
            visit_expr(s.cond)
            visit_stmt(s.then_blk)
            visit_stmt(s.else_stmt)
        elif isinstance(s, FnWhileStmt):
            visit_expr(s.cond)
            visit_stmt(s.body)
        elif isinstance(s, FnLoopStmt):
            visit_stmt(s.body)
        elif isinstance(s, FnForStmt):
            visit_stmt(s.init)
            visit_expr(s.cond)
            visit_stmt(s.step)
            visit_stmt(s.body)
        elif isinstance(s, FnMatchStmt):
            visit_expr(s.scrutinee)
            for arm in s.arms:
                visit_stmt(arm.body)
        elif isinstance(s, FnReturnStmt):
            visit_expr(s.value)
        elif isinstance(s, FnAssignStmt):
            visit_expr(s.lhs)
            visit_expr(s.rhs)
        elif isinstance(s, FnExprStmt):
            visit_expr(s.expr)

    visit_stmt(body)
    return has_call, addr_taken


def _contains_call(e: FnExpr | None) -> bool:
    if e is None:
        return False
    if isinstance(e, (FnCallExpr, FnNewExpr)):
        return True
    if isinstance(e, FnUnaryExpr):
        return _contains_call(e.operand)
    if isinstance(e, FnBinaryExpr):
        return _contains_call(e.left) or _contains_call(e.right)
    if isinstance(e, FnIndexExpr):
        return _contains_call(e.base) or _contains_call(e.index)
    if isinstance(e, FnFieldExpr):
        return _contains_call(e.base)
    if isinstance(e, FnConvertExpr):
        return _contains_call(e.operand)
    if isinstance(e, FnStructLitExpr):
        return any(_contains_call(f.value) for f in e.fields)
    return False


def _is_scalar(ty: MType) -> bool:
    return not isinstance(ty, (TStruct, TArray))


class _FnLowererO1(_FnLowererO0):
    def __init__(
        self,
        compiler: PlusCompiler,
        sym: FnSym,
        multi: bool,
        *,
        in_norvc: bool = False,
        opt_ctx: Any = None,
    ) -> None:
        super().__init__(compiler, sym, multi)
        self.in_norvc: bool = in_norvc
        self.opt_ctx: Any = opt_ctx
        self.is_leaf: bool = True
        self.addr_taken: set[str] = set()

        # Stack grows UPWARD from 0(sp) for locals/spills; saved ra/s-regs at top
        self.next_sp_off: int = 0
        self.free_stack_temps: list[int] = []
        self.active_stack_temps: list[int] = []

        # Register pools
        self.free_var_regs: list[str] = []
        self.used_s_regs: list[str] = []
        self.free_expr_regs: list[str] = []
        self.scope_pinned_regs: list[list[str]] = [[]]

    # --- Stack & Register Allocation ---

    def _alloc_sp_slot(self, size: int, align: int) -> int:
        off = align_up(self.next_sp_off, align)
        self.next_sp_off = off + size
        return off

    def _alloc_var_reg(self) -> str | None:
        if not self.free_var_regs:
            return None
        r = self.free_var_regs.pop(0)
        if r.startswith("s") and r not in self.used_s_regs:
            self.used_s_regs.append(r)
        if r in self.free_expr_regs:
            self.free_expr_regs.remove(r)
        self.scope_pinned_regs[-1].append(r)
        return r

    def _release_scope_regs(self) -> None:
        regs = self.scope_pinned_regs.pop()
        for r in reversed(regs):
            if r.startswith("s"):
                self.free_var_regs.insert(0, r)
            elif r in _TEMP_POOL:
                self.free_var_regs.append(r)
                if r not in self.free_expr_regs:
                    self.free_expr_regs.append(r)

    def _alloc_expr_save(self, across_call: bool) -> tuple[str | None, int | None]:
        """Save slot for an expression temp: prefers `t3-t6` when not across a call."""
        if not across_call and self.free_expr_regs:
            return self.free_expr_regs.pop(0), None
        if self.free_stack_temps:
            off = self.free_stack_temps.pop()
        else:
            off = self._alloc_sp_slot(4, 4)
        self.active_stack_temps.append(off)
        return None, off

    def _free_expr_save(self, reg: str | None, sp_off: int | None) -> None:
        if reg is not None:
            self.free_expr_regs.insert(0, reg)
        else:
            assert sp_off is not None
            assert self.active_stack_temps and self.active_stack_temps[-1] == sp_off
            self.active_stack_temps.pop()
            self.free_stack_temps.append(sp_off)

    def _emit_sp_addr(self, reg: str, sp_off: int) -> None:
        if sp_off == 0:
            self._emit(f"mv {reg}, sp")
        elif sp_off <= 2047:
            self._emit(f"addi {reg}, sp, {sp_off}")
        else:
            self._emit(f"li {reg}, {sp_off}")
            self._emit(f"add {reg}, sp, {reg}")

    def _emit_load_sp(self, reg: str, sp_off: int, ty: MType) -> None:
        op = self._load_op(ty)
        if sp_off <= 2047:
            self._emit(f"{op} {reg}, {sp_off}(sp)")
        else:
            self._emit_sp_addr("t2", sp_off)
            self._emit(f"{op} {reg}, 0(t2)")

    def _emit_store_sp(self, reg: str, sp_off: int, ty: MType) -> None:
        op = self._store_op(ty)
        if sp_off <= 2047:
            self._emit(f"{op} {reg}, {sp_off}(sp)")
        else:
            self._emit_sp_addr("t2", sp_off)
            self._emit(f"{op} {reg}, 0(t2)")

    def _emit_load_fp(self, reg: str, fp_off: int, ty: MType) -> None:
        # Redirect inherited O0 helpers (match, etc.) to sp-relative slots
        self._emit_load_sp(reg, fp_off, ty)

    def _emit_store_fp(self, reg: str, fp_off: int, ty: MType) -> None:
        self._emit_store_sp(reg, fp_off, ty)

    def _alloc_temp(self) -> int:
        if self.free_stack_temps:
            off = self.free_stack_temps.pop()
        else:
            off = self._alloc_sp_slot(4, 4)
        self.active_stack_temps.append(off)
        return off

    def _free_temp(self, off: int) -> None:
        assert self.active_stack_temps and self.active_stack_temps[-1] == off
        self.active_stack_temps.pop()
        self.free_stack_temps.append(off)

    # --- Top-Level -O1 Compilation ---

    def compile_o1(self, body: FnBlockStmt, pad: str, add_line: Any, emit_line_tag: Any) -> None:
        has_call, self.addr_taken = _prescan_body(body)
        self.is_leaf = not has_call

        nparams = len(self.sym.stmt.params)
        if self.is_leaf:
            # Params stay in a0..a{n-1}; free scalar local regs = a{n}..a7 + t3..t6
            self.free_var_regs = [f"a{i}" for i in range(nparams, 8)] + list(_TEMP_POOL)
            self.free_expr_regs = list(_TEMP_POOL)
        else:
            self.free_var_regs = list(_CALLEE_SAVED_POOL)
            self.free_expr_regs = list(_TEMP_POOL)

        # Bind parameters
        for idx, (param, pty) in enumerate(zip(self.sym.stmt.params, self.fn_type.params)):
            can_pin = _is_scalar(pty) and (param.name not in self.addr_taken)
            if self.is_leaf and can_pin:
                var = _O1Var(param.name, pty, f"a{idx}", None, param.loc)
            elif (not self.is_leaf) and can_pin:
                r = self._alloc_var_reg()
                if r is not None:
                    var = _O1Var(param.name, pty, r, None, param.loc)
                    self._emit(f"mv {r}, a{idx}")
                else:
                    off = self._alloc_sp_slot(pty.size, pty.align)
                    var = _O1Var(param.name, pty, None, off, param.loc)
                    self._emit_store_sp(f"a{idx}", off, pty)
            else:
                off = self._alloc_sp_slot(pty.size, pty.align)
                var = _O1Var(param.name, pty, None, off, param.loc)
                self._emit_store_sp(f"a{idx}", off, pty)
            self._bind_local(param.name, var, param.loc)  # type: ignore[arg-type]

        # Lower body statements
        for st in body.stmts:
            self._gen_stmt(st)

        # Definite return check
        if self.fn_type.ret is not None and not self._definitely_returns(body):
            raise MidwayError(
                "E803", self.sym.loc, f"missing definite return in non-void @fn {self.sym.name!r}"
            )

        # Strip trailing `j __epilogue` right before epilogue label
        if self.insns and self.insns[-1][1] == f"j {self.epilogue_lbl}":
            self.insns.pop()

        # Run 2-instruction peephole pass on body
        self.insns = _peephole(self.insns)
        if self.insns and self.insns[-1][1] == f"j {self.epilogue_lbl}":
            self.insns.pop()

        # Compute final frame size and check whether shared save/restore stubs apply
        save_regs: list[str] = []
        if not self.is_leaf:
            save_regs.append("ra")
        save_regs.extend(self.used_s_regs)

        use_stub = False
        stub_k = len(self.used_s_regs)
        if (
            not self.is_leaf
            and not self.in_norvc
            and self.opt_ctx is not None
            and self.opt_ctx.fn_count >= 2
            and stub_k >= 3
            and self.used_s_regs == [f"s{i}" for i in range(stub_k)]
        ):
            use_stub = True
            self.opt_ctx.used_stubs.add(stub_k)

        if use_stub:
            local_frame = align_up(self.next_sp_off, 16) if self.next_sp_off > 0 else 0
            frame_size = local_frame
        elif self.next_sp_off == 0 and not save_regs:
            frame_size = 0
        else:
            raw_sz = align_up(self.next_sp_off, 4) + 4 * len(save_regs)
            frame_size = align_up(raw_sz, 16)

        # Build complete function instruction stream (prologue + body + epilogue)
        full_insns: list[tuple[SourceLoc | None, str]] = []
        if use_stub:
            full_insns.append((None, f"jal t0, __mw_save_s{stub_k}"))
            if frame_size > 0:
                if frame_size <= 2048:
                    full_insns.append((None, f"addi sp, sp, -{frame_size}"))
                else:
                    full_insns.append((None, f"li t6, -{frame_size}"))
                    full_insns.append((None, "add sp, sp, t6"))
        elif frame_size > 0:
            if frame_size <= 2048:
                full_insns.append((None, f"addi sp, sp, -{frame_size}"))
            else:
                full_insns.append((None, f"li t6, -{frame_size}"))
                full_insns.append((None, "add sp, sp, t6"))
            for idx, r in enumerate(save_regs):
                sp_off = frame_size - 4 * (idx + 1)
                if sp_off <= 2047:
                    full_insns.append((None, f"sw {r}, {sp_off}(sp)"))
                else:
                    full_insns.append((None, f"li t6, {sp_off}"))
                    full_insns.append((None, "add t6, sp, t6"))
                    full_insns.append((None, f"sw {r}, 0(t6)"))

        uses_epilogue = any(self.epilogue_lbl in text for _, text in self.insns)
        full_insns.extend(self.insns)

        if uses_epilogue:
            full_insns.append((None, f"{self.epilogue_lbl}:"))

        if use_stub:
            if frame_size > 0:
                if frame_size <= 2047:
                    full_insns.append((None, f"addi sp, sp, {frame_size}"))
                else:
                    full_insns.append((None, f"li t6, {frame_size}"))
                    full_insns.append((None, "add sp, sp, t6"))
            full_insns.append((None, f"j __mw_restore_s{stub_k}"))
        else:
            if frame_size > 0:
                for idx, r in enumerate(save_regs):
                    sp_off = frame_size - 4 * (idx + 1)
                    if sp_off <= 2047:
                        full_insns.append((None, f"lw {r}, {sp_off}(sp)"))
                    else:
                        full_insns.append((None, f"li t6, {sp_off}"))
                        full_insns.append((None, "add t6, sp, t6"))
                        full_insns.append((None, f"lw {r}, 0(t6)"))
                if frame_size <= 2047:
                    full_insns.append((None, f"addi sp, sp, {frame_size}"))
                else:
                    full_insns.append((None, f"li t6, {frame_size}"))
                    full_insns.append((None, "add sp, sp, t6"))
            full_insns.append((None, "ret"))

        # Run peephole once more on full stream, then RV32C compress (unless inside @norvc)
        full_insns = _peephole(full_insns)
        if not self.in_norvc:
            full_insns = _compress_rvc(full_insns)

        # Emit lowered Midway Core function block
        emit_line_tag(self.sym.loc, pad, pin=True)
        add_line(f"{pad}@align 4")
        add_line(f"{pad}{self.sym.name}:")
        add_line(f"{pad}{{")
        ipad = pad + "  "

        for loc, text in full_insns:
            if loc is not None:
                emit_line_tag(loc, ipad, pin=True)
            add_line(f"{ipad}{text}")

        # Tail pool: local statics
        for ps in self.pool_statics:
            emit_line_tag(ps.loc, ipad, pin=True)
            if ps.ty.align > 1:
                add_line(f"{ipad}@align {ps.ty.align}")
            add_line(f"{ipad}{ps.label}:")
            self._emit_pool_static_data(ps.ty, ps.init, ps.loc, ipad, add_line)

        # Tail pool: per-function strings (only when no per-scope dedup pool is active)
        for slbl, raw in self.pool_strings:
            add_line(f"{ipad}{slbl}:")
            add_line(f"{ipad}@text {escape_bytes(raw + b'\x00')}")

        add_line(f"{pad}}}")

    # --- Statements with Register Pinning & Branch Folding ---

    def _gen_stmt(self, st: FnStmtNode) -> None:
        if isinstance(st, FnBlockStmt):
            self.scopes.append({})
            self.scope_pinned_regs.append([])
            for sub in st.stmts:
                self._gen_stmt(sub)
            self.scopes.pop()
            self._release_scope_regs()
            return

        if isinstance(st, FnIfStmt):
            else_lbl = self._new_label("else")
            end_lbl = self._new_label("endif")
            self._gen_branch_if_false(st.cond, else_lbl)
            self._gen_stmt(st.then_blk)
            if st.else_stmt is not None:
                self._emit(f"j {end_lbl}")
            self._emit(f"{else_lbl}:")
            if st.else_stmt is not None:
                self._gen_stmt(st.else_stmt)
                self._emit(f"{end_lbl}:")
            return

        if isinstance(st, FnWhileStmt):
            top_lbl = self._new_label("while")
            end_lbl = self._new_label("endwhile")
            self._emit(f"{top_lbl}:", st.loc)
            self._gen_branch_if_false(st.cond, end_lbl)
            self.loop_stack.append((end_lbl, top_lbl))
            self._gen_stmt(st.body)
            self.loop_stack.pop()
            self._emit(f"j {top_lbl}")
            self._emit(f"{end_lbl}:")
            return

        if isinstance(st, FnForStmt):
            self.scopes.append({})
            self.scope_pinned_regs.append([])
            if st.init is not None:
                self._gen_stmt(st.init)
            top_lbl = self._new_label("for")
            step_lbl = self._new_label("for_step")
            end_lbl = self._new_label("endfor")
            self._emit(f"{top_lbl}:", st.loc)
            if st.cond is not None:
                self._gen_branch_if_false(st.cond, end_lbl)
            self.loop_stack.append((end_lbl, step_lbl))
            self._gen_stmt(st.body)
            self.loop_stack.pop()
            self._emit(f"{step_lbl}:")
            if st.step is not None:
                self._gen_stmt(st.step)
            self._emit(f"j {top_lbl}")
            self._emit(f"{end_lbl}:")
            self.scopes.pop()
            self._release_scope_regs()
            return

        if isinstance(st, FnReturnStmt):
            if self.fn_type.ret is None:
                if st.value is not None:
                    raise MidwayError("E803", st.loc, "void function cannot return a value")
                self._emit(f"j {self.epilogue_lbl}", st.loc)
                return
            if st.value is None:
                raise MidwayError("E803", st.loc, "non-void function must return a value")
            # Direct move if returning a register-pinned local
            if isinstance(st.value, FnPathExpr) and not st.value.rooted and len(st.value.parts) == 1:
                loc_sym = self._lookup_local(st.value.parts[0])
                if isinstance(loc_sym, _O1Var) and loc_sym.reg is not None:
                    if not is_assignable(loc_sym.ty, self.fn_type.ret):
                        raise MidwayError(
                            "E803", st.loc, f"return type mismatch: expected {self.fn_type.ret}, got {loc_sym.ty}"
                        )
                    if loc_sym.reg != "a0":
                        self._emit(f"mv a0, {loc_sym.reg}", st.loc)
                    self._emit(f"j {self.epilogue_lbl}")
                    return
            rty = self._gen_expr(st.value, self.fn_type.ret)
            if not is_assignable(rty, self.fn_type.ret):
                raise MidwayError("E803", st.loc, f"return type mismatch: expected {self.fn_type.ret}, got {rty}")
            self._emit("mv a0, t0", st.loc)
            self._emit(f"j {self.epilogue_lbl}")
            return

        super()._gen_stmt(st)

    def _gen_let(self, st: FnLetStmt) -> None:
        if st.type_expr is None:
            if st.init is None:
                raise MidwayError("E811", st.loc, "let without initializer requires type annotation")
            if isinstance(st.init, FnStructLitExpr):
                ty = self.compiler._resolve_type_expr(
                    NamedTypeExpr(st.init.type_path, st.init.loc),
                    self.env,
                    allow_void=False,
                    require_complete=True,
                )
                if not isinstance(ty, TStruct):
                    raise MidwayError("E708", st.init.loc, f"{ty} is not a struct")
                off = self._alloc_sp_slot(ty.size, ty.align)
                self._bind_local(st.name, _O1Var(st.name, ty, None, off, st.loc), st.loc)  # type: ignore[arg-type]
                self._gen_struct_lit_into_slot(ty, st.init, off)
                return
            if self._is_untyped_int_expr(st.init) or isinstance(st.init, FnNullLit):
                raise MidwayError("E811", st.loc, "let with untyped initializer requires type annotation")
            rty = self._gen_expr(st.init, None)
            if isinstance(rty, TStruct):
                raise MidwayError("E707", st.loc, "struct cannot be copied by value")
            var = self._alloc_o1_var(st.name, rty, st.loc)
            self._bind_local(st.name, var, st.loc)  # type: ignore[arg-type]
            self._store_to_var(var, "t0", st.loc)
            return

        ty = self._resolve_type(st.type_expr)
        var = self._alloc_o1_var(st.name, ty, st.loc)
        self._bind_local(st.name, var, st.loc)  # type: ignore[arg-type]

        if st.init is None:
            return
        if isinstance(ty, TStruct):
            if not isinstance(st.init, FnStructLitExpr):
                raise MidwayError("E707", st.loc, "struct must be initialized with a struct literal")
            assert var.sp_offset is not None
            self._gen_struct_lit_into_slot(ty, st.init, var.sp_offset)
            return
        if isinstance(ty, TArray):
            raise MidwayError("E702", st.loc, "array initialization not supported in let")

        # Fast-path constant init directly into pinned register
        if var.reg is not None and self._is_untyped_int_expr(st.init) and isinstance(ty, TPrim) and ty.is_int:
            cval = self._try_eval_const(st.init)
            if cval is not None:
                lo, hi = int_range(ty)
                if cval < lo or cval > hi:
                    raise MidwayError("E609", st.init.loc, f"{cval} out of range for {ty}")
                self._emit(f"li {var.reg}, {cval}", st.loc)
                return

        rty = self._gen_expr(st.init, ty)
        if not is_assignable(rty, ty):
            raise MidwayError("E702", st.loc, f"type mismatch in let: expected {ty}, got {rty}")
        self._store_to_var(var, "t0", st.loc)

    def _alloc_o1_var(self, name: str, ty: MType, loc: SourceLoc) -> _O1Var:
        if _is_scalar(ty) and name not in self.addr_taken:
            r = self._alloc_var_reg()
            if r is not None:
                return _O1Var(name, ty, r, None, loc)
        off = self._alloc_sp_slot(ty.size, ty.align)
        return _O1Var(name, ty, None, off, loc)

    def _store_to_var(self, var: _O1Var, src_reg: str, loc: SourceLoc) -> None:
        if var.reg is not None:
            if var.reg != src_reg:
                self._emit(f"mv {var.reg}, {src_reg}", loc)
        else:
            assert var.sp_offset is not None
            self._emit_store_sp(src_reg, var.sp_offset, var.ty)

    # --- Assignment & Offset Folding ---

    def _try_pinned_var(self, expr: FnExpr) -> _O1Var | None:
        if isinstance(expr, FnPathExpr) and not expr.rooted and len(expr.parts) == 1:
            sym = self._lookup_local(expr.parts[0])
            if isinstance(sym, _O1Var) and sym.reg is not None:
                return sym
        return None

    def _try_addr_reg_off(self, expr: FnExpr) -> tuple[str, int, MType] | None:
        """If `expr` is an lvalue at a constant `off(reg)` (within 12-bit imm), return `(reg, off, ty)`."""
        if isinstance(expr, FnPathExpr) and not expr.rooted and len(expr.parts) == 1:
            sym = self._lookup_local(expr.parts[0])
            if isinstance(sym, _O1Var) and sym.sp_offset is not None and sym.sp_offset <= 2047:
                return ("sp", sym.sp_offset, sym.ty)
            return None

        if isinstance(expr, FnUnaryExpr) and expr.op == "*":
            pvar = self._try_pinned_var(expr.operand)
            if pvar is not None and isinstance(pvar.ty, TPtr) and not (
                isinstance(pvar.ty.inner, TPrim) and pvar.ty.inner.name == "void"
            ):
                return (pvar.reg, 0, pvar.ty.inner)  # type: ignore[return-value]
            return None

        if isinstance(expr, FnFieldExpr):
            # Case 1: p.field where p is a register-pinned *Struct
            pvar = self._try_pinned_var(expr.base)
            if pvar is not None and isinstance(pvar.ty, TPtr) and isinstance(pvar.ty.inner, TStruct):
                ts = pvar.ty.inner
                if expr.field not in ts.field_map:
                    raise MidwayError("E706", expr.loc, f"unknown field {expr.field!r} on {ts.name}")
                rf = ts.field_map[expr.field]
                if rf.offset <= 2047:
                    return (pvar.reg, rf.offset, rf.ty)  # type: ignore[return-value]
            # Case 2: s.field where s is a stack Struct at off(sp)
            inner = self._try_addr_reg_off(expr.base)
            if inner is not None and isinstance(inner[2], TStruct):
                ts = inner[2]
                if expr.field not in ts.field_map:
                    raise MidwayError("E706", expr.loc, f"unknown field {expr.field!r} on {ts.name}")
                rf = ts.field_map[expr.field]
                tot = inner[1] + rf.offset
                if -2048 <= tot <= 2047:
                    return (inner[0], tot, rf.ty)
            return None

        if isinstance(expr, FnIndexExpr):
            cidx = self._try_eval_const(expr.index) if self._is_untyped_int_expr(expr.index) else None
            if cidx is None:
                return None
            # Stack array arr[const_idx]
            inner = self._try_addr_reg_off(expr.base)
            if inner is not None and isinstance(inner[2], TArray):
                elem = inner[2].elem
                tot = inner[1] + cidx * elem.size
                if -2048 <= tot <= 2047:
                    return (inner[0], tot, elem)
            # Pinned pointer p[const_idx]
            pvar = self._try_pinned_var(expr.base)
            if pvar is not None and isinstance(pvar.ty, TPtr) and not (
                isinstance(pvar.ty.inner, TPrim) and pvar.ty.inner.name == "void"
            ):
                tot = cidx * pvar.ty.inner.size
                if -2048 <= tot <= 2047:
                    return (pvar.reg, tot, pvar.ty.inner)  # type: ignore[return-value]
            return None

        return None

    def _gen_assign(self, st: FnAssignStmt) -> None:
        if isinstance(st.rhs, FnStructLitExpr):
            raise MidwayError("E708", st.rhs.loc, "struct literal only valid in let or @static initializer")

        # Fast path 1: LHS is a register-pinned scalar local
        lvar = self._try_pinned_var(st.lhs)
        if lvar is not None:
            assert lvar.reg is not None
            lty = lvar.ty
            if st.op == "=":
                if self._is_untyped_int_expr(st.rhs) and isinstance(lty, TPrim) and lty.is_int:
                    cval = self._try_eval_const(st.rhs)
                    if cval is not None:
                        lo, hi = int_range(lty)
                        if cval < lo or cval > hi:
                            raise MidwayError("E609", st.rhs.loc, f"{cval} out of range for {lty}")
                        self._emit(f"li {lvar.reg}, {cval}", st.loc)
                        return
                rvar = self._try_pinned_var(st.rhs)
                if rvar is not None and is_assignable(rvar.ty, lty):
                    if lvar.reg != rvar.reg:
                        self._emit(f"mv {lvar.reg}, {rvar.reg}", st.loc)
                    return
                rty = self._gen_expr(st.rhs, lty)
                if not is_assignable(rty, lty):
                    raise MidwayError("E702", st.loc, f"assignment type mismatch: expected {lty}, got {rty}")
                if lvar.reg != "t0":
                    self._emit(f"mv {lvar.reg}, t0", st.loc)
                return

            # In-place compound assignment on pinned register!
            base_op = st.op[:-1]
            if isinstance(lty, TPtr):
                if base_op not in ("+", "-") or (isinstance(lty.inner, TPrim) and lty.inner.name == "void"):
                    raise MidwayError("E808", st.loc, f"invalid pointer compound op {st.op}")
                if self._is_untyped_int_expr(st.rhs):
                    cval = self._try_eval_const(st.rhs)
                    if cval is not None:
                        delta = (cval if base_op == "+" else -cval) * lty.inner.size
                        if -2048 <= delta <= 2047:
                            if delta != 0:
                                self._emit(f"addi {lvar.reg}, {lvar.reg}, {delta}", st.loc)
                            return
                rty = self._gen_expr(st.rhs, TPrim("u32") if self._is_untyped_int_expr(st.rhs) else None)
                if not (isinstance(rty, TPrim) and rty.name in ("u32", "i32")):
                    raise MidwayError("E702", st.rhs.loc, f"pointer offset must be u32 or i32, got {rty}")
                self._emit_scale_ptr_offset("t0", lty.inner.size)
                self._emit(
                    f"add {lvar.reg}, {lvar.reg}, t0" if base_op == "+" else f"sub {lvar.reg}, {lvar.reg}, t0",
                    st.loc,
                )
                return

            if not (isinstance(lty, TPrim) and lty.is_int):
                raise MidwayError("E702", st.loc, f"compound assignment {st.op} requires integer type")

            # Immediate in-place folding: x += 1, x -= 1, x &= 7, x <<= 2, etc.
            if self._is_untyped_int_expr(st.rhs):
                cval = self._try_eval_const(st.rhs)
                if cval is not None and self._try_emit_imm_binop(lvar.reg, lvar.reg, base_op, cval, lty, st.loc):
                    return

            if base_op in ("<<", ">>"):
                rty = self._gen_expr(st.rhs, TPrim("u32") if self._is_untyped_int_expr(st.rhs) else None)
                if not (isinstance(rty, TPrim) and rty.is_unsigned):
                    raise MidwayError("E702", st.rhs.loc, f"shift amount must be unsigned int, got {rty}")
            else:
                rty = self._gen_expr(st.rhs, lty)
                if rty != lty:
                    raise MidwayError("E702", st.loc, f"type mismatch in {st.op}: expected {lty}, got {rty}")
            self._emit("mv t1, t0")
            self._emit(f"mv t0, {lvar.reg}")
            self._emit_int_binop(base_op, lty, st.loc)
            self._emit(f"mv {lvar.reg}, t0")
            return

        # Fast path 2: direct `off(reg)` store for `=`
        if st.op == "=":
            folded = self._try_addr_reg_off(st.lhs)
            if folded is not None:
                breg, boff, lty = folded
                if isinstance(lty, TStruct):
                    raise MidwayError("E707", st.loc, "structs cannot be assigned by value")
                if isinstance(lty, TArray):
                    raise MidwayError("E807", st.loc, "cannot assign to array")
                rty = self._gen_expr(st.rhs, lty)
                if not is_assignable(rty, lty):
                    raise MidwayError("E702", st.loc, f"assignment type mismatch: expected {lty}, got {rty}")
                self._emit(f"{self._store_op(lty)} t0, {boff}({breg})", st.loc)
                return

        super()._gen_assign(st)

    # --- Compare-Branch Folding ---

    def _gen_branch_if_false(self, cond: FnExpr, false_lbl: str) -> None:
        if isinstance(cond, FnUnaryExpr) and cond.op == "!":
            self._gen_branch_if_true(cond.operand, false_lbl)
            return
        if isinstance(cond, FnBinaryExpr) and cond.op == "&&":
            self._gen_branch_if_false(cond.left, false_lbl)
            self._gen_branch_if_false(cond.right, false_lbl)
            return
        if isinstance(cond, FnBinaryExpr) and cond.op == "||":
            true_lbl = self._new_label("or_t")
            self._gen_branch_if_true(cond.left, true_lbl)
            self._gen_branch_if_false(cond.right, false_lbl)
            self._emit(f"{true_lbl}:")
            return
        if isinstance(cond, FnBinaryExpr) and cond.op in ("==", "!=", "<", "<=", ">", ">="):
            self._gen_cmp_branch(cond, false_lbl, invert=True)
            return
        cty = self._gen_expr(cond, TPrim("bool"))
        if cty != TPrim("bool"):
            raise MidwayError("E805", cond.loc, f"condition must be bool, got {cty}")
        self._emit(f"beqz t0, {false_lbl}", cond.loc)

    def _gen_branch_if_true(self, cond: FnExpr, true_lbl: str) -> None:
        if isinstance(cond, FnUnaryExpr) and cond.op == "!":
            self._gen_branch_if_false(cond.operand, true_lbl)
            return
        if isinstance(cond, FnBinaryExpr) and cond.op == "||":
            self._gen_branch_if_true(cond.left, true_lbl)
            self._gen_branch_if_true(cond.right, true_lbl)
            return
        if isinstance(cond, FnBinaryExpr) and cond.op == "&&":
            false_lbl = self._new_label("and_f")
            self._gen_branch_if_false(cond.left, false_lbl)
            self._gen_branch_if_true(cond.right, true_lbl)
            self._emit(f"{false_lbl}:")
            return
        if isinstance(cond, FnBinaryExpr) and cond.op in ("==", "!=", "<", "<=", ">", ">="):
            self._gen_cmp_branch(cond, true_lbl, invert=False)
            return
        cty = self._gen_expr(cond, TPrim("bool"))
        if cty != TPrim("bool"):
            raise MidwayError("E805", cond.loc, f"condition must be bool, got {cty}")
        self._emit(f"bnez t0, {true_lbl}", cond.loc)

    def _gen_cmp_branch(self, expr: FnBinaryExpr, target_lbl: str, invert: bool) -> None:
        op = expr.op
        if invert:
            op = {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">"}[op]

        # Fast-path: compare against constant 0 or null (uses zero register directly!)
        r_is_zero = (
            isinstance(expr.right, FnNullLit)
            or (self._is_untyped_int_expr(expr.right) and self._try_eval_const(expr.right) == 0)
        )
        if r_is_zero and not isinstance(expr.left, FnNullLit) and not self._is_untyped_int_expr(expr.left):
            lty = self._gen_expr(expr.left, None)
            if isinstance(expr.right, FnNullLit) and not isinstance(lty, (TPtr, TFn)):
                raise MidwayError("E808", expr.loc, f"cannot compare {lty} with null")
            if isinstance(lty, (TPtr, TFn)):
                if isinstance(lty, TFn) and op not in ("==", "!="):
                    raise MidwayError("E808", expr.loc, "ordering comparison not allowed on function pointers")
                signed = False
            elif isinstance(lty, TPrim) and lty.is_int:
                signed = lty.is_signed
            elif isinstance(lty, TPrim) and lty.name == "bool" and op in ("==", "!="):
                signed = False
            else:
                raise MidwayError("E702", expr.loc, f"cannot compare {lty}")
            self._emit_branch_op(op, "t0", "zero", signed, target_lbl, expr.loc)
            return

        # General comparison using expr-reg save
        l_reg, r_reg, lty, rty = self._eval_binary_operands(expr, expected=None)
        if isinstance(lty, (TPtr, TFn)) or isinstance(rty, (TPtr, TFn)):
            if op in ("==", "!="):
                if not is_ptr_eq_compatible(lty, rty):
                    raise MidwayError("E808", expr.loc, f"cannot compare {lty} with {rty}")
            else:
                if lty != rty:
                    raise MidwayError("E808", expr.loc, f"cannot compare {lty} with {rty}")
                if isinstance(lty, TFn):
                    raise MidwayError("E808", expr.loc, "ordering comparison not allowed on function pointers")
            signed = False
        elif lty != rty:
            raise MidwayError("E702", expr.loc, f"comparison type mismatch: {lty} vs {rty}")
        elif isinstance(lty, TPrim) and lty.name == "bool":
            if op not in ("==", "!="):
                raise MidwayError("E702", expr.loc, f"operator {op!r} not valid on bool")
            signed = False
        elif isinstance(lty, TPrim) and lty.is_int:
            signed = lty.is_signed
        else:
            raise MidwayError("E702", expr.loc, f"cannot compare {lty}")
        self._emit_branch_op(op, l_reg, r_reg, signed, target_lbl, expr.loc)

    def _emit_branch_op(
        self, op: str, ra: str, rb: str, signed: bool, target: str, loc: SourceLoc
    ) -> None:
        if op == "==":
            self._emit(f"beq {ra}, {rb}, {target}", loc)
        elif op == "!=":
            self._emit(f"bne {ra}, {rb}, {target}", loc)
        elif op == "<":
            self._emit(f"{'blt' if signed else 'bltu'} {ra}, {rb}, {target}", loc)
        elif op == ">=":
            self._emit(f"{'bge' if signed else 'bgeu'} {ra}, {rb}, {target}", loc)
        elif op == ">":
            self._emit(f"{'blt' if signed else 'bltu'} {rb}, {ra}, {target}", loc)
        elif op == "<=":
            self._emit(f"{'bge' if signed else 'bgeu'} {rb}, {ra}, {target}", loc)

    # --- Expression Codegen with Temp-Reg Stack & Offset/Imm Folding ---

    def _resolve_sizeof(self, expr: FnSizeofExpr) -> MType:
        if expr.expr_arg is not None and isinstance(expr.expr_arg, FnPathExpr):
            if not expr.expr_arg.rooted and len(expr.expr_arg.parts) == 1:
                loc_sym = self._lookup_local(expr.expr_arg.parts[0])
                if isinstance(loc_sym, _O1Var):
                    return loc_sym.ty
        return super()._resolve_sizeof(expr)

    def _path_declared_type(self, path: FnPathExpr) -> MType:
        if not path.rooted and len(path.parts) == 1:
            loc_sym = self._lookup_local(path.parts[0])
            if isinstance(loc_sym, _O1Var):
                return loc_sym.ty
        return super()._path_declared_type(path)

    def _gen_addr(self, expr: FnExpr) -> MType:
        if isinstance(expr, FnPathExpr) and not expr.rooted and len(expr.parts) == 1:
            loc_sym = self._lookup_local(expr.parts[0])
            if isinstance(loc_sym, _O1Var):
                assert loc_sym.sp_offset is not None, f"addr of pinned var {loc_sym.name}"
                self._emit_sp_addr("t0", loc_sym.sp_offset)
                return loc_sym.ty
        return super()._gen_addr(expr)

    def _gen_struct_base_addr(self, base: FnExpr) -> MType:
        if isinstance(base, FnPathExpr) and not base.rooted and len(base.parts) == 1:
            loc_sym = self._lookup_local(base.parts[0])
            if isinstance(loc_sym, _O1Var) and loc_sym.reg is not None:
                if isinstance(loc_sym.ty, TPtr) and isinstance(loc_sym.ty.inner, TStruct):
                    self._emit(f"mv t0, {loc_sym.reg}", base.loc)
                    return loc_sym.ty.inner
        return super()._gen_struct_base_addr(base)

    def _gen_path_expr(self, expr: FnPathExpr, expected: MType | None) -> MType:
        if not expr.rooted and len(expr.parts) == 1:
            loc_sym = self._lookup_local(expr.parts[0])
            if isinstance(loc_sym, _O1Var):
                if loc_sym.reg is not None:
                    self._emit(f"mv t0, {loc_sym.reg}", expr.loc)
                    return loc_sym.ty
                assert loc_sym.sp_offset is not None
                if isinstance(loc_sym.ty, TArray):
                    self._emit_sp_addr("t0", loc_sym.sp_offset)
                    return TPtr(loc_sym.ty.elem)
                if isinstance(loc_sym.ty, TStruct):
                    self._emit_sp_addr("t0", loc_sym.sp_offset)
                    return loc_sym.ty
                self._emit_load_sp("t0", loc_sym.sp_offset, loc_sym.ty)
                return loc_sym.ty
        return super()._gen_path_expr(expr, expected)

    def _gen_expr(self, expr: FnExpr, expected: MType | None) -> MType:
        # Cross-function deduplicated string literal pool
        if isinstance(expr, FnStrLit) and self.opt_ctx is not None:
            lbl = self.opt_ctx.intern_string(expr.value)
            self._emit(f"la t0, {lbl}", expr.loc)
            return TPtr(TPrim("u8"))

        # Fold `p.field`, `s.field`, `*p`, `arr[const]` into single `load t0, off(reg)`
        if isinstance(expr, (FnFieldExpr, FnIndexExpr)) or (
            isinstance(expr, FnUnaryExpr) and expr.op == "*"
        ):
            folded = self._try_addr_reg_off(expr)
            if folded is not None:
                breg, boff, ty = folded
                if isinstance(ty, TArray):
                    if boff == 0:
                        self._emit(f"mv t0, {breg}", expr.loc)
                    else:
                        self._emit(f"addi t0, {breg}, {boff}", expr.loc)
                    return TPtr(ty.elem)
                if isinstance(ty, TStruct):
                    if boff == 0:
                        self._emit(f"mv t0, {breg}", expr.loc)
                    else:
                        self._emit(f"addi t0, {breg}, {boff}", expr.loc)
                    return ty
                self._emit(f"{self._load_op(ty)} t0, {boff}({breg})", expr.loc)
                return ty

        return super()._gen_expr(expr, expected)

    def _try_emit_imm_binop(
        self, dst: str, src: str, op: str, cval: int, ty: TPrim, loc: SourceLoc
    ) -> bool:
        if op in ("<<", ">>"):
            if cval < 0:
                return False
            sh = cval & 31
            if op == "<<":
                self._emit(f"slli {dst}, {src}, {sh}", loc)
                self._mask_narrow(dst, ty)
            else:
                self._emit(f"{'srai' if ty.is_signed else 'srli'} {dst}, {src}, {sh}", loc)
            return True
        lo, hi = int_range(ty)
        if cval < lo or cval > hi:
            return False
        if op == "+" and -2048 <= cval <= 2047:
            if cval != 0 or dst != src:
                self._emit(f"addi {dst}, {src}, {cval}", loc)
            self._mask_narrow(dst, ty)
            return True
        if op == "-" and -2047 <= cval <= 2048:
            if cval != 0 or dst != src:
                self._emit(f"addi {dst}, {src}, {-cval}", loc)
            self._mask_narrow(dst, ty)
            return True
        if op == "&" and -2048 <= cval <= 2047:
            self._emit(f"andi {dst}, {src}, {cval}", loc)
            return True
        if op == "|" and -2048 <= cval <= 2047:
            self._emit(f"ori {dst}, {src}, {cval}", loc)
            return True
        if op == "^" and -2048 <= cval <= 2047:
            self._emit(f"xori {dst}, {src}, {cval}", loc)
            return True
        return False

    def _eval_binary_operands(
        self, expr: FnBinaryExpr, expected: MType | None
    ) -> tuple[str, str, MType, MType]:
        """Evaluate binary operands into `(t0, t1)` using `t3-t6` when safe."""
        op = expr.op
        l_untyped = self._is_untyped_int_expr(expr.left)
        r_untyped = self._is_untyped_int_expr(expr.right)
        l_null = isinstance(expr.left, FnNullLit)
        r_null = isinstance(expr.right, FnNullLit)

        if l_untyped and not r_untyped:
            rty = self._gen_expr(expr.right, None)
            save_r, save_sp = self._alloc_expr_save(across_call=False)
            if save_r is not None:
                self._emit(f"mv {save_r}, t0")
            else:
                assert save_sp is not None
                self._emit_store_sp("t0", save_sp, TPrim("u32"))
            lty = self._gen_expr(expr.left, rty if (isinstance(rty, TPrim) and rty.is_int) else expected)
            if save_r is not None:
                self._emit(f"mv t1, {save_r}")
            else:
                assert save_sp is not None
                self._emit_load_sp("t1", save_sp, TPrim("u32"))
            self._free_expr_save(save_r, save_sp)
            return "t0", "t1", lty, rty

        if l_null and not r_null:
            rty = self._gen_expr(expr.right, None)
            self._emit("mv t1, t0")
            self._emit("li t0, 0", expr.left.loc)
            return "t0", "t1", rty, rty

        # Fast path: if RHS is a pinned register var (no side effects, no call),
        # evaluate LHS into t0 and use RHS register directly!
        rvar = self._try_pinned_var(expr.right)
        if rvar is not None and not l_untyped:
            lty = self._gen_expr(
                expr.left, expected if op not in ("==", "!=", "<", "<=", ">", ">=") else None
            )
            return "t0", rvar.reg, lty, rvar.ty  # type: ignore[return-value]

        if l_untyped and r_untyped:
            target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("i32")
            lty = self._gen_expr(expr.left, target)
            r_exp: MType | None = TPrim("u32") if op in ("<<", ">>") else target
        else:
            lty = self._gen_expr(
                expr.left, expected if op not in ("==", "!=", "<", "<=", ">", ">=") else None
            )
            if op in ("<<", ">>") or (isinstance(lty, TPtr) and op in ("+", "-")):
                r_exp = TPrim("u32") if r_untyped else None
            else:
                r_exp = lty if (r_untyped or r_null) else None

        save_r, save_sp = self._alloc_expr_save(across_call=_contains_call(expr.right))
        if save_r is not None:
            self._emit(f"mv {save_r}, t0")
        else:
            assert save_sp is not None
            self._emit_store_sp("t0", save_sp, TPrim("u32"))

        rty = self._gen_expr(expr.right, r_exp)
        self._emit("mv t1, t0")
        if save_r is not None:
            self._emit(f"mv t0, {save_r}")
        else:
            assert save_sp is not None
            self._emit_load_sp("t0", save_sp, TPrim("u32"))
        self._free_expr_save(save_r, save_sp)
        return "t0", "t1", lty, rty

    def _gen_binary(self, expr: FnBinaryExpr, expected: MType | None) -> MType:
        op = expr.op
        if op in ("&&", "||"):
            return super()._gen_binary(expr, expected)

        # Immediate folding when RHS is an untyped constant and LHS is not untyped
        if (
            op in ("+", "-", "&", "|", "^", "<<", ">>")
            and self._is_untyped_int_expr(expr.right)
            and not self._is_untyped_int_expr(expr.left)
        ):
            cval = self._try_eval_const(expr.right)
            if cval is not None:
                lty = self._gen_expr(expr.left, expected)
                if isinstance(lty, TPtr) and op in ("+", "-"):
                    if isinstance(lty.inner, TPrim) and lty.inner.name == "void":
                        raise MidwayError("E808", expr.loc, "cannot do arithmetic on *void")
                    delta = (cval if op == "+" else -cval) * lty.inner.size
                    if -2048 <= delta <= 2047:
                        if delta != 0:
                            self._emit(f"addi t0, t0, {delta}", expr.loc)
                        return lty
                    self._emit(f"li t1, {delta}", expr.loc)
                    self._emit("add t0, t0, t1")
                    return lty
                if isinstance(lty, TPrim) and lty.is_int:
                    if self._try_emit_imm_binop("t0", "t0", op, cval, lty, expr.loc):
                        return lty
                    # Fallback if immediate didn't fit 12-bit signed
                    if op not in ("<<", ">>"):
                        lo, hi = int_range(lty)
                        if cval < lo or cval > hi:
                            raise MidwayError("E609", expr.right.loc, f"{cval} out of range for {lty}")
                    self._emit(f"li t1, {cval}", expr.right.loc)
                    self._emit_int_binop(op, lty, expr.loc)
                    return lty

        l_reg, r_reg, lty, rty = self._eval_binary_operands(expr, expected)
        if r_reg != "t1":
            self._emit(f"mv t1, {r_reg}")
        if l_reg != "t0":
            self._emit(f"mv t0, {l_reg}")
        return self._finish_binary(op, lty, rty, expr.loc)

    def _gen_call(self, expr: FnCallExpr) -> MType:
        # Fast path for 0- or 1-arg direct calls (no stack temp spill needed!)
        direct_target: str | None = None
        fn_ty: TFn | None = None
        if isinstance(expr.callee, FnPathExpr):
            local_hit = (
                self._lookup_local(expr.callee.parts[0])
                if (not expr.callee.rooted and len(expr.callee.parts) == 1)
                else None
            )
            if local_hit is None:
                from .compiler import AsmFnSym, FnSym

                cpath_ast = PathExpr(expr.callee.rooted, expr.callee.parts, expr.callee.loc)
                sym = self.compiler._resolve_symbol_raw(cpath_ast, self.env)
                if isinstance(sym, (FnSym, AsmFnSym)):
                    assert sym.fn_type is not None
                    fn_ty = sym.fn_type
                    direct_target = self.compiler._lower_path(cpath_ast, self.env, self.multi)

        if direct_target is not None and fn_ty is not None and len(expr.args) <= 1:
            if len(expr.args) != len(fn_ty.params):
                raise MidwayError(
                    "E802", expr.loc, f"expected {len(fn_ty.params)} arg(s), got {len(expr.args)}"
                )
            if len(expr.args) == 1:
                aty = self._gen_expr(expr.args[0], fn_ty.params[0])
                if not is_assignable(aty, fn_ty.params[0]):
                    raise MidwayError(
                        "E802", expr.args[0].loc, f"argument type mismatch: expected {fn_ty.params[0]}, got {aty}"
                    )
                self._emit("mv a0, t0")
            self._emit(f"call {direct_target}", expr.loc)
            if fn_ty.ret is not None:
                self._emit("mv t0, a0")
                return fn_ty.ret
            return TPrim("void")

        return super()._gen_call(expr)
