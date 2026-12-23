"""Midway Core AST-to-source pretty-printer for --emit-expanded (and Stage 2 --emit-core)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .parser import (
    AlignStmt,
    AssertStmt,
    BinaryExpr,
    BitsStmt,
    ConstStmt,
    Crc32Stmt,
    DataStmt,
    DisplaceStmt,
    Expr,
    ExprOperand,
    FillStmt,
    ImportStmt,
    IncbinStmt,
    InsnStmt,
    IntLit,
    LabelStmt,
    MemOperand,
    Operand,
    OutputStmt,
    PathExpr,
    PcExpr,
    PlaceStmt,
    ScopeStmt,
    StrLit,
    TernaryExpr,
    TextStmt,
    UnaryExpr,
    UseStmt,
)

if TYPE_CHECKING:
    from .assembler import Assembler, LexicalEnv, Scope


def escape_bytes(raw: bytes) -> str:
    """Format raw CP437 bytes as a pure 7-bit ASCII Midway string literal."""
    out = ['"']
    for b in raw:
        if b == 0x00:
            out.append("\\0")
        elif b == 0x08:
            out.append("\\b")
        elif b == 0x09:
            out.append("\\t")
        elif b == 0x0A:
            out.append("\\n")
        elif b == 0x0D:
            out.append("\\r")
        elif b == 0x22:
            out.append('\\"')
        elif b == 0x5C:
            out.append("\\\\")
        elif 0x20 <= b <= 0x7E:
            out.append(chr(b))
        else:
            out.append(f"\\x{b:02X}")
    out.append('"')
    return "".join(out)


def _scope_rooted_parts(sc: Scope) -> list[str] | None:
    """Return path segments from module root to `sc`, or None if any ancestor is anonymous."""
    parts: list[str] = []
    cur: Scope | None = sc
    while cur is not None and cur.parent is not None:
        if cur.name is None:
            return None
        parts.append(cur.name)
        cur = cur.parent
    parts.reverse()
    return parts


def format_expr(expr: Expr, env: LexicalEnv, top: bool = True) -> str:
    if isinstance(expr, IntLit):
        return str(expr.value)
    if isinstance(expr, StrLit):
        return escape_bytes(expr.value)
    if isinstance(expr, PcExpr):
        return "@pc"
    if isinstance(expr, PathExpr):
        return format_path(expr, env, top=top)
    if isinstance(expr, UnaryExpr):
        inner = format_expr(expr.operand, env, top=False)
        s = f"{expr.op}{inner}"
        return s if top else f"({s})"
    if isinstance(expr, BinaryExpr):
        ls = format_expr(expr.left, env, top=False)
        rs = format_expr(expr.right, env, top=False)
        s = f"{ls} {expr.op} {rs}"
        return s if top else f"({s})"
    if isinstance(expr, TernaryExpr):
        cs = format_expr(expr.cond, env, top=False)
        ts = format_expr(expr.then_expr, env, top=False)
        es = format_expr(expr.else_expr, env, top=False)
        s = f"{cs} ? {ts} : {es}"
        return s if top else f"({s})"
    return "0"


def format_path(expr: PathExpr, env: LexicalEnv, top: bool = True) -> str:
    parts = expr.parts
    first = parts[0]

    # Substitute @tmpl parameters
    if not expr.rooted and first in env.params:
        arg = env.params[first]
        if len(parts) == 1:
            if arg.is_str and isinstance(arg.pure_val, bytes):
                return escape_bytes(arg.pure_val)
            if arg.is_pure_int and isinstance(arg.pure_val, int):
                return str(arg.pure_val)
            return format_expr(arg.expr, arg.env, top=top)
        if isinstance(arg.expr, PathExpr):
            prefix = format_path(arg.expr, arg.env, top=True)
            return prefix + "::" + "::".join(parts[1:])

    # Qualify free variables captured from a @tmpl's definition-site scope
    if not expr.rooted and env.tmpl_scope is not None and first not in env.scope.members:
        s: Scope | None = env.tmpl_scope
        while s is not None:
            if first in s.members:
                # Only qualify if same module (cross-module already uses import alias)
                if s.root() is env.scope.root():
                    base_parts = _scope_rooted_parts(s)
                    if base_parts is not None:
                        return "::" + "::".join([*base_parts, *parts])
                break
            s = s.parent

    prefix = "::" if expr.rooted else ""
    return prefix + "::".join(parts)


def format_operand(op: Operand, env: LexicalEnv) -> str:
    if isinstance(op, ExprOperand):
        return format_expr(op.expr, env, top=True)
    if isinstance(op, MemOperand):
        base = op.base
        if base in env.params and env.params[base].is_reg and isinstance(env.params[base].pure_val, str):
            base = env.params[base].pure_val
        if op.offset is None:
            return f"({base})"
        off_s = format_expr(op.offset, env, top=False)
        return f"{off_s}({base})"
    return ""


def emit_expanded_module(asm: Assembler, mod: Scope) -> str:
    """Emit valid, @if-free, @tmpl-free Midway Core source for a module."""
    from .assembler import LexicalEnv, _ExpandedNorvc

    lines: list[str] = []

    def emit_static_decls(sc: Scope, indent: int) -> None:
        pad = "  " * indent
        env = LexicalEnv(sc)
        for st in sc.raw_stmts:
            if isinstance(st, ImportStmt):
                lines.append(f"{pad}{st.alias} @import {escape_bytes(st.path)}")
            elif isinstance(st, ConstStmt):
                lines.append(f"{pad}@const {st.name} = {format_expr(st.expr, env)}")
            elif isinstance(st, UseStmt):
                prefix = f"{st.alias} " if st.alias else ""
                rooted = "::" if st.rooted else ""
                tail = "::*" if st.wildcard else ""
                lines.append(f"{pad}{prefix}@use {rooted}{'::'.join(st.parts)}{tail}")

    def emit_at_header(st: ScopeStmt, env: LexicalEnv) -> str:
        name_part = f"{st.name} " if st.name else ""
        align_part = (
            f"@align {format_expr(st.align_expr, env, top=True)} "
            if st.align_expr is not None
            else ""
        )
        if st.at_kind == "pending":
            return f"{name_part}@at ? {align_part}{{"
        if st.at_kind == "range":
            if st.start_expr is not None and st.end_expr is not None:
                s = format_expr(st.start_expr, env, top=True)
                e = format_expr(st.end_expr, env, top=True)
                return f"{name_part}@at {s}..{e} {align_part}{{"
            if st.start_expr is not None:
                s = format_expr(st.start_expr, env, top=True)
                return f"{name_part}@at {s} {align_part}{{"
            assert st.end_expr is not None
            e = format_expr(st.end_expr, env, top=True)
            return f"{name_part}@at ..{e} {align_part}{{"
        return f"{name_part}{align_part}{{"

    def emit_stmts(elab_stmts: list[Any], indent: int) -> None:
        pad = "  " * indent
        for es in elab_stmts:
            st = es.stmt
            env = es.env
            if isinstance(st, ScopeStmt):
                child = env.scope
                at_env = child.at_env or env
                lines.append(f"{pad}{emit_at_header(st, at_env)}")
                emit_static_decls(child, indent + 1)
                emit_stmts(child.elab_stmts, indent + 1)
                lines.append(f"{pad}}}")
            elif isinstance(st, _ExpandedNorvc):
                lines.append(f"{pad}@norvc {{")
                emit_stmts(st.items, indent + 1)
                lines.append(f"{pad}}}")
            elif isinstance(st, LabelStmt):
                lines.append(f"{pad}{st.name}:")
            elif isinstance(st, AlignStmt):
                lines.append(f"{pad}@align {format_expr(st.expr, env)}")
            elif isinstance(st, AssertStmt):
                if st.message is not None:
                    lines.append(
                        f"{pad}@assert {format_expr(st.expr, env)}, {format_expr(st.message, env)}"
                    )
                else:
                    lines.append(f"{pad}@assert {format_expr(st.expr, env)}")
            elif isinstance(st, DataStmt):
                vals = ", ".join(format_expr(v, env) for v in st.values)
                lines.append(f"{pad}{st.directive} {vals}")
            elif isinstance(st, TextStmt):
                lines.append(f"{pad}@text {format_expr(st.expr, env)}")
            elif isinstance(st, BitsStmt):
                lines.append(f"{pad}{st.directive} {format_expr(st.expr, env)}")
            elif isinstance(st, IncbinStmt):
                lines.append(f"{pad}@incbin {format_expr(st.expr, env)}")
            elif isinstance(st, FillStmt):
                lines.append(
                    f"{pad}@fill {format_expr(st.count, env)}, {format_expr(st.byte, env)}"
                )
            elif isinstance(st, Crc32Stmt):
                tgts = ", ".join(format_path(t, env) for t in st.targets)
                lines.append(f"{pad}@crc32 {tgts}")
            elif isinstance(st, PlaceStmt):
                prefix = f"{st.alias} " if st.alias else ""
                lines.append(f"{pad}{prefix}@place {format_path(st.target, env)}")
            elif isinstance(st, DisplaceStmt):
                prefix = f"{st.alias} " if st.alias else ""
                lines.append(f"{pad}{prefix}@displace {format_path(st.target, env)}")
            elif isinstance(st, OutputStmt):
                lines.append(
                    f"{pad}@output {escape_bytes(st.outfile)} {format_path(st.target, env)}"
                )
            elif isinstance(st, InsnStmt):
                if st.operands:
                    ops = ", ".join(format_operand(o, env) for o in st.operands)
                    lines.append(f"{pad}{st.mnemonic} {ops}")
                else:
                    lines.append(f"{pad}{st.mnemonic}")

    emit_static_decls(mod, 0)
    emit_stmts(mod.elab_stmts, 0)
    return "\n".join(lines) + ("\n" if lines else "")
