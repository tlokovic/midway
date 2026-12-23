"""Midway Plus `@fn` type-checker and `-O0` static-frame RV32IM codegen.

Lowers each `@fn` into pure Midway Core assembly inside an anonymous `{ ... }`
scope with:
  - Fixed 16-byte-aligned frame (`ra`, `s0`/fp, param spills, locals, temp slots)
  - Zero mid-function `sp` movement (guarantees 16-byte `sp` alignment at calls)
  - Tail pool immediately after `ret` for local `static`s and NUL-terminated
    string literals.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from midway_core.assembler import _div_trunc64, _rem_trunc64, _s64, _shl64, _shr64
from midway_core.errors import MidwayError, SourceLoc
from midway_core.parser import Expr as CoreExpr, PathExpr
from midway_core.pretty import escape_bytes

from .ast_nodes import NamedTypeExpr, TypeExpr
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
    FnOffsetofExpr,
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


@dataclass
class _LocalVar:
    name: str
    ty: MType
    fp_offset: int  # negative offset from s0 (fp)
    loc: SourceLoc


@dataclass
class _LocalConst:
    name: str
    ty: MType | None  # None = untyped
    val: int
    loc: SourceLoc


@dataclass
class _LocalStatic:
    name: str
    ty: MType
    label: str
    loc: SourceLoc


@dataclass
class _PoolStatic:
    label: str
    ty: MType
    init: FnExpr | None
    loc: SourceLoc


def lower_fn_o0(
    compiler: PlusCompiler,
    sym: FnSym,
    pad: str,
    multi: bool,
    add_line: Any,
    emit_line_tag: Any,
) -> None:
    """Parse, type-check, and lower a single `@fn` at `-O0` to Midway Core."""
    tokens = tokenize_fn(sym.stmt.body_text, sym.stmt.body_loc)
    body = FnParser(tokens).parse_body()
    lowerer = _FnLowererO0(compiler, sym, multi)
    lowerer.compile(body, pad, add_line, emit_line_tag)


class _FnLowererO0:
    def __init__(self, compiler: PlusCompiler, sym: FnSym, multi: bool) -> None:
        self.compiler = compiler
        self.sym = sym
        self.env = sym.env
        self.multi = multi
        assert sym.fn_type is not None
        self.fn_type: TFn = sym.fn_type

        # Lexical local scopes (innermost last)
        self.scopes: list[dict[str, _LocalVar | _LocalConst | _LocalStatic]] = [{}]

        # Frame allocation (grows downward from fp=s0; -4=ra, -8=s0)
        self.next_local_off = 8  # positive magnitude below fp
        self.temp_base_off = 0   # finalized after locals? No, allocate temps dynamically!
        self.active_temps: list[int] = []
        self.free_temps: list[int] = []
        self.max_frame_used = 8

        # Emitted body instructions (buffered so prologue knows final frame_size)
        self.insns: list[tuple[SourceLoc | None, str]] = []
        self.lbl_seq = 0
        self.epilogue_lbl = "__epilogue"

        # Loop break/continue label stacks
        self.loop_stack: list[tuple[str, str]] = []

        # Tail pool (local statics & string literals)
        self.pool_statics: list[_PoolStatic] = []
        self.pool_strings: list[tuple[str, bytes]] = []

    def _new_label(self, prefix: str = "L") -> str:
        self.lbl_seq += 1
        return f"__{prefix}_{self.lbl_seq}"

    def _emit(self, text: str, loc: SourceLoc | None = None) -> None:
        self.insns.append((loc, text))

    def _alloc_slot(self, size: int, align: int) -> int:
        """Allocate a permanent stack slot (local/param) and return negative fp offset."""
        self.next_local_off = align_up(self.next_local_off + size, align)
        if self.next_local_off > self.max_frame_used:
            self.max_frame_used = self.next_local_off
        return -self.next_local_off

    def _alloc_temp(self) -> int:
        """Allocate a 4-byte aligned temporary slot and return negative fp offset."""
        if self.free_temps:
            off = self.free_temps.pop()
            self.active_temps.append(off)
            return off
        off = self._alloc_slot(4, 4)
        self.active_temps.append(off)
        return off

    def _free_temp(self, off: int) -> None:
        assert self.active_temps and self.active_temps[-1] == off
        self.active_temps.pop()
        self.free_temps.append(off)

    def _emit_fp_addr(self, reg: str, fp_off: int) -> None:
        if -2048 <= fp_off <= 2047:
            self._emit(f"addi {reg}, s0, {fp_off}")
        else:
            self._emit(f"li {reg}, {fp_off}")
            self._emit(f"add {reg}, s0, {reg}")

    def _emit_load_fp(self, reg: str, fp_off: int, ty: MType) -> None:
        op = self._load_op(ty)
        if -2048 <= fp_off <= 2047:
            self._emit(f"{op} {reg}, {fp_off}(s0)")
        else:
            self._emit_fp_addr("t6", fp_off)
            self._emit(f"{op} {reg}, 0(t6)")

    def _emit_store_fp(self, reg: str, fp_off: int, ty: MType) -> None:
        op = self._store_op(ty)
        if -2048 <= fp_off <= 2047:
            self._emit(f"{op} {reg}, {fp_off}(s0)")
        else:
            self._emit_fp_addr("t6", fp_off)
            self._emit(f"{op} {reg}, 0(t6)")

    def _load_op(self, ty: MType) -> str:
        if isinstance(ty, TPrim):
            return {
                "u8": "lbu",
                "i8": "lb",
                "u16": "lhu",
                "i16": "lh",
                "u32": "lw",
                "i32": "lw",
                "bool": "lbu",
            }[ty.name]
        return "lw"

    def _store_op(self, ty: MType) -> str:
        if isinstance(ty, TPrim):
            return {
                "u8": "sb",
                "i8": "sb",
                "u16": "sh",
                "i16": "sh",
                "u32": "sw",
                "i32": "sw",
                "bool": "sb",
            }[ty.name]
        return "sw"

    def _mask_narrow(self, reg: str, ty: MType) -> None:
        if isinstance(ty, TPrim):
            if ty.name == "u8":
                self._emit(f"andi {reg}, {reg}, 255")
            elif ty.name == "i8":
                self._emit(f"slli {reg}, {reg}, 24")
                self._emit(f"srai {reg}, {reg}, 24")
            elif ty.name == "u16":
                self._emit(f"slli {reg}, {reg}, 16")
                self._emit(f"srli {reg}, {reg}, 16")
            elif ty.name == "i16":
                self._emit(f"slli {reg}, {reg}, 16")
                self._emit(f"srai {reg}, {reg}, 16")

    def _lookup_local(self, name: str) -> _LocalVar | _LocalConst | _LocalStatic | None:
        for sc in reversed(self.scopes):
            if name in sc:
                return sc[name]
        return None

    def _bind_local(self, name: str, entry: _LocalVar | _LocalConst | _LocalStatic, loc: SourceLoc) -> None:
        top = self.scopes[-1]
        if name in top:
            raise MidwayError("E302", loc, f"duplicate local declaration {name!r}")
        top[name] = entry

    # --- Top-Level Entry ---

    def compile(self, body: FnBlockStmt, pad: str, add_line: Any, emit_line_tag: Any) -> None:
        # Allocate & spill parameters a0..a{N-1}
        for idx, (param, pty) in enumerate(zip(self.sym.stmt.params, self.fn_type.params)):
            off = self._alloc_slot(pty.size, pty.align)
            self._bind_local(param.name, _LocalVar(param.name, pty, off, param.loc), param.loc)
            self._emit_store_fp(f"a{idx}", off, pty)

        # Lower function body statements
        for st in body.stmts:
            self._gen_stmt(st)

        # Definite return check for non-void functions
        if self.fn_type.ret is not None and not self._definitely_returns(body):
            raise MidwayError(
                "E803", self.sym.loc, f"missing definite return in non-void @fn {self.sym.name!r}"
            )

        frame_size = align_up(self.max_frame_used, 16)

        # Emit lowered Midway Core function block
        emit_line_tag(self.sym.loc, pad, pin=True)
        add_line(f"{pad}@align 4")
        add_line(f"{pad}{self.sym.name}:")
        add_line(f"{pad}{{")
        ipad = pad + "  "

        # Prologue
        self._emit_sp_adj_lines(-frame_size, ipad, add_line)
        self._emit_frame_reg_op("sw", "ra", frame_size - 4, ipad, add_line)
        self._emit_frame_reg_op("sw", "s0", frame_size - 8, ipad, add_line)
        if frame_size <= 2047:
            add_line(f"{ipad}addi s0, sp, {frame_size}")
        else:
            add_line(f"{ipad}li t6, {frame_size}")
            add_line(f"{ipad}add s0, sp, t6")

        # Body instructions (use @bigline so each Plus source line pins its lowered block)
        for loc, text in self.insns:
            if loc is not None:
                emit_line_tag(loc, ipad, pin=True)
            add_line(f"{ipad}{text}")

        # Epilogue
        add_line(f"{ipad}{self.epilogue_lbl}:")
        self._emit_frame_reg_op("lw", "ra", frame_size - 4, ipad, add_line)
        self._emit_frame_reg_op("lw", "s0", frame_size - 8, ipad, add_line)
        self._emit_sp_adj_lines(frame_size, ipad, add_line)
        add_line(f"{ipad}ret")

        # Tail pool: local statics
        for ps in self.pool_statics:
            emit_line_tag(ps.loc, ipad, pin=True)
            if ps.ty.align > 1:
                add_line(f"{ipad}@align {ps.ty.align}")
            add_line(f"{ipad}{ps.label}:")
            self._emit_pool_static_data(ps.ty, ps.init, ps.loc, ipad, add_line)

        # Tail pool: NUL-terminated string literals
        for slbl, raw in self.pool_strings:
            add_line(f"{ipad}{slbl}:")
            add_line(f"{ipad}@text {escape_bytes(raw + b'\x00')}")

        add_line(f"{pad}}}")

    def _emit_sp_adj_lines(self, delta: int, ipad: str, add_line: Any) -> None:
        if -2048 <= delta <= 2047:
            add_line(f"{ipad}addi sp, sp, {delta}")
        else:
            add_line(f"{ipad}li t6, {delta}")
            add_line(f"{ipad}add sp, sp, t6")

    def _emit_frame_reg_op(self, op: str, reg: str, sp_off: int, ipad: str, add_line: Any) -> None:
        if -2048 <= sp_off <= 2047:
            add_line(f"{ipad}{op} {reg}, {sp_off}(sp)")
        else:
            add_line(f"{ipad}li t6, {sp_off}")
            add_line(f"{ipad}add t6, sp, t6")
            add_line(f"{ipad}{op} {reg}, 0(t6)")

    def _emit_pool_static_data(
        self, ty: MType, init: FnExpr | None, loc: SourceLoc, ipad: str, add_line: Any
    ) -> None:
        if init is None:
            self.compiler._emit_typed_data(ty, None, self.env, loc, ipad, self.multi, add_line)
            return
        cval = self._try_eval_const(init)
        if isinstance(ty, TPrim) and cval is not None:
            if ty.name == "bool":
                add_line(f"{ipad}@u8 {1 if cval else 0}")
            else:
                lo, hi = int_range(ty)
                if cval < lo or cval > hi:
                    raise MidwayError("E609", loc, f"{cval} out of range for {ty}")
                add_line(f"{ipad}@{ty.name} {cval}")
            return
        if isinstance(ty, (TPtr, TFn)) and cval == 0:
            add_line(f"{ipad}@u32 0")
            return
        raise MidwayError("E709", loc, f"unsupported local static initializer for {ty}")

    # --- Type Resolution inside @fn ---

    def _resolve_type(self, te: TypeExpr) -> MType:
        # Handle array types whose length was parsed as an FnExpr
        from .ast_nodes import ArrayTypeExpr, FnTypeExpr, PrimTypeExpr, PtrTypeExpr

        if isinstance(te, ArrayTypeExpr):
            elem = self._resolve_type(te.elem)
            if te.length is None:
                raise MidwayError("E703", te.loc, "inferred array length not allowed here")
            if isinstance(te.length, FnExpr):
                nval = self._try_eval_const(te.length)
                if nval is None or nval <= 0:
                    raise MidwayError("E703", te.loc, f"invalid array length {nval}")
                return TArray(elem, int(nval))
            return self.compiler._resolve_type_expr(te, self.env, allow_void=False, require_complete=True)
        if isinstance(te, PtrTypeExpr):
            if isinstance(te.inner, PrimTypeExpr) and te.inner.name == "void":
                return TPtr(TPrim("void"))
            inner = self.compiler._resolve_type_expr(te.inner, self.env, allow_void=True, require_complete=False)
            return TPtr(inner)
        if isinstance(te, FnTypeExpr):
            return self.compiler._resolve_type_expr(te, self.env, allow_void=False, require_complete=False)
        return self.compiler._resolve_type_expr(te, self.env, allow_void=False, require_complete=True)

    # --- Compile-Time Constant Evaluation inside @fn ---

    def _try_eval_const(self, expr: FnExpr) -> int | None:
        if isinstance(expr, FnIntLit):
            return _s64(expr.value)
        if isinstance(expr, FnBoolLit):
            return 1 if expr.value else 0
        if isinstance(expr, FnNullLit):
            return 0
        if isinstance(expr, FnSizeofExpr):
            ty = self._resolve_sizeof(expr)
            return _s64(ty.align if expr.is_alignof else ty.size)
        if isinstance(expr, FnOffsetofExpr):
            return _s64(self.compiler._resolve_offsetof(expr.type_arg, expr.fields, self.env, expr.loc))
        if isinstance(expr, FnPathExpr):
            if not expr.rooted and len(expr.parts) == 1:
                loc_sym = self._lookup_local(expr.parts[0])
                if isinstance(loc_sym, _LocalConst):
                    return loc_sym.val
                if loc_sym is not None:
                    return None
            # Try outer @const
            from .compiler import ConstSym

            try:
                sym = self.compiler._resolve_symbol_raw(
                    PathExpr(expr.rooted, expr.parts, expr.loc), self.env
                )
            except MidwayError:
                return None
            if isinstance(sym, ConstSym):
                return self.compiler._eval_type_const(sym)
            return None
        if isinstance(expr, FnUnaryExpr):
            v = self._try_eval_const(expr.operand)
            if v is None:
                return None
            if expr.op == "+":
                return v
            if expr.op == "-":
                return _s64(-v)
            if expr.op == "~":
                return _s64(~v)
            if expr.op == "!":
                return 1 if v == 0 else 0
            return None
        if isinstance(expr, FnBinaryExpr):
            lv = self._try_eval_const(expr.left)
            rv = self._try_eval_const(expr.right)
            if lv is None or rv is None:
                return None
            op = expr.op
            if op == "+":
                return _s64(lv + rv)
            if op == "-":
                return _s64(lv - rv)
            if op == "*":
                return _s64(lv * rv)
            if op == "/":
                return _div_trunc64(lv, rv, expr.loc)
            if op == "%":
                return _rem_trunc64(lv, rv, expr.loc)
            if op == "<<":
                return _shl64(lv, rv, expr.loc)
            if op == ">>":
                return _shr64(lv, rv, expr.loc)
            if op == "&":
                return _s64(lv & rv)
            if op == "^":
                return _s64(lv ^ rv)
            if op == "|":
                return _s64(lv | rv)
            return None
        return None

    def _is_untyped_int_expr(self, expr: FnExpr) -> bool:
        if isinstance(expr, FnIntLit):
            return True
        if isinstance(expr, (FnSizeofExpr, FnOffsetofExpr)):
            return True
        if isinstance(expr, FnPathExpr):
            if not expr.rooted and len(expr.parts) == 1:
                loc_sym = self._lookup_local(expr.parts[0])
                if isinstance(loc_sym, _LocalConst):
                    return loc_sym.ty is None
                if loc_sym is not None:
                    return False
            from .compiler import ConstSym

            try:
                sym = self.compiler._resolve_symbol_raw(
                    PathExpr(expr.rooted, expr.parts, expr.loc), self.env
                )
            except MidwayError:
                return False
            if isinstance(sym, ConstSym) and sym.resolved_type is None:
                return self.compiler._eval_type_const(sym) is not None
            return False
        if isinstance(expr, FnUnaryExpr) and expr.op in ("+", "-", "~"):
            return self._is_untyped_int_expr(expr.operand)
        if isinstance(expr, FnBinaryExpr) and expr.op in (
            "+", "-", "*", "/", "%", "<<", ">>", "&", "^", "|"
        ):
            return self._is_untyped_int_expr(expr.left) and self._is_untyped_int_expr(expr.right)
        return False

    def _resolve_sizeof(self, expr: FnSizeofExpr) -> MType:
        if expr.expr_arg is not None:
            if isinstance(expr.expr_arg, FnPathExpr):
                if not expr.expr_arg.rooted and len(expr.expr_arg.parts) == 1:
                    loc_sym = self._lookup_local(expr.expr_arg.parts[0])
                    if isinstance(loc_sym, (_LocalVar, _LocalStatic)):
                        return loc_sym.ty
                    if isinstance(loc_sym, _LocalConst) and loc_sym.ty is not None:
                        return loc_sym.ty
            elif isinstance(expr.expr_arg, FnFieldExpr):
                return self._field_chain_type(expr.expr_arg)
            else:
                raise MidwayError("E710", expr.loc, "sizeof/alignof requires a type or named variable")
        if expr.type_arg is not None:
            return self.compiler._resolve_sizeof_target(expr.type_arg, self.env, expr.loc)
        raise MidwayError("E710", expr.loc)

    def _field_chain_type(self, expr: FnFieldExpr) -> MType:
        if isinstance(expr.base, FnFieldExpr):
            bty = self._field_chain_type(expr.base)
        elif isinstance(expr.base, FnPathExpr):
            bty = self._path_declared_type(expr.base)
        else:
            raise MidwayError("E710", expr.loc)
        if isinstance(bty, TPtr) and isinstance(bty.inner, TStruct):
            bty = bty.inner
        if not isinstance(bty, TStruct) or expr.field not in bty.field_map:
            raise MidwayError("E706", expr.loc, f"unknown field {expr.field!r}")
        return bty.field_map[expr.field].ty

    def _path_declared_type(self, path: FnPathExpr) -> MType:
        if not path.rooted and len(path.parts) == 1:
            loc_sym = self._lookup_local(path.parts[0])
            if isinstance(loc_sym, (_LocalVar, _LocalStatic)):
                return loc_sym.ty
        from .compiler import StaticSym

        sym = self.compiler._resolve_symbol_raw(PathExpr(path.rooted, path.parts, path.loc), self.env)
        if isinstance(sym, StaticSym):
            return self.compiler._resolve_static_type(sym)
        raise MidwayError("E710", path.loc)

    # --- Statement Lowering ---

    def _gen_stmt(self, st: FnStmtNode) -> None:
        if isinstance(st, FnBlockStmt):
            self.scopes.append({})
            for sub in st.stmts:
                self._gen_stmt(sub)
            self.scopes.pop()
            return

        if isinstance(st, FnLetStmt):
            self._gen_let(st)
            return

        if isinstance(st, FnLocalConstStmt):
            ty = self._resolve_type(st.type_expr) if st.type_expr is not None else None
            val = self._try_eval_const(st.expr)
            if val is None:
                raise MidwayError("E502", st.loc, "local const must be a compile-time constant")
            if isinstance(ty, TPrim) and ty.is_int:
                lo, hi = int_range(ty)
                if val < lo or val > hi:
                    raise MidwayError("E609", st.loc, f"{val} out of range for {ty}")
            self._bind_local(st.name, _LocalConst(st.name, ty, val, st.loc), st.loc)
            return

        if isinstance(st, FnLocalStaticStmt):
            ty = self._resolve_type(st.type_expr)
            lbl = self._new_label(f"static_{st.name}")
            self._bind_local(st.name, _LocalStatic(st.name, ty, lbl, st.loc), st.loc)
            self.pool_statics.append(_PoolStatic(lbl, ty, st.init, st.loc))
            return

        if isinstance(st, FnIfStmt):
            cty = self._gen_expr(st.cond, TPrim("bool"))
            if cty != TPrim("bool"):
                raise MidwayError("E805", st.cond.loc, f"if condition must be bool, got {cty}")
            else_lbl = self._new_label("else")
            end_lbl = self._new_label("endif")
            self._emit(f"beqz t0, {else_lbl}", st.loc)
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
            cty = self._gen_expr(st.cond, TPrim("bool"))
            if cty != TPrim("bool"):
                raise MidwayError("E805", st.cond.loc, f"while condition must be bool, got {cty}")
            self._emit(f"beqz t0, {end_lbl}")
            self.loop_stack.append((end_lbl, top_lbl))
            self._gen_stmt(st.body)
            self.loop_stack.pop()
            self._emit(f"j {top_lbl}")
            self._emit(f"{end_lbl}:")
            return

        if isinstance(st, FnLoopStmt):
            top_lbl = self._new_label("loop")
            end_lbl = self._new_label("endloop")
            self._emit(f"{top_lbl}:", st.loc)
            self.loop_stack.append((end_lbl, top_lbl))
            self._gen_stmt(st.body)
            self.loop_stack.pop()
            self._emit(f"j {top_lbl}")
            self._emit(f"{end_lbl}:")
            return

        if isinstance(st, FnForStmt):
            self.scopes.append({})
            if st.init is not None:
                self._gen_stmt(st.init)
            top_lbl = self._new_label("for")
            step_lbl = self._new_label("for_step")
            end_lbl = self._new_label("endfor")
            self._emit(f"{top_lbl}:", st.loc)
            if st.cond is not None:
                cty = self._gen_expr(st.cond, TPrim("bool"))
                if cty != TPrim("bool"):
                    raise MidwayError("E805", st.cond.loc, f"for condition must be bool, got {cty}")
                self._emit(f"beqz t0, {end_lbl}")
            self.loop_stack.append((end_lbl, step_lbl))
            self._gen_stmt(st.body)
            self.loop_stack.pop()
            self._emit(f"{step_lbl}:")
            if st.step is not None:
                self._gen_stmt(st.step)
            self._emit(f"j {top_lbl}")
            self._emit(f"{end_lbl}:")
            self.scopes.pop()
            return

        if isinstance(st, FnMatchStmt):
            self._gen_match(st)
            return

        if isinstance(st, FnBreakStmt):
            if not self.loop_stack:
                raise MidwayError("E804", st.loc, "'break' outside a loop")
            self._emit(f"j {self.loop_stack[-1][0]}", st.loc)
            return

        if isinstance(st, FnContinueStmt):
            if not self.loop_stack:
                raise MidwayError("E804", st.loc, "'continue' outside a loop")
            self._emit(f"j {self.loop_stack[-1][1]}", st.loc)
            return

        if isinstance(st, FnReturnStmt):
            if self.fn_type.ret is None:
                if st.value is not None:
                    raise MidwayError("E803", st.loc, "void function cannot return a value")
                self._emit(f"j {self.epilogue_lbl}", st.loc)
                return
            if st.value is None:
                raise MidwayError("E803", st.loc, "non-void function must return a value")
            rty = self._gen_expr(st.value, self.fn_type.ret)
            if not is_assignable(rty, self.fn_type.ret):
                raise MidwayError("E803", st.loc, f"return type mismatch: expected {self.fn_type.ret}, got {rty}")
            self._emit("mv a0, t0", st.loc)
            self._emit(f"j {self.epilogue_lbl}")
            return

        if isinstance(st, FnAssignStmt):
            self._gen_assign(st)
            return

        if isinstance(st, FnExprStmt):
            self._gen_expr(st.expr, None)
            return

        raise MidwayError("E200", st.loc, f"unsupported statement {type(st).__name__}")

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
                off = self._alloc_slot(ty.size, ty.align)
                self._bind_local(st.name, _LocalVar(st.name, ty, off, st.loc), st.loc)
                self._gen_struct_lit_into_slot(ty, st.init, off)
                return
            if self._is_untyped_int_expr(st.init) or isinstance(st.init, FnNullLit):
                raise MidwayError("E811", st.loc, "let with untyped initializer requires type annotation")
            rty = self._gen_expr(st.init, None)
            if isinstance(rty, TStruct):
                raise MidwayError("E707", st.loc, "struct cannot be copied by value")
            off = self._alloc_slot(rty.size, rty.align)
            self._bind_local(st.name, _LocalVar(st.name, rty, off, st.loc), st.loc)
            self._emit_store_fp("t0", off, rty)
            return

        # Explicit type annotation
        ty = self._resolve_type(st.type_expr)
        off = self._alloc_slot(ty.size, ty.align)
        self._bind_local(st.name, _LocalVar(st.name, ty, off, st.loc), st.loc)

        if st.init is None:
            return
        if isinstance(ty, TStruct):
            if not isinstance(st.init, FnStructLitExpr):
                raise MidwayError("E707", st.loc, "struct must be initialized with a struct literal")
            self._gen_struct_lit_into_slot(ty, st.init, off)
            return
        if isinstance(ty, TArray):
            raise MidwayError("E702", st.loc, "array initialization not supported in let")
        rty = self._gen_expr(st.init, ty)
        if not is_assignable(rty, ty):
            raise MidwayError("E702", st.loc, f"type mismatch in let: expected {ty}, got {rty}")
        self._emit_store_fp("t0", off, ty)

    def _gen_struct_lit_into_slot(self, ts: TStruct, lit: FnStructLitExpr, base_fp_off: int) -> None:
        lit_ty = self.compiler._resolve_type_expr(
            NamedTypeExpr(lit.type_path, lit.loc), self.env, allow_void=False, require_complete=True
        )
        if lit_ty is not ts:
            raise MidwayError("E702", lit.loc, f"struct literal type mismatch: expected {ts}, got {lit_ty}")

        provided: dict[str, FnExpr] = {}
        for sf in lit.fields:
            if sf.name not in ts.field_map:
                raise MidwayError("E706", sf.loc, f"unknown field {sf.name!r} on {ts.name}")
            if sf.name in provided:
                raise MidwayError("E706", sf.loc, f"duplicate field {sf.name!r}")
            provided[sf.name] = sf.value
        if not lit.has_dotdot and len(provided) != len(ts.fields):
            raise MidwayError("E708", lit.loc, f"missing fields in {ts.name} literal without '..'")

        self._init_struct_slot(ts, provided, base_fp_off, lit.loc)

    def _init_struct_slot(
        self, ts: TStruct, provided: dict[str, FnExpr], base_fp_off: int, loc: SourceLoc
    ) -> None:
        for rf in ts.fields:
            foff = base_fp_off + rf.offset
            if rf.name in provided:
                if isinstance(rf.ty, TStruct):
                    val_expr = provided[rf.name]
                    if not isinstance(val_expr, FnStructLitExpr):
                        raise MidwayError("E707", val_expr.loc, "nested struct field requires struct literal")
                    self._gen_struct_lit_into_slot(rf.ty, val_expr, foff)
                else:
                    vty = self._gen_expr(provided[rf.name], rf.ty)
                    if not is_assignable(vty, rf.ty):
                        raise MidwayError("E702", provided[rf.name].loc, f"field {rf.name!r} type mismatch")
                    self._emit_store_fp("t0", foff, rf.ty)
            elif rf.default_expr is not None:
                # Evaluate @struct compile-time default expression
                self._emit_outer_default_into_slot(rf.ty, rf.default_expr, rf.default_env or self.env, foff, loc)
            elif isinstance(rf.ty, TStruct):
                self._init_struct_slot(rf.ty, {}, foff, loc)
            elif isinstance(rf.ty, TArray):
                self._zero_slot(foff, rf.ty.size)
            else:
                self._emit_store_fp("zero", foff, rf.ty)

    def _emit_outer_default_into_slot(
        self, ty: MType, expr: CoreExpr, env: Any, fp_off: int, loc: SourceLoc
    ) -> None:
        lowered = self.compiler._lower_expr(expr, env, self.multi)
        self._emit(f"li t0, {lowered}", loc)
        self._emit_store_fp("t0", fp_off, ty)

    def _zero_slot(self, base_fp_off: int, size: int) -> None:
        for off in range(0, size, 4):
            rem = size - off
            if rem >= 4:
                self._emit_store_fp("zero", base_fp_off + off, TPrim("u32"))
            else:
                for b in range(rem):
                    self._emit_store_fp("zero", base_fp_off + off + b, TPrim("u8"))

    def _gen_match(self, st: FnMatchStmt) -> None:
        sty = self._gen_expr(st.scrutinee, None)
        if not (isinstance(sty, TPrim) and (sty.is_int or sty.name == "bool")):
            raise MidwayError("E806", st.scrutinee.loc, f"invalid match scrutinee type {sty}")

        scrut_slot = self._alloc_temp()
        self._emit_store_fp("t0", scrut_slot, TPrim("u32"))

        end_lbl = self._new_label("endmatch")
        arm_labels = [self._new_label("arm") for _ in st.arms]
        default_lbl: str | None = None
        seen_vals: set[int] = set()

        for arm, albl in zip(st.arms, arm_labels):
            if arm.patterns is None:
                if default_lbl is not None:
                    raise MidwayError("E806", arm.loc, "duplicate '_' match arm")
                default_lbl = albl
                continue
            for pat in arm.patterns:
                if sty.name == "bool":
                    if not isinstance(pat, FnBoolLit):
                        raise MidwayError("E806", pat.loc, "bool match requires true/false pattern")
                    pval = 1 if pat.value else 0
                else:
                    if isinstance(pat, FnBoolLit):
                        raise MidwayError("E806", pat.loc, "bool pattern in integer match")
                    pval = self._try_eval_const(pat)
                    if pval is None:
                        raise MidwayError("E806", pat.loc, "match pattern must be a compile-time constant")
                    lo, hi = int_range(sty)
                    if pval < lo or pval > hi:
                        raise MidwayError("E609", pat.loc, f"match pattern {pval} out of range for {sty}")
                if pval in seen_vals:
                    raise MidwayError("E806", pat.loc, f"duplicate match pattern {pval}")
                seen_vals.add(pval)
                self._emit_load_fp("t0", scrut_slot, TPrim("u32"))
                self._emit(f"li t1, {pval}", pat.loc)
                self._emit(f"beq t0, t1, {albl}")

        self._emit(f"j {default_lbl if default_lbl is not None else end_lbl}")

        for arm, albl in zip(st.arms, arm_labels):
            self._emit(f"{albl}:")
            self._gen_stmt(arm.body)
            self._emit(f"j {end_lbl}")

        self._emit(f"{end_lbl}:")
        self._free_temp(scrut_slot)

    def _gen_assign(self, st: FnAssignStmt) -> None:
        if isinstance(st.rhs, FnStructLitExpr):
            raise MidwayError("E708", st.rhs.loc, "struct literal only valid in let or @static initializer")

        # Evaluate LHS address ONCE
        lty = self._gen_addr(st.lhs)
        if isinstance(lty, TStruct):
            raise MidwayError("E707", st.loc, "structs cannot be assigned by value")
        if isinstance(lty, TArray):
            raise MidwayError("E807", st.loc, "cannot assign to array")

        addr_slot = self._alloc_temp()
        self._emit_store_fp("t0", addr_slot, TPrim("u32"))

        if st.op == "=":
            rty = self._gen_expr(st.rhs, lty)
            if not is_assignable(rty, lty):
                raise MidwayError("E702", st.loc, f"assignment type mismatch: expected {lty}, got {rty}")
            self._emit_load_fp("t1", addr_slot, TPrim("u32"))
            self._emit(f"{self._store_op(lty)} t0, 0(t1)", st.loc)
            self._free_temp(addr_slot)
            return

        # Compound assignment: op=
        base_op = st.op[:-1]
        # Load current LHS value into a temp slot
        self._emit_load_fp("t1", addr_slot, TPrim("u32"))
        self._emit(f"{self._load_op(lty)} t0, 0(t1)", st.loc)
        lhs_val_slot = self._alloc_temp()
        self._emit_store_fp("t0", lhs_val_slot, TPrim("u32"))

        # Pointer += / -=
        if isinstance(lty, TPtr):
            if base_op not in ("+", "-") or (isinstance(lty.inner, TPrim) and lty.inner.name == "void"):
                raise MidwayError("E808", st.loc, f"invalid pointer compound op {st.op}")
            rty = self._gen_expr(st.rhs, TPrim("u32") if self._is_untyped_int_expr(st.rhs) else None)
            if not (isinstance(rty, TPrim) and rty.name in ("u32", "i32")):
                raise MidwayError("E702", st.rhs.loc, f"pointer offset must be u32 or i32, got {rty}")
            self._emit_scale_ptr_offset("t0", lty.inner.size)
            self._emit("mv t1, t0")
            self._emit_load_fp("t0", lhs_val_slot, TPrim("u32"))
            self._emit("add t0, t0, t1" if base_op == "+" else "sub t0, t0, t1")
            self._emit_load_fp("t1", addr_slot, TPrim("u32"))
            self._emit("sw t0, 0(t1)", st.loc)
            self._free_temp(lhs_val_slot)
            self._free_temp(addr_slot)
            return

        if not (isinstance(lty, TPrim) and lty.is_int):
            raise MidwayError("E702", st.loc, f"compound assignment {st.op} requires integer type")

        if base_op in ("<<", ">>"):
            rty = self._gen_expr(st.rhs, TPrim("u32") if self._is_untyped_int_expr(st.rhs) else None)
            if not (isinstance(rty, TPrim) and rty.is_unsigned):
                raise MidwayError("E702", st.rhs.loc, f"shift amount must be unsigned int, got {rty}")
        else:
            rty = self._gen_expr(st.rhs, lty)
            if rty != lty:
                raise MidwayError("E702", st.loc, f"type mismatch in {st.op}: expected {lty}, got {rty}")

        self._emit("mv t1, t0")
        self._emit_load_fp("t0", lhs_val_slot, TPrim("u32"))
        self._emit_int_binop(base_op, lty, st.loc)
        self._emit_load_fp("t1", addr_slot, TPrim("u32"))
        self._emit(f"{self._store_op(lty)} t0, 0(t1)", st.loc)
        self._free_temp(lhs_val_slot)
        self._free_temp(addr_slot)

    # --- Address & Expression Codegen ---

    def _gen_addr(self, expr: FnExpr) -> MType:
        """Compute address of an lvalue into `t0` and return its type."""
        if isinstance(expr, FnPathExpr):
            if not expr.rooted and len(expr.parts) == 1:
                loc_sym = self._lookup_local(expr.parts[0])
                if isinstance(loc_sym, _LocalVar):
                    self._emit_fp_addr("t0", loc_sym.fp_offset)
                    return loc_sym.ty
                if isinstance(loc_sym, _LocalStatic):
                    self._emit(f"la t0, {loc_sym.label}", expr.loc)
                    return loc_sym.ty
                if isinstance(loc_sym, _LocalConst):
                    raise MidwayError("E807", expr.loc, f"cannot take address of or assign to const {loc_sym.name!r}")

            from .compiler import ConstSym, StaticSym

            sym = self.compiler._resolve_symbol_raw(PathExpr(expr.rooted, expr.parts, expr.loc), self.env)
            if isinstance(sym, StaticSym):
                cpath = self.compiler._lower_path(PathExpr(expr.rooted, expr.parts, expr.loc), self.env, self.multi)
                self._emit(f"la t0, {cpath}", expr.loc)
                return self.compiler._resolve_static_type(sym)
            if isinstance(sym, ConstSym):
                raise MidwayError("E807", expr.loc, f"cannot take address of or assign to @const {sym.name!r}")
            raise MidwayError("E807", expr.loc, "expression is not an lvalue")

        if isinstance(expr, FnUnaryExpr) and expr.op == "*":
            pty = self._gen_expr(expr.operand, None)
            if not isinstance(pty, TPtr) or (isinstance(pty.inner, TPrim) and pty.inner.name == "void"):
                raise MidwayError("E808", expr.loc, f"cannot dereference {pty}")
            return pty.inner

        if isinstance(expr, FnIndexExpr):
            bty = self._gen_expr(expr.base, None)
            if not isinstance(bty, TPtr) or (isinstance(bty.inner, TPrim) and bty.inner.name == "void"):
                raise MidwayError("E808", expr.loc, f"cannot index {bty}")
            base_slot = self._alloc_temp()
            self._emit_store_fp("t0", base_slot, TPrim("u32"))
            ity = self._gen_expr(expr.index, TPrim("u32") if self._is_untyped_int_expr(expr.index) else None)
            if not (isinstance(ity, TPrim) and ity.name in ("u32", "i32")):
                raise MidwayError("E702", expr.index.loc, f"array index must be u32 or i32, got {ity}")
            self._emit_scale_ptr_offset("t0", bty.inner.size)
            self._emit_load_fp("t1", base_slot, TPrim("u32"))
            self._emit("add t0, t1, t0", expr.loc)
            self._free_temp(base_slot)
            return bty.inner

        if isinstance(expr, FnFieldExpr):
            # Base can be either a TStruct lvalue OR a *TStruct expression (auto-deref)
            bty = self._gen_struct_base_addr(expr.base)
            if not isinstance(bty, TStruct):
                raise MidwayError("E702", expr.loc, f"field access on non-struct type {bty}")
            if expr.field not in bty.field_map:
                raise MidwayError("E706", expr.loc, f"unknown field {expr.field!r} on {bty.name}")
            rf = bty.field_map[expr.field]
            if rf.offset != 0:
                if rf.offset <= 2047:
                    self._emit(f"addi t0, t0, {rf.offset}", expr.loc)
                else:
                    self._emit(f"li t1, {rf.offset}", expr.loc)
                    self._emit("add t0, t0, t1")
            return rf.ty

        raise MidwayError("E807", expr.loc, "expression is not an lvalue")

    def _gen_struct_base_addr(self, base: FnExpr) -> MType:
        # Try evaluating as lvalue if it's a struct, or as expression if it's *Struct
        try_lval = isinstance(base, (FnPathExpr, FnFieldExpr, FnIndexExpr)) or (
            isinstance(base, FnUnaryExpr) and base.op == "*"
        )
        if try_lval:
            bty = self._gen_addr(base)
            if isinstance(bty, TStruct):
                return bty
            if isinstance(bty, TPtr) and isinstance(bty.inner, TStruct):
                # Auto-deref pointer stored at lvalue address
                self._emit("lw t0, 0(t0)", base.loc)
                return bty.inner
            return bty
        bty = self._gen_expr(base, None)
        if isinstance(bty, TPtr) and isinstance(bty.inner, TStruct):
            return bty.inner
        return bty

    def _emit_scale_ptr_offset(self, reg: str, elem_size: int) -> None:
        if elem_size == 1:
            return
        if (elem_size & (elem_size - 1)) == 0:
            shift = elem_size.bit_length() - 1
            self._emit(f"slli {reg}, {reg}, {shift}")
        else:
            self._emit(f"li t2, {elem_size}")
            self._emit(f"mul {reg}, {reg}, t2")

    def _gen_expr(self, expr: FnExpr, expected: MType | None) -> MType:
        if isinstance(expr, FnStructLitExpr):
            raise MidwayError("E708", expr.loc, "struct literal only valid in let or @static initializer")

        if isinstance(expr, FnIntLit):
            val = _s64(expr.value)
            target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("i32")
            lo, hi = int_range(target)
            if val < lo or val > hi:
                raise MidwayError("E609", expr.loc, f"{val} out of range for {target}")
            self._emit(f"li t0, {val}", expr.loc)
            return target

        if isinstance(expr, FnBoolLit):
            self._emit(f"li t0, {1 if expr.value else 0}", expr.loc)
            return TPrim("bool")

        if isinstance(expr, FnNullLit):
            self._emit("li t0, 0", expr.loc)
            if isinstance(expected, (TPtr, TFn)):
                return expected
            return TPtr(TPrim("void"))

        if isinstance(expr, FnStrLit):
            lbl = self._new_label("str")
            self.pool_strings.append((lbl, expr.value))
            self._emit(f"la t0, {lbl}", expr.loc)
            return TPtr(TPrim("u8"))

        if isinstance(expr, FnSizeofExpr):
            ty = self._resolve_sizeof(expr)
            val = ty.align if expr.is_alignof else ty.size
            target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("u32")
            lo, hi = int_range(target)
            if val < lo or val > hi:
                raise MidwayError("E609", expr.loc, f"{val} out of range for {target}")
            self._emit(f"li t0, {val}", expr.loc)
            return target

        if isinstance(expr, FnOffsetofExpr):
            val = self.compiler._resolve_offsetof(expr.type_arg, expr.fields, self.env, expr.loc)
            target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("u32")
            lo, hi = int_range(target)
            if val < lo or val > hi:
                raise MidwayError("E609", expr.loc, f"{val} out of range for {target}")
            self._emit(f"li t0, {val}", expr.loc)
            return target

        if isinstance(expr, FnPathExpr):
            return self._gen_path_expr(expr, expected)

        if isinstance(expr, FnUnaryExpr):
            return self._gen_unary(expr, expected)

        if isinstance(expr, FnBinaryExpr):
            return self._gen_binary(expr, expected)

        if isinstance(expr, FnCallExpr):
            return self._gen_call(expr)

        if isinstance(expr, FnIndexExpr):
            ety = self._gen_addr(expr)
            if isinstance(ety, TArray):
                return TPtr(ety.elem)
            if isinstance(ety, TStruct):
                return ety
            self._emit(f"{self._load_op(ety)} t0, 0(t0)", expr.loc)
            return ety

        if isinstance(expr, FnFieldExpr):
            fty = self._gen_addr(expr)
            if isinstance(fty, TArray):
                return TPtr(fty.elem)
            if isinstance(fty, TStruct):
                return fty
            self._emit(f"{self._load_op(fty)} t0, 0(t0)", expr.loc)
            return fty

        if isinstance(expr, FnConvertExpr):
            return self._gen_convert(expr)

        if isinstance(expr, FnNewExpr):
            return self._gen_new(expr)

        raise MidwayError("E200", expr.loc, f"unsupported expression {type(expr).__name__}")

    def _gen_path_expr(self, expr: FnPathExpr, expected: MType | None) -> MType:
        if not expr.rooted and len(expr.parts) == 1:
            loc_sym = self._lookup_local(expr.parts[0])
            if isinstance(loc_sym, _LocalVar):
                if isinstance(loc_sym.ty, TArray):
                    self._emit_fp_addr("t0", loc_sym.fp_offset)
                    return TPtr(loc_sym.ty.elem)
                if isinstance(loc_sym.ty, TStruct):
                    self._emit_fp_addr("t0", loc_sym.fp_offset)
                    return loc_sym.ty
                self._emit_load_fp("t0", loc_sym.fp_offset, loc_sym.ty)
                return loc_sym.ty
            if isinstance(loc_sym, _LocalConst):
                if loc_sym.ty is not None:
                    self._emit(f"li t0, {loc_sym.val}", expr.loc)
                    return loc_sym.ty
                target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("i32")
                lo, hi = int_range(target)
                if loc_sym.val < lo or loc_sym.val > hi:
                    raise MidwayError("E609", expr.loc, f"{loc_sym.val} out of range for {target}")
                self._emit(f"li t0, {loc_sym.val}", expr.loc)
                return target
            if isinstance(loc_sym, _LocalStatic):
                self._emit(f"la t0, {loc_sym.label}", expr.loc)
                if isinstance(loc_sym.ty, TArray):
                    return TPtr(loc_sym.ty.elem)
                if isinstance(loc_sym.ty, TStruct):
                    return loc_sym.ty
                self._emit(f"{self._load_op(loc_sym.ty)} t0, 0(t0)", expr.loc)
                return loc_sym.ty

        # Outer scope symbol
        from .compiler import AsmFnSym, ConstSym, FnSym, LabelSym, StaticSym

        cpath_ast = PathExpr(expr.rooted, expr.parts, expr.loc)
        # Reserved scope properties (::start, ::end, ::size) -> untyped layout const -> u32
        if len(expr.parts) >= 2 and expr.parts[-1] in ("start", "end", "size"):
            cpath = self.compiler._lower_path(cpath_ast, self.env, self.multi)
            self._emit(f"li t0, {cpath}", expr.loc)
            return TPrim("u32")

        sym = self.compiler._resolve_symbol_raw(cpath_ast, self.env)
        cpath = self.compiler._lower_path(cpath_ast, self.env, self.multi)

        if isinstance(sym, ConstSym):
            if sym.resolved_type is not None:
                self._emit(f"li t0, {cpath}", expr.loc)
                return sym.resolved_type
            tval = self.compiler._eval_type_const(sym)
            if tval is not None:
                target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("i32")
                lo, hi = int_range(target)
                if tval < lo or tval > hi:
                    raise MidwayError("E609", expr.loc, f"{tval} out of range for {target}")
                self._emit(f"li t0, {tval}", expr.loc)
                return target
            # Untyped layout-dependent @const has concrete type u32 inside @fn
            self._emit(f"li t0, {cpath}", expr.loc)
            return TPrim("u32")

        if isinstance(sym, StaticSym):
            ty = self.compiler._resolve_static_type(sym)
            self._emit(f"la t0, {cpath}", expr.loc)
            if isinstance(ty, TArray):
                return TPtr(ty.elem)
            if isinstance(ty, TStruct):
                return ty
            self._emit(f"{self._load_op(ty)} t0, 0(t0)", expr.loc)
            return ty

        if isinstance(sym, (FnSym, AsmFnSym)):
            assert sym.fn_type is not None
            self._emit(f"la t0, {cpath}", expr.loc)
            return sym.fn_type

        if isinstance(sym, LabelSym):
            self._emit(f"la t0, {cpath}", expr.loc)
            return TPtr(TPrim("void"))

        raise MidwayError("E304", expr.loc, "::".join(expr.parts))

    def _gen_unary(self, expr: FnUnaryExpr, expected: MType | None) -> MType:
        if expr.op == "&":
            # Reject &arr explicitly with [E713]
            if isinstance(expr.operand, FnPathExpr):
                if not expr.operand.rooted and len(expr.operand.parts) == 1:
                    loc_sym = self._lookup_local(expr.operand.parts[0])
                    if isinstance(loc_sym, (_LocalVar, _LocalStatic)) and isinstance(loc_sym.ty, TArray):
                        raise MidwayError("E713", expr.loc, "cannot take &arr on fixed-size array")
            lty = self._gen_addr(expr.operand)
            if isinstance(lty, TArray):
                raise MidwayError("E713", expr.loc, "cannot take &arr on fixed-size array")
            return TPtr(lty)

        if expr.op == "*":
            pty = self._gen_expr(expr.operand, None)
            if not isinstance(pty, TPtr) or (isinstance(pty.inner, TPrim) and pty.inner.name == "void"):
                raise MidwayError("E808", expr.loc, f"cannot dereference {pty}")
            if isinstance(pty.inner, TStruct):
                return pty.inner
            self._emit(f"{self._load_op(pty.inner)} t0, 0(t0)", expr.loc)
            return pty.inner

        if expr.op == "-":
            if self._is_untyped_int_expr(expr.operand):
                cval = self._try_eval_const(expr)
                assert cval is not None
                target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("i32")
                if target.is_unsigned:
                    raise MidwayError("E809", expr.loc, "unary '-' not allowed on unsigned type")
                lo, hi = int_range(target)
                if cval < lo or cval > hi:
                    raise MidwayError("E609", expr.loc, f"{cval} out of range for {target}")
                self._emit(f"li t0, {cval}", expr.loc)
                return target
            oty = self._gen_expr(expr.operand, expected)
            if not (isinstance(oty, TPrim) and oty.is_int):
                raise MidwayError("E702", expr.loc, f"unary '-' requires integer, got {oty}")
            if oty.is_unsigned:
                raise MidwayError("E809", expr.loc, f"unary '-' not allowed on unsigned {oty}")
            self._emit("neg t0, t0", expr.loc)
            self._mask_narrow("t0", oty)
            return oty

        if expr.op == "+":
            oty = self._gen_expr(expr.operand, expected)
            if not (isinstance(oty, TPrim) and oty.is_int):
                raise MidwayError("E702", expr.loc, f"unary '+' requires integer, got {oty}")
            return oty

        if expr.op == "~":
            oty = self._gen_expr(expr.operand, expected)
            if not (isinstance(oty, TPrim) and oty.is_int):
                raise MidwayError("E702", expr.loc, f"unary '~' requires integer, got {oty}")
            self._emit("not t0, t0", expr.loc)
            self._mask_narrow("t0", oty)
            return oty

        if expr.op == "!":
            oty = self._gen_expr(expr.operand, TPrim("bool"))
            if oty != TPrim("bool"):
                raise MidwayError("E702", expr.loc, f"unary '!' requires bool, got {oty}")
            self._emit("seqz t0, t0", expr.loc)
            return TPrim("bool")

        raise MidwayError("E200", expr.loc, f"unknown unary op {expr.op}")

    def _gen_binary(self, expr: FnBinaryExpr, expected: MType | None) -> MType:
        op = expr.op

        # Short-circuiting logical && and ||
        if op == "&&":
            done_lbl = self._new_label("and_end")
            lty = self._gen_expr(expr.left, TPrim("bool"))
            if lty != TPrim("bool"):
                raise MidwayError("E702", expr.loc, f"'&&' requires bool, got {lty}")
            self._emit(f"beqz t0, {done_lbl}", expr.loc)
            rty = self._gen_expr(expr.right, TPrim("bool"))
            if rty != TPrim("bool"):
                raise MidwayError("E702", expr.loc, f"'&&' requires bool, got {rty}")
            self._emit(f"{done_lbl}:")
            return TPrim("bool")

        if op == "||":
            done_lbl = self._new_label("or_end")
            lty = self._gen_expr(expr.left, TPrim("bool"))
            if lty != TPrim("bool"):
                raise MidwayError("E702", expr.loc, f"'||' requires bool, got {lty}")
            self._emit(f"bnez t0, {done_lbl}", expr.loc)
            rty = self._gen_expr(expr.right, TPrim("bool"))
            if rty != TPrim("bool"):
                raise MidwayError("E702", expr.loc, f"'||' requires bool, got {rty}")
            self._emit(f"{done_lbl}:")
            return TPrim("bool")

        # Determine operand types when one side is untyped int or null
        l_untyped = self._is_untyped_int_expr(expr.left)
        r_untyped = self._is_untyped_int_expr(expr.right)
        l_null = isinstance(expr.left, FnNullLit)
        r_null = isinstance(expr.right, FnNullLit)

        # Evaluate LHS first (strict left-to-right order)
        if l_untyped and not r_untyped:
            # Peek RHS type or infer after? For untyped pure literal, no side effects,
            # so evaluate RHS? No: pure untyped expr has zero side effects!
            # We can evaluate RHS first ONLY when LHS is pure untyped, OR evaluate LHS with inferred expected.
            pass

        if l_untyped and r_untyped:
            target = expected if (isinstance(expected, TPrim) and expected.is_int) else TPrim("i32")
            lty = self._gen_expr(expr.left, target)
            lslot = self._alloc_temp()
            self._emit_store_fp("t0", lslot, TPrim("u32"))
            rty = self._gen_expr(expr.right, TPrim("u32") if op in ("<<", ">>") else target)
        elif l_untyped and not r_untyped:
            # LHS is a pure compile-time untyped int -> no side effects; evaluate RHS to get sibling type
            rty = self._gen_expr(expr.right, None)
            rslot = self._alloc_temp()
            self._emit_store_fp("t0", rslot, TPrim("u32"))
            lty = self._gen_expr(expr.left, rty if (isinstance(rty, TPrim) and rty.is_int) else expected)
            self._emit_load_fp("t1", rslot, TPrim("u32"))
            self._free_temp(rslot)
            return self._finish_binary(op, lty, rty, expr.loc)
        elif l_null and not r_null:
            rty = self._gen_expr(expr.right, None)
            self._emit("mv t1, t0")
            self._emit("li t0, 0", expr.left.loc)
            return self._finish_binary(op, rty, rty, expr.loc)
        else:
            lty = self._gen_expr(expr.left, expected if op not in ("==", "!=", "<", "<=", ">", ">=") else None)
            lslot = self._alloc_temp()
            self._emit_store_fp("t0", lslot, TPrim("u32"))
            if op in ("<<", ">>"):
                r_exp: MType | None = TPrim("u32") if r_untyped else None
            elif isinstance(lty, TPtr) and op in ("+", "-"):
                r_exp = TPrim("u32") if r_untyped else None
            else:
                r_exp = lty if (r_untyped or r_null) else None
            rty = self._gen_expr(expr.right, r_exp)

        self._emit("mv t1, t0")
        self._emit_load_fp("t0", lslot, TPrim("u32"))
        self._free_temp(lslot)
        return self._finish_binary(op, lty, rty, expr.loc)

    def _finish_binary(self, op: str, lty: MType, rty: MType, loc: SourceLoc) -> MType:
        # Pointer arithmetic: p + off, p - off, p1 - p2
        if isinstance(lty, TPtr) and op in ("+", "-"):
            if isinstance(lty.inner, TPrim) and lty.inner.name == "void":
                raise MidwayError("E808", loc, "cannot do arithmetic on *void")
            if op == "-" and isinstance(rty, TPtr):
                if lty != rty:
                    raise MidwayError("E808", loc, f"pointer subtraction type mismatch: {lty} vs {rty}")
                self._emit("sub t0, t0, t1", loc)
                sz = lty.inner.size
                if sz > 1:
                    if (sz & (sz - 1)) == 0:
                        self._emit(f"srai t0, t0, {sz.bit_length() - 1}")
                    else:
                        self._emit(f"li t2, {sz}")
                        self._emit("div t0, t0, t2")
                return TPrim("i32")
            if not (isinstance(rty, TPrim) and rty.name in ("u32", "i32")):
                raise MidwayError("E702", loc, f"pointer offset must be u32 or i32, got {rty}")
            self._emit_scale_ptr_offset("t1", lty.inner.size)
            self._emit("add t0, t0, t1" if op == "+" else "sub t0, t0, t1", loc)
            return lty

        # Comparisons
        if op in ("==", "!=", "<", "<=", ">", ">="):
            if isinstance(lty, (TPtr, TFn)) or isinstance(rty, (TPtr, TFn)):
                if op in ("==", "!="):
                    if not is_ptr_eq_compatible(lty, rty):
                        raise MidwayError("E808", loc, f"cannot compare {lty} with {rty}")
                else:
                    if lty != rty:
                        raise MidwayError("E808", loc, f"cannot compare {lty} with {rty}")
                    if isinstance(lty, TFn):
                        raise MidwayError("E808", loc, "ordering comparison not allowed on function pointers")
                self._emit_cmp(op, signed=False, loc=loc)
                return TPrim("bool")
            if lty != rty:
                raise MidwayError("E702", loc, f"comparison type mismatch: {lty} vs {rty}")
            if isinstance(lty, TPrim) and lty.name == "bool":
                if op not in ("==", "!="):
                    raise MidwayError("E702", loc, f"operator {op!r} not valid on bool")
                self._emit_cmp(op, signed=False, loc=loc)
                return TPrim("bool")
            if not (isinstance(lty, TPrim) and lty.is_int):
                raise MidwayError("E702", loc, f"cannot compare {lty}")
            self._emit_cmp(op, signed=lty.is_signed, loc=loc)
            return TPrim("bool")

        # Shifts
        if op in ("<<", ">>"):
            if not (isinstance(lty, TPrim) and lty.is_int):
                raise MidwayError("E702", loc, f"shift LHS must be integer, got {lty}")
            if not (isinstance(rty, TPrim) and rty.is_unsigned):
                raise MidwayError("E702", loc, f"shift RHS must be unsigned integer, got {rty}")
            self._emit_int_binop(op, lty, loc)
            return lty

        # Integer arithmetic / bitwise
        if lty != rty:
            raise MidwayError("E702", loc, f"binary op {op!r} type mismatch: {lty} vs {rty}")
        if not (isinstance(lty, TPrim) and lty.is_int):
            raise MidwayError("E702", loc, f"binary op {op!r} requires integer, got {lty}")
        self._emit_int_binop(op, lty, loc)
        return lty

    def _emit_int_binop(self, op: str, ty: TPrim, loc: SourceLoc) -> None:
        if op == "+":
            self._emit("add t0, t0, t1", loc)
            self._mask_narrow("t0", ty)
        elif op == "-":
            self._emit("sub t0, t0, t1", loc)
            self._mask_narrow("t0", ty)
        elif op == "*":
            self._emit("mul t0, t0, t1", loc)
            self._mask_narrow("t0", ty)
        elif op == "/":
            self._emit("div t0, t0, t1" if ty.is_signed else "divu t0, t0, t1", loc)
            self._mask_narrow("t0", ty)
        elif op == "%":
            self._emit("rem t0, t0, t1" if ty.is_signed else "remu t0, t0, t1", loc)
            self._mask_narrow("t0", ty)
        elif op == "&":
            self._emit("and t0, t0, t1", loc)
        elif op == "|":
            self._emit("or t0, t0, t1", loc)
        elif op == "^":
            self._emit("xor t0, t0, t1", loc)
        elif op == "<<":
            self._emit("sll t0, t0, t1", loc)
            self._mask_narrow("t0", ty)
        elif op == ">>":
            self._emit("sra t0, t0, t1" if ty.is_signed else "srl t0, t0, t1", loc)
        else:
            raise MidwayError("E200", loc, f"unknown integer op {op}")

    def _emit_cmp(self, op: str, signed: bool, loc: SourceLoc) -> None:
        if op == "==":
            self._emit("sub t0, t0, t1", loc)
            self._emit("seqz t0, t0")
        elif op == "!=":
            self._emit("sub t0, t0, t1", loc)
            self._emit("snez t0, t0")
        elif op == "<":
            self._emit("slt t0, t0, t1" if signed else "sltu t0, t0, t1", loc)
        elif op == ">":
            self._emit("slt t0, t1, t0" if signed else "sltu t0, t1, t0", loc)
        elif op == "<=":
            self._emit("slt t0, t1, t0" if signed else "sltu t0, t1, t0", loc)
            self._emit("xori t0, t0, 1")
        elif op == ">=":
            self._emit("slt t0, t0, t1" if signed else "sltu t0, t0, t1", loc)
            self._emit("xori t0, t0, 1")

    def _gen_call(self, expr: FnCallExpr) -> MType:
        # Check for direct call to @fn / @asm_fn first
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

        callee_slot: int | None = None
        if direct_target is None:
            cty = self._gen_expr(expr.callee, None)
            if not isinstance(cty, TFn):
                raise MidwayError("E812", expr.loc, f"call target is not a function: {cty}")
            fn_ty = cty
            callee_slot = self._alloc_temp()
            self._emit_store_fp("t0", callee_slot, TPrim("u32"))

        assert fn_ty is not None
        if len(expr.args) != len(fn_ty.params):
            raise MidwayError(
                "E802",
                expr.loc,
                f"expected {len(fn_ty.params)} arg(s), got {len(expr.args)}",
            )

        arg_slots: list[int] = []
        for arg_expr, pty in zip(expr.args, fn_ty.params):
            aty = self._gen_expr(arg_expr, pty)
            if not is_assignable(aty, pty):
                raise MidwayError("E802", arg_expr.loc, f"argument type mismatch: expected {pty}, got {aty}")
            slot = self._alloc_temp()
            self._emit_store_fp("t0", slot, TPrim("u32"))
            arg_slots.append(slot)

        for idx, slot in enumerate(arg_slots):
            self._emit_load_fp(f"a{idx}", slot, TPrim("u32"))

        if direct_target is not None:
            self._emit(f"call {direct_target}", expr.loc)
        else:
            assert callee_slot is not None
            self._emit_load_fp("t1", callee_slot, TPrim("u32"))
            self._emit("jalr ra, t1, 0", expr.loc)

        for slot in reversed(arg_slots):
            self._free_temp(slot)
        if callee_slot is not None:
            self._free_temp(callee_slot)

        if fn_ty.ret is not None:
            self._emit("mv t0, a0")
            return fn_ty.ret
        return TPrim("void")

    def _gen_new(self, expr: FnNewExpr) -> MType:
        ty = self._resolve_type(expr.elem_type)
        if isinstance(ty, TArray):
            raise MidwayError(
                "E702", expr.elem_type.loc, "array type not allowed in new(T); use new(elem, count)"
            )

        from .compiler import AsmFnSym, FnSym, StaticSym

        alloc_path = PathExpr(expr.scope_path.rooted, (*expr.scope_path.parts, "alloc"), expr.loc)
        sym = self.compiler._resolve_symbol_raw(alloc_path, self.env)
        fn_ty: TFn | None = None
        if isinstance(sym, (FnSym, AsmFnSym)):
            fn_ty = sym.fn_type
        elif isinstance(sym, StaticSym):
            st_ty = self.compiler._resolve_static_type(sym)
            if isinstance(st_ty, TFn):
                fn_ty = st_ty
        if fn_ty is None:
            raise MidwayError("E812", expr.loc, f"allocator {'::'.join(alloc_path.parts)!r} is not a function")
        if len(fn_ty.params) != 1 or fn_ty.params[0] != TPrim("u32"):
            raise MidwayError("E802", expr.loc, f"allocator 'alloc' must take (u32), got {fn_ty}")
        if fn_ty.ret != TPtr(TPrim("void")):
            raise MidwayError("E702", expr.loc, f"allocator 'alloc' must return *void, got {fn_ty.ret}")

        if expr.count is None:
            arg_expr: FnExpr = FnIntLit(ty.size, expr.loc)
        elif self._is_untyped_int_expr(expr.count):
            cval = self._try_eval_const(expr.count)
            assert cval is not None
            lo, hi = int_range(TPrim("u32"))
            if cval < lo or cval > hi:
                raise MidwayError("E609", expr.count.loc, f"new count {cval} out of range for u32")
            total = cval * ty.size
            if total < lo or total > hi:
                raise MidwayError("E609", expr.count.loc, f"new byte size {total} out of range for u32")
            arg_expr = FnIntLit(total, expr.count.loc)
        elif ty.size == 1:
            arg_expr = expr.count
        else:
            arg_expr = FnBinaryExpr("*", expr.count, FnIntLit(ty.size, expr.loc), expr.count.loc)

        self._gen_call(
            FnCallExpr(
                FnPathExpr(alloc_path.rooted, alloc_path.parts, expr.loc),
                (arg_expr,),
                expr.loc,
            )
        )
        return TPtr(ty)

    def _gen_convert(self, expr: FnConvertExpr) -> MType:
        op = expr.op
        if op == "ptr_to_u32":
            sty = self._gen_expr(expr.operand, None)
            if not isinstance(sty, (TPtr, TFn)):
                raise MidwayError("E810", expr.loc, f"ptr_to_u32 requires pointer, got {sty}")
            return TPrim("u32")

        assert expr.target_type is not None
        tty = self._resolve_type(expr.target_type)

        if op == "u32_to_ptr":
            if not isinstance(tty, (TPtr, TFn)):
                raise MidwayError("E810", expr.loc, f"u32_to_ptr target must be pointer, got {tty}")
            sty = self._gen_expr(expr.operand, TPrim("u32"))
            if sty != TPrim("u32"):
                raise MidwayError("E810", expr.loc, f"u32_to_ptr operand must be u32, got {sty}")
            return tty

        sty = self._gen_expr(expr.operand, None)

        if op == "zext":
            if not (isinstance(tty, TPrim) and tty.is_int):
                raise MidwayError("E810", expr.loc, f"zext target must be an integer, got {tty}")
            if isinstance(sty, TPrim) and sty.name == "bool":
                return tty
            if not (isinstance(sty, TPrim) and sty.is_unsigned and sty.size < tty.size):
                raise MidwayError("E810", expr.loc, f"invalid zext from {sty} to {tty}")
            return tty

        if op == "sext":
            if not (
                isinstance(tty, TPrim)
                and tty.is_signed
                and isinstance(sty, TPrim)
                and sty.is_signed
                and sty.size < tty.size
            ):
                raise MidwayError("E810", expr.loc, f"invalid sext from {sty} to {tty}")
            return tty

        if op == "trunc":
            if not (
                isinstance(tty, TPrim)
                and tty.is_int
                and isinstance(sty, TPrim)
                and sty.is_int
                and tty.is_signed == sty.is_signed
                and tty.size < sty.size
            ):
                raise MidwayError("E810", expr.loc, f"invalid trunc from {sty} to {tty}")
            self._mask_narrow("t0", tty)
            return tty

        if op == "bitcast":
            if isinstance(tty, TPrim) and tty.name in ("bool", "void"):
                raise MidwayError("E810", expr.loc, f"bitcast target cannot be {tty}")
            if isinstance(sty, TPrim) and sty.name in ("bool", "void"):
                raise MidwayError("E810", expr.loc, f"bitcast operand cannot be {sty}")
            if isinstance(tty, (TStruct, TArray)) or isinstance(sty, (TStruct, TArray)):
                raise MidwayError("E810", expr.loc, "bitcast not allowed on structs or arrays")
            if tty.size != sty.size:
                raise MidwayError("E810", expr.loc, f"bitcast width mismatch: {sty} -> {tty}")
            if isinstance(tty, TPrim) and tty.is_int and tty.size < 4:
                self._mask_narrow("t0", tty)
            return tty

        raise MidwayError("E810", expr.loc, f"unknown conversion {op}")

    # --- Structural Definite-Return Check ---

    def _definitely_returns(self, st: FnStmtNode) -> bool:
        if isinstance(st, FnReturnStmt):
            return True
        if isinstance(st, FnBlockStmt):
            return any(self._definitely_returns(s) for s in st.stmts)
        if isinstance(st, FnIfStmt):
            if st.else_stmt is None:
                return False
            return self._definitely_returns(st.then_blk) and self._definitely_returns(st.else_stmt)
        if isinstance(st, FnLoopStmt):
            return not self._has_top_level_break(st.body)
        if isinstance(st, FnMatchStmt):
            has_default = any(arm.patterns is None for arm in st.arms)
            # Also exhaustive if bool match covers both true and false
            bool_pats: set[bool] = set()
            for arm in st.arms:
                if arm.patterns is not None:
                    for p in arm.patterns:
                        if isinstance(p, FnBoolLit):
                            bool_pats.add(p.value)
            exhaustive = has_default or (True in bool_pats and False in bool_pats)
            return exhaustive and all(self._definitely_returns(arm.body) for arm in st.arms)
        return False

    def _has_top_level_break(self, st: FnStmtNode) -> bool:
        if isinstance(st, FnBreakStmt):
            return True
        if isinstance(st, (FnWhileStmt, FnForStmt, FnLoopStmt)):
            return False  # breaks inside nested loops target those inner loops
        if isinstance(st, FnBlockStmt):
            return any(self._has_top_level_break(s) for s in st.stmts)
        if isinstance(st, FnIfStmt):
            return self._has_top_level_break(st.then_blk) or (
                st.else_stmt is not None and self._has_top_level_break(st.else_stmt)
            )
        if isinstance(st, FnMatchStmt):
            return any(self._has_top_level_break(arm.body) for arm in st.arms)
        return False
