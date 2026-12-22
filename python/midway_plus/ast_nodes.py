"""Midway Plus AST node definitions (additive over Midway Core AST)."""

from __future__ import annotations

from dataclasses import dataclass

from midway_core.errors import SourceLoc
from midway_core.parser import Expr, PathExpr, Stmt


# --- Type Expression AST ---


class TypeExpr:
    loc: SourceLoc


@dataclass(frozen=True)
class PrimTypeExpr(TypeExpr):
    name: str  # u8, i8, u16, i16, u32, i32, bool, void
    loc: SourceLoc


@dataclass(frozen=True)
class NamedTypeExpr(TypeExpr):
    path: PathExpr
    loc: SourceLoc


@dataclass(frozen=True)
class PtrTypeExpr(TypeExpr):
    inner: TypeExpr
    loc: SourceLoc


@dataclass(frozen=True)
class ArrayTypeExpr(TypeExpr):
    elem: TypeExpr
    length: Expr | None  # None for `[T; _]` inferred length
    loc: SourceLoc


@dataclass(frozen=True)
class FnTypeExpr(TypeExpr):
    params: tuple[TypeExpr, ...]
    ret: TypeExpr | None  # None = void
    loc: SourceLoc


# --- Plus Outer Expression AST ---


@dataclass(frozen=True)
class SizeofExpr(Expr):
    target: TypeExpr | PathExpr  # parsed syntactically; disambiguated at type-check time
    loc: SourceLoc


@dataclass(frozen=True)
class AlignofExpr(Expr):
    target: TypeExpr | PathExpr
    loc: SourceLoc


@dataclass(frozen=True)
class OffsetofExpr(Expr):
    target: TypeExpr
    fields: tuple[str, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class BoolLitExpr(Expr):
    value: bool
    loc: SourceLoc


@dataclass(frozen=True)
class NullLitExpr(Expr):
    loc: SourceLoc


@dataclass(frozen=True)
class AddrOfExpr(Expr):
    target: PathExpr
    loc: SourceLoc


@dataclass(frozen=True)
class ArrayLitExpr(Expr):
    elems: tuple[Expr, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class StructLitField:
    name: str
    value: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class StructLitExpr(Expr):
    type_path: PathExpr
    fields: tuple[StructLitField, ...]
    has_dotdot: bool
    loc: SourceLoc


# --- Plus Outer Statement AST ---


@dataclass(frozen=True)
class TypeStmt(Stmt):
    name: str
    type_expr: TypeExpr
    loc: SourceLoc


@dataclass(frozen=True)
class StructFieldDecl:
    name: str
    type_expr: TypeExpr
    default: Expr | None
    loc: SourceLoc


@dataclass(frozen=True)
class StructStmt(Stmt):
    name: str
    fields: tuple[StructFieldDecl, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class TypedConstStmt(Stmt):
    name: str
    type_expr: TypeExpr
    expr: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class StaticStmt(Stmt):
    name: str
    type_expr: TypeExpr
    init: Expr | None
    loc: SourceLoc


@dataclass(frozen=True)
class FnParam:
    name: str
    type_expr: TypeExpr
    loc: SourceLoc


@dataclass(frozen=True)
class AsmFnStmt(Stmt):
    name: str
    params: tuple[FnParam, ...]
    ret: TypeExpr | None
    body: tuple[Stmt, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class FnStmt(Stmt):
    name: str
    params: tuple[FnParam, ...]
    ret: TypeExpr | None
    body_text: str
    body_loc: SourceLoc
    loc: SourceLoc
