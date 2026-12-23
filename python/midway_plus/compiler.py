"""Midway Plus front-end compiler (Passes P0 & P1: types, elaboration & lowering to .core.mw)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from midway_core.assembler import _div_trunc64, _rem_trunc64, _s64, _shl64, _shr64
from midway_core.errors import MidwayError, SourceLoc
from midway_core.parser import (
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
    IfStmt,
    ImportStmt,
    IncbinStmt,
    InsnStmt,
    InstStmt,
    IntLit,
    LabelStmt,
    MemOperand,
    NorvcStmt,
    Operand,
    OutputStmt,
    PathExpr,
    PcExpr,
    PlaceStmt,
    ScopeStmt,
    Stmt,
    StrLit,
    TernaryExpr,
    TextStmt,
    TmplStmt,
    UnaryExpr,
    UseStmt,
)
from midway_core.pretty import escape_bytes
from midway_core.rv32 import REGS, is_reserved_word

from .ast_nodes import (
    AddrOfExpr,
    AlignofExpr,
    ArrayLitExpr,
    ArrayTypeExpr,
    AsmFnStmt,
    FnStmt,
    FnTypeExpr,
    NamedTypeExpr,
    OffsetofExpr,
    PrimTypeExpr,
    PtrTypeExpr,
    SizeofExpr,
    StaticStmt,
    StructLitExpr,
    StructStmt,
    TypeExpr,
    TypeStmt,
    TypedConstStmt,
)
from .lexer import tokenize_plus
from .parser import PlusParser
from .types import (
    MType,
    PRIM_INFO,
    ResolvedField,
    TArray,
    TFn,
    TPrim,
    TPtr,
    TStruct,
    align_up,
    int_range,
)

_RESERVED_MEMBERS = frozenset({"start", "end", "size"})
_MAX_NON_TAIL_DEPTH = 256
_MAX_EXPANSION_STEPS = 50_000


# --- Environments & Symbol Table ---


@dataclass
class BoundArg:
    expr: Expr
    env: LexicalEnv
    pure_val: int | bytes | str | None = None
    is_pure_int: bool = False
    is_str: bool = False
    is_reg: bool = False
    depends_on_sizeof: bool = False


@dataclass
class LexicalEnv:
    scope: Scope
    params: dict[str, BoundArg] = field(default_factory=dict)
    parent_env: LexicalEnv | None = None
    tmpl_scope: Scope | None = None


@dataclass
class ConstSym:
    name: str
    expr: Expr
    scope: Scope
    loc: SourceLoc
    type_expr: TypeExpr | None = None
    resolved_type: MType | None = None
    pure_val: int | None = None
    pure_checked: bool = False
    is_pure: bool = False
    depends_on_sizeof: bool = False
    type_val: int | None = None
    type_checked: bool = False
    evaluating: bool = False


@dataclass
class TmplSym:
    name: str
    params: tuple[str, ...]
    body: tuple[Stmt, ...]
    def_scope: Scope
    loc: SourceLoc


@dataclass
class ImportSym:
    alias: str
    target_module: Scope
    loc: SourceLoc


@dataclass
class LabelSym:
    name: str
    scope: Scope
    loc: SourceLoc


@dataclass
class TypeSym:
    name: str
    type_expr: TypeExpr
    env: LexicalEnv
    loc: SourceLoc
    resolved: MType | None = None
    resolving: bool = False


@dataclass
class StructSym:
    name: str
    stmt: StructStmt
    env: LexicalEnv
    loc: SourceLoc
    ts: TStruct | None = None
    laying_out: bool = False


@dataclass
class StaticSym:
    name: str
    stmt: StaticStmt
    env: LexicalEnv
    scope: Scope
    loc: SourceLoc
    resolved_type: MType | None = None


@dataclass
class AsmFnSym:
    name: str
    stmt: AsmFnStmt
    env: LexicalEnv
    scope: Scope
    loc: SourceLoc
    fn_type: TFn | None = None
    body_scope: Scope | None = None


@dataclass
class FnSym:
    name: str
    stmt: FnStmt
    env: LexicalEnv
    scope: Scope
    loc: SourceLoc
    fn_type: TFn | None = None


@dataclass
class ElabStmt:
    stmt: Stmt
    env: LexicalEnv


@dataclass(frozen=True)
class _ExpandedNorvc(Stmt):
    items: list[ElabStmt]
    loc: SourceLoc


@dataclass
class _ScopeOptCtx:
    fn_count: int = 0
    str_pool: dict[bytes, str] = field(default_factory=dict)
    str_order: list[tuple[str, bytes]] = field(default_factory=list)
    used_stubs: set[int] = field(default_factory=set)

    def intern_string(self, raw: bytes) -> str:
        if raw in self.str_pool:
            return self.str_pool[raw]
        lbl = f"__mw_str_{len(self.str_order) + 1}"
        self.str_pool[raw] = lbl
        self.str_order.append((lbl, raw))
        return lbl


@dataclass
class Scope:
    name: str | None
    kind: str  # "namespace" | "anchored" | "pending"
    parent: Scope | None
    module_root: Scope | None
    loc: SourceLoc
    is_pending_root: bool = False
    at_start_expr: Expr | None = None
    at_end_expr: Expr | None = None
    at_env: LexicalEnv | None = None
    file_path: Path | None = None
    mod_index: int = -1

    members: dict[str, Any] = field(default_factory=dict)
    use_stmts: list[UseStmt] = field(default_factory=list)
    raw_stmts: list[Stmt] = field(default_factory=list)
    elab_stmts: list[ElabStmt] = field(default_factory=list)
    children: list[Scope] = field(default_factory=list)

    def root(self) -> Scope:
        return self.module_root if self.module_root is not None else self


class PlusCompiler:
    """Two-pass Midway Plus front-end lowering `.mw` to pure Midway Core `.core.mw`."""

    def __init__(self, search_dirs: list[Path] | None = None, opt_mode: str = "size") -> None:
        self.search_dirs = search_dirs or []
        self.opt_mode = opt_mode
        self.modules: dict[str, Scope] = {}
        self.module_order: list[Scope] = []
        self.expansion_steps = 0
        self.outputs: list[tuple[OutputStmt, LexicalEnv, Scope]] = []

    def input_files(self) -> list[Path]:
        seen: set[str] = set()
        result: list[Path] = []
        for mod in self.module_order:
            if mod.file_path is not None:
                key = self._norm_file_key(mod.file_path)
                if key not in seen:
                    seen.add(key)
                    result.append(mod.file_path)
        return result

    def compile_to_core(self, entry_path: Path) -> str:
        """Compile entry `.mw` (and its `@import`s) to self-contained `.core.mw` source."""
        entry_abs = entry_path.resolve()
        if not entry_abs.is_file():
            raise MidwayError("E309", SourceLoc(str(entry_path), 1), "entry file not found")

        # Pass P0a: Load module graph
        self._load_module(entry_abs, entry_path.name)

        # Pass P0b: Stratum-1 static indexing
        for mod in self.module_order:
            self._index_static_scope(mod, mod.raw_stmts, in_dynamic=False)

        # Pass P0c: Resolve @use aliases
        self._resolve_all_uses()

        # Pass P0d: Evaluate pure @const values (tracking @sizeof/@alignof dependency)
        for mod in self.module_order:
            self._eval_pure_consts_in_scope(mod)

        # Pass P0e: Stratum-2 elaboration (@if/@elif/@else, @inst)
        for mod in self.module_order:
            self._elaborate_scope(mod, LexicalEnv(mod))

        # Pass P0f: Resolve all types, @struct layouts, @static types, and fn signatures
        for mod in self.module_order:
            self._resolve_types_in_scope(mod)

        # Pass P1: Lower to pure Midway Core (.core.mw)
        return self._emit_core_program()

    # --- Pass P0a: Module Loading ---

    def _norm_file_key(self, p: Path) -> str:
        return os.path.normpath(str(p.resolve())).replace("\\", "/")

    def _resolve_file_path(self, raw_path: str, cur_dir: Path, loc: SourceLoc, code: str) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            if p.is_file():
                return p.resolve()
            raise MidwayError(code, loc, raw_path)
        cand = cur_dir / p
        if cand.is_file():
            return cand.resolve()
        for sdir in self.search_dirs:
            cand2 = sdir / p
            if cand2.is_file():
                return cand2.resolve()
        raise MidwayError(code, loc, raw_path)

    def _load_module(self, abs_path: Path, display_name: str) -> Scope:
        key = self._norm_file_key(abs_path)
        if key in self.modules:
            return self.modules[key]

        try:
            raw = abs_path.read_bytes()
        except OSError as exc:
            raise MidwayError("E309", SourceLoc(display_name, 1), str(exc)) from exc

        tokens = tokenize_plus(raw, display_name)
        stmts = PlusParser(tokens).parse_file()

        mod = Scope(
            name=None,
            kind="namespace",
            parent=None,
            module_root=None,
            loc=SourceLoc(display_name, 1),
            file_path=abs_path,
            mod_index=len(self.modules),
            raw_stmts=list(stmts),
        )
        self.modules[key] = mod

        cur_dir = abs_path.parent
        for st in stmts:
            if isinstance(st, ImportStmt):
                imp_path_str = st.path.decode("cp437")
                target_abs = self._resolve_file_path(imp_path_str, cur_dir, st.loc, "E309")
                target_mod = self._load_module(target_abs, imp_path_str)
                self._check_member_name(mod, st.alias, st.loc)
                mod.members[st.alias] = ImportSym(st.alias, target_mod, st.loc)

        # Append in DFS post-order so imported modules always precede their importers
        self.module_order.append(mod)
        return mod

    # --- Pass P0b: Stratum-1 Static Indexing ---

    def _check_member_name(self, scope: Scope, name: str, loc: SourceLoc, is_use: bool = False) -> None:
        if name in _RESERVED_MEMBERS:
            raise MidwayError("E303", loc, f"reserved member name {name!r}")
        if is_reserved_word(name):
            raise MidwayError("E200", loc, f"reserved RISC-V word {name!r} cannot be used as an identifier")
        if name in scope.members:
            raise MidwayError("E308" if is_use else "E302", loc, f"duplicate {name!r}")

    def _index_static_scope(self, scope: Scope, stmts: list[Stmt], in_dynamic: bool) -> None:
        env = LexicalEnv(scope)
        for st in stmts:
            if isinstance(st, ImportStmt):
                if in_dynamic:
                    raise MidwayError("E501", st.loc)
                if scope.parent is not None:
                    raise MidwayError("E202", st.loc, "@import only allowed at file top-level")
                continue

            if isinstance(st, ConstStmt):
                if in_dynamic:
                    raise MidwayError("E501", st.loc)
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = ConstSym(st.name, st.expr, scope, st.loc)
                continue

            if isinstance(st, TypedConstStmt):
                if in_dynamic:
                    raise MidwayError("E501", st.loc)
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = ConstSym(
                    st.name, st.expr, scope, st.loc, type_expr=st.type_expr
                )
                continue

            if isinstance(st, TmplStmt):
                if in_dynamic:
                    raise MidwayError("E501", st.loc)
                self._check_member_name(scope, st.name, st.loc)
                for p in st.params:
                    if is_reserved_word(p):
                        raise MidwayError("E200", st.loc, f"reserved word {p!r} cannot be a @tmpl parameter")
                self._validate_no_static_in_dynamic(st.body)
                scope.members[st.name] = TmplSym(st.name, st.params, st.body, scope, st.loc)
                continue

            if isinstance(st, UseStmt):
                if in_dynamic:
                    raise MidwayError("E501", st.loc)
                scope.use_stmts.append(st)
                continue

            if isinstance(st, TypeStmt):
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = TypeSym(st.name, st.type_expr, env, st.loc)
                continue

            if isinstance(st, StructStmt):
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = StructSym(st.name, st, env, st.loc)
                continue

            if isinstance(st, StaticStmt):
                if scope.kind == "namespace":
                    raise MidwayError("E202", st.loc, "@static not allowed in namespace")
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = StaticSym(st.name, st, env, scope, st.loc)
                continue

            if isinstance(st, AsmFnStmt):
                if scope.kind == "namespace":
                    raise MidwayError("E202", st.loc, "@asm_fn not allowed in namespace")
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = AsmFnSym(st.name, st, env, scope, st.loc)
                continue

            if isinstance(st, FnStmt):
                if scope.kind == "namespace":
                    raise MidwayError("E202", st.loc, "@fn not allowed in namespace")
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = FnSym(st.name, st, env, scope, st.loc)
                continue

            if isinstance(st, IfStmt):
                for br in st.branches:
                    self._validate_no_static_in_dynamic(br.body)
                continue

            if isinstance(st, ScopeStmt):
                child = self._create_child_scope(scope, st, env)
                scope.children.append(child)
                if st.name is not None:
                    self._check_member_name(scope, st.name, st.loc)
                    scope.members[st.name] = child
                self._index_static_scope(child, list(st.body), in_dynamic=in_dynamic)
                continue

            if isinstance(st, NorvcStmt):
                if scope.kind == "namespace":
                    raise MidwayError("E202", st.loc, "@norvc not allowed in namespace")
                self._index_static_scope(scope, list(st.body), in_dynamic=in_dynamic)
                continue

            if isinstance(st, LabelStmt):
                if scope.kind == "namespace":
                    raise MidwayError("E202", st.loc, "label not allowed in namespace")
                self._check_member_name(scope, st.name, st.loc)
                scope.members[st.name] = LabelSym(st.name, scope, st.loc)
                continue

    def _validate_no_static_in_dynamic(self, stmts: tuple[Stmt, ...]) -> None:
        for st in stmts:
            if isinstance(st, (ImportStmt, ConstStmt, TypedConstStmt, TmplStmt, UseStmt)):
                raise MidwayError("E501", st.loc)
            if isinstance(st, ScopeStmt):
                self._validate_no_static_in_dynamic(st.body)
            elif isinstance(st, IfStmt):
                for br in st.branches:
                    self._validate_no_static_in_dynamic(br.body)
            elif isinstance(st, NorvcStmt):
                self._validate_no_static_in_dynamic(st.body)

    def _create_child_scope(self, parent: Scope, st: ScopeStmt, env: LexicalEnv) -> Scope:
        if st.at_kind == "pending":
            if parent.kind != "namespace" or st.name is None:
                raise MidwayError("E401", st.loc)
            kind = "pending"
            is_pending_root = True
        elif st.at_kind == "range":
            if parent.kind == "pending":
                raise MidwayError("E402", st.loc)
            if st.start_expr is None and parent.kind != "anchored":
                raise MidwayError("E403", st.loc)
            if parent.kind == "namespace" and st.name is None:
                raise MidwayError("E200", st.loc, "top-level @at scope must be named")
            kind = "anchored"
            is_pending_root = False
        else:
            kind = parent.kind
            is_pending_root = False

        if st.align_expr is not None and kind == "namespace":
            raise MidwayError("E202", st.loc, "@align not allowed on namespace scope")

        return Scope(
            name=st.name,
            kind=kind,
            parent=parent,
            module_root=parent.root(),
            loc=st.loc,
            is_pending_root=is_pending_root,
            at_start_expr=st.start_expr,
            at_end_expr=st.end_expr,
            at_env=env,
            raw_stmts=list(st.body),
        )

    # --- Pass P0c: Resolve @use Aliases ---

    def _collect_all_scopes(self, root: Scope, out: list[Scope]) -> None:
        out.append(root)
        for ch in root.children:
            self._collect_all_scopes(ch, out)

    def _resolve_all_uses(self) -> None:
        all_scopes: list[Scope] = []
        for mod in self.module_order:
            self._collect_all_scopes(mod, all_scopes)

        pending: list[tuple[Scope, UseStmt]] = []
        for sc in all_scopes:
            for u in sc.use_stmts:
                pending.append((sc, u))

        while pending:
            next_pending: list[tuple[Scope, UseStmt]] = []
            progressed = False
            for sc, u in pending:
                res = self._try_resolve_use(sc, u)
                if res is False:
                    next_pending.append((sc, u))
                else:
                    progressed = True
            if next_pending and not progressed:
                _, bad_u = next_pending[0]
                raise MidwayError("E307", bad_u.loc, "::".join(bad_u.parts))
            pending = next_pending

    def _lookup_static_scope_path(self, start_scope: Scope, rooted: bool, parts: tuple[str, ...]) -> Any:
        if rooted:
            cur: Any = start_scope.root()
            idx = 0
        else:
            first = parts[0]
            s: Scope | None = start_scope
            cur = None
            while s is not None:
                if first in s.members:
                    cur = s.members[first]
                    break
                s = s.parent
            if cur is None:
                return None
            idx = 1

        while idx < len(parts):
            if isinstance(cur, ImportSym):
                cur = cur.target_module
            if not isinstance(cur, Scope):
                return None
            seg = parts[idx]
            if seg not in cur.members:
                return None
            cur = cur.members[seg]
            idx += 1
        return cur

    def _try_resolve_use(self, sc: Scope, u: UseStmt) -> bool:
        if u.wildcard:
            target = self._lookup_static_scope_path(sc, u.rooted, u.parts)
            if isinstance(target, ImportSym):
                target = target.target_module
            if not isinstance(target, Scope):
                return False
            if target.use_stmts and any(
                us not in getattr(target, "_resolved_uses", set()) for us in target.use_stmts
            ):
                return False
            for mname, mval in list(target.members.items()):
                if mname in _RESERVED_MEMBERS or isinstance(mval, ImportSym):
                    continue
                if mname in sc.members:
                    if sc.members[mname] is mval:
                        continue
                    raise MidwayError("E308", u.loc, f"@use wildcard conflict on {mname!r}")
                sc.members[mname] = mval
            getattr(sc, "_resolved_uses", None)
            if not hasattr(sc, "_resolved_uses"):
                setattr(sc, "_resolved_uses", set())
            getattr(sc, "_resolved_uses").add(u)
            return True

        target = self._lookup_static_scope_path(sc, u.rooted, u.parts)
        if target is None:
            return False
        if isinstance(target, ImportSym):
            target = target.target_module
        bind_name = u.alias if u.alias is not None else u.parts[-1]
        if bind_name in _RESERVED_MEMBERS:
            raise MidwayError("E303", u.loc, bind_name)
        if is_reserved_word(bind_name):
            raise MidwayError("E200", u.loc, f"reserved word {bind_name!r}")
        if bind_name in sc.members:
            if sc.members[bind_name] is not target:
                raise MidwayError("E308", u.loc, f"@use conflict on {bind_name!r}")
        else:
            sc.members[bind_name] = target
        if not hasattr(sc, "_resolved_uses"):
            setattr(sc, "_resolved_uses", set())
        getattr(sc, "_resolved_uses").add(u)
        return True

    # --- Pass P0d: Pure @const Evaluation ---

    def _eval_pure_consts_in_scope(self, scope: Scope) -> None:
        for sym in list(scope.members.values()):
            if isinstance(sym, ConstSym) and sym.scope is scope:
                self._eval_pure_const(sym)
        for ch in scope.children:
            self._eval_pure_consts_in_scope(ch)

    def _eval_pure_const(self, sym: ConstSym) -> int | None:
        if sym.pure_checked:
            return sym.pure_val if sym.is_pure else None
        if sym.evaluating:
            raise MidwayError("E310", sym.loc, sym.name)
        sym.evaluating = True
        try:
            val, has_sizeof = self._eval_const_expr(
                sym.expr, LexicalEnv(sym.scope), tier="pure", allow_nonpure=True
            )
            sym.pure_checked = True
            sym.depends_on_sizeof = has_sizeof
            if val is not None and not has_sizeof:
                sym.is_pure = True
                sym.pure_val = val
            return sym.pure_val if sym.is_pure else None
        finally:
            sym.evaluating = False

    # --- Pass P0e: Stratum-2 Elaboration (@if, @inst) ---

    def _elaborate_scope(self, scope: Scope, env: LexicalEnv) -> None:
        scope.elab_stmts = []
        self._elaborate_stmts(scope, scope.raw_stmts, env, scope.elab_stmts, depth=0)

    def _elaborate_stmts(
        self,
        scope: Scope,
        stmts: list[Stmt] | tuple[Stmt, ...],
        env: LexicalEnv,
        out: list[ElabStmt],
        depth: int,
    ) -> None:
        work_stmts: list[Stmt] | tuple[Stmt, ...] = stmts
        work_env = env
        while True:
            tail_call: tuple[TmplSym, LexicalEnv] | None = None
            n = len(work_stmts)
            for idx, st in enumerate(work_stmts):
                is_last = idx == n - 1

                if isinstance(st, (ImportStmt, ConstStmt, TypedConstStmt, TmplStmt, UseStmt)):
                    continue

                if isinstance(st, OutputStmt):
                    if scope.parent is not None:
                        raise MidwayError("E202", st.loc, "@output only allowed at file top-level")
                    self.outputs.append((st, work_env, scope))
                    out.append(ElabStmt(st, work_env))
                    continue

                if isinstance(st, AssertStmt):
                    out.append(ElabStmt(st, work_env))
                    continue

                if isinstance(st, IfStmt):
                    taken_body: tuple[Stmt, ...] | None = None
                    for br in st.branches:
                        if br.cond is None:
                            taken_body = br.body
                            break
                        cval, _ = self._eval_const_expr(
                            br.cond, work_env, tier="pure", allow_nonpure=False
                        )
                        assert cval is not None
                        if cval != 0:
                            taken_body = br.body
                            break
                    if taken_body is not None:
                        if (
                            is_last
                            and work_env.tmpl_scope is not None
                            and len(taken_body) > 0
                            and isinstance(taken_body[-1], InstStmt)
                        ):
                            self._elaborate_stmts(scope, taken_body[:-1], work_env, out, depth)
                            tail_call = self._prepare_inst(taken_body[-1], work_env)
                            break
                        self._elaborate_stmts(scope, taken_body, work_env, out, depth)
                    continue

                if isinstance(st, InstStmt):
                    if is_last and work_env.tmpl_scope is not None:
                        tail_call = self._prepare_inst(st, work_env)
                        break
                    tmpl, call_env = self._prepare_inst(st, work_env)
                    if depth + 1 > _MAX_NON_TAIL_DEPTH:
                        raise MidwayError("E506", st.loc, f"max @inst depth {_MAX_NON_TAIL_DEPTH} exceeded")
                    self._elaborate_stmts(scope, tmpl.body, call_env, out, depth + 1)
                    continue

                if isinstance(st, TypeStmt):
                    existing = scope.members.get(st.name)
                    if not (isinstance(existing, TypeSym) and existing.loc == st.loc):
                        self._check_member_name(scope, st.name, st.loc)
                        scope.members[st.name] = TypeSym(st.name, st.type_expr, work_env, st.loc)
                    continue

                if isinstance(st, StructStmt):
                    existing = scope.members.get(st.name)
                    if not (isinstance(existing, StructSym) and existing.loc == st.loc):
                        self._check_member_name(scope, st.name, st.loc)
                        scope.members[st.name] = StructSym(st.name, st, work_env, st.loc)
                    continue

                if isinstance(st, StaticStmt):
                    if scope.kind == "namespace":
                        raise MidwayError("E202", st.loc, "@static not allowed in namespace")
                    existing = scope.members.get(st.name)
                    if not (isinstance(existing, StaticSym) and existing.loc == st.loc):
                        self._check_member_name(scope, st.name, st.loc)
                        scope.members[st.name] = StaticSym(st.name, st, work_env, scope, st.loc)
                    out.append(ElabStmt(st, work_env))
                    continue

                if isinstance(st, AsmFnStmt):
                    if scope.kind == "namespace":
                        raise MidwayError("E202", st.loc, "@asm_fn not allowed in namespace")
                    existing = scope.members.get(st.name)
                    if isinstance(existing, AsmFnSym) and existing.loc == st.loc:
                        sym = existing
                    else:
                        self._check_member_name(scope, st.name, st.loc)
                        sym = AsmFnSym(st.name, st, work_env, scope, st.loc)
                        scope.members[st.name] = sym
                    body_scope = Scope(
                        name=None,
                        kind=scope.kind,
                        parent=scope,
                        module_root=scope.root(),
                        raw_stmts=list(st.body),
                        loc=st.loc,
                    )
                    scope.children.append(body_scope)
                    sym.body_scope = body_scope
                    body_env = LexicalEnv(
                        scope=body_scope,
                        params=work_env.params,
                        parent_env=work_env,
                        tmpl_scope=work_env.tmpl_scope,
                    )
                    self._elaborate_scope(body_scope, body_env)
                    out.append(ElabStmt(st, work_env))
                    continue

                if isinstance(st, FnStmt):
                    if scope.kind == "namespace":
                        raise MidwayError("E202", st.loc, "@fn not allowed in namespace")
                    existing = scope.members.get(st.name)
                    if not (isinstance(existing, FnSym) and existing.loc == st.loc):
                        self._check_member_name(scope, st.name, st.loc)
                        scope.members[st.name] = FnSym(st.name, st, work_env, scope, st.loc)
                    out.append(ElabStmt(st, work_env))
                    continue

                if isinstance(st, ScopeStmt):
                    child = self._find_or_create_child(scope, st, work_env)
                    child_env = LexicalEnv(
                        scope=child,
                        params=work_env.params,
                        parent_env=work_env,
                        tmpl_scope=work_env.tmpl_scope,
                    )
                    self._elaborate_scope(child, child_env)
                    out.append(ElabStmt(st, child_env))
                    continue

                if isinstance(st, NorvcStmt):
                    if scope.kind == "namespace":
                        raise MidwayError("E202", st.loc, "@norvc not allowed in namespace")
                    inner_out: list[ElabStmt] = []
                    self._elaborate_stmts(scope, st.body, work_env, inner_out, depth)
                    out.append(ElabStmt(_ExpandedNorvc(inner_out, st.loc), work_env))
                    continue

                if isinstance(
                    st,
                    (
                        LabelStmt,
                        AlignStmt,
                        DataStmt,
                        TextStmt,
                        BitsStmt,
                        IncbinStmt,
                        FillStmt,
                        Crc32Stmt,
                        PlaceStmt,
                        DisplaceStmt,
                        InsnStmt,
                    ),
                ):
                    if scope.kind == "namespace":
                        raise MidwayError("E202", st.loc, "layout statement not allowed in namespace")
                    if isinstance(st, LabelStmt):
                        existing = scope.members.get(st.name)
                        if not (isinstance(existing, LabelSym) and existing.loc == st.loc):
                            self._check_member_name(scope, st.name, st.loc)
                            scope.members[st.name] = LabelSym(st.name, scope, st.loc)
                    out.append(ElabStmt(st, work_env))
                    continue

                raise MidwayError("E200", st.loc, f"unexpected statement {type(st).__name__}")

            if tail_call is not None:
                tmpl, call_env = tail_call
                work_stmts = tmpl.body
                work_env = call_env
                continue
            break

    def _find_or_create_child(self, parent: Scope, st: ScopeStmt, env: LexicalEnv) -> Scope:
        if st.name is not None and st.name in parent.members:
            existing = parent.members[st.name]
            if isinstance(existing, Scope) and existing.loc == st.loc and existing.parent is parent:
                return existing
        for ch in parent.children:
            if ch.name is None and ch.loc == st.loc and ch.parent is parent and env.tmpl_scope is None:
                return ch
        child = self._create_child_scope(parent, st, env)
        parent.children.append(child)
        if st.name is not None:
            self._check_member_name(parent, st.name, st.loc)
            parent.members[st.name] = child
        return child

    def _prepare_inst(self, st: InstStmt, caller_env: LexicalEnv) -> tuple[TmplSym, LexicalEnv]:
        self.expansion_steps += 1
        if self.expansion_steps > _MAX_EXPANSION_STEPS:
            raise MidwayError("E506", st.loc, "max @inst expansion steps exceeded")

        sym = self._resolve_symbol_raw(st.target, caller_env)
        if not isinstance(sym, TmplSym):
            raise MidwayError("E503", st.loc, "::".join(st.target.parts))
        if len(st.args) != len(sym.params):
            raise MidwayError(
                "E504",
                st.loc,
                f"{sym.name} expects {len(sym.params)} arg(s), got {len(st.args)}",
            )

        bound: dict[str, BoundArg] = {}
        for pname, arg_expr in zip(sym.params, st.args):
            if isinstance(arg_expr, StrLit):
                bound[pname] = BoundArg(arg_expr, caller_env, pure_val=arg_expr.value, is_str=True)
            elif (
                isinstance(arg_expr, PathExpr)
                and not arg_expr.rooted
                and len(arg_expr.parts) == 1
                and arg_expr.parts[0] in REGS
            ):
                bound[pname] = BoundArg(arg_expr, caller_env, pure_val=arg_expr.parts[0], is_reg=True)
            elif (
                isinstance(arg_expr, PathExpr)
                and not arg_expr.rooted
                and len(arg_expr.parts) == 1
                and arg_expr.parts[0] in caller_env.params
            ):
                bound[pname] = caller_env.params[arg_expr.parts[0]]
            else:
                pval, has_sz = self._try_eval_pure_arg(arg_expr, caller_env)
                if pval is not None and not has_sz:
                    bound[pname] = BoundArg(arg_expr, caller_env, pure_val=pval, is_pure_int=True)
                else:
                    bound[pname] = BoundArg(arg_expr, caller_env, depends_on_sizeof=has_sz)

        call_env = LexicalEnv(
            scope=caller_env.scope,
            params=bound,
            parent_env=None,
            tmpl_scope=sym.def_scope,
        )
        return sym, call_env

    def _try_eval_pure_arg(self, expr: Expr, env: LexicalEnv) -> tuple[int | None, bool]:
        try:
            return self._eval_const_expr(expr, env, tier="pure", allow_nonpure=True)
        except MidwayError as exc:
            if exc.code in ("E301", "E304", "E502", "E711"):
                return None, exc.code == "E711"
            raise

    # --- Symbol & Expression Helpers ---

    def _resolve_symbol_raw(self, path: PathExpr, env: LexicalEnv) -> Any:
        first = path.parts[0]
        cur: Any = None

        if not path.rooted and first in env.params:
            arg = env.params[first]
            if isinstance(arg.expr, PathExpr):
                cur = self._resolve_symbol_raw(arg.expr, arg.env)
            else:
                return arg
        elif path.rooted:
            root_sc = (env.tmpl_scope or env.scope).root()
            cur = root_sc.members.get(first)
        else:
            if env.tmpl_scope is not None:
                if first in env.scope.members:
                    cur = env.scope.members[first]
                else:
                    s: Scope | None = env.tmpl_scope
                    while s is not None:
                        if first in s.members:
                            cur = s.members[first]
                            break
                        s = s.parent
            else:
                s = env.scope
                while s is not None:
                    if first in s.members:
                        cur = s.members[first]
                        break
                    s = s.parent

        if cur is None:
            raise MidwayError("E301", path.loc, "::".join(path.parts))

        for seg in path.parts[1:]:
            if isinstance(cur, ImportSym):
                cur = cur.target_module
            if isinstance(cur, Scope):
                if seg in cur.members:
                    cur = cur.members[seg]
                else:
                    raise MidwayError("E301", path.loc, "::".join(path.parts))
            else:
                raise MidwayError("E301", path.loc, "::".join(path.parts))
        return cur

    def _eval_const_expr(
        self,
        expr: Expr,
        env: LexicalEnv,
        tier: str,  # "pure" | "type"
        allow_nonpure: bool = False,
    ) -> tuple[int | None, bool]:
        """Evaluate a pure or type-level constant expression.

        Returns `(value_or_None, depends_on_sizeof)`.
        """
        if isinstance(expr, IntLit):
            return _s64(expr.value), False

        if isinstance(expr, StrLit):
            raise MidwayError("E505", expr.loc, "string literal cannot be used as integer")

        if isinstance(expr, PcExpr):
            if allow_nonpure:
                return None, False
            raise MidwayError("E502", expr.loc, "@pc is not a pure constant")

        if isinstance(expr, (SizeofExpr, AlignofExpr)):
            if tier == "pure":
                if allow_nonpure:
                    return None, True
                raise MidwayError("E711", expr.loc, "@sizeof/@alignof not allowed in @if/@elif")
            ty = self._resolve_sizeof_target(expr.target, env, expr.loc)
            val = ty.size if isinstance(expr, SizeofExpr) else ty.align
            return _s64(val), True

        if isinstance(expr, OffsetofExpr):
            if tier == "pure":
                if allow_nonpure:
                    return None, True
                raise MidwayError("E711", expr.loc, "@offsetof not allowed in @if/@elif")
            val = self._resolve_offsetof(expr.target, expr.fields, env, expr.loc)
            return _s64(val), True

        if isinstance(expr, PathExpr):
            # Recognize `true`/`false`/`null` if not shadowed in scope
            if not expr.rooted and len(expr.parts) == 1:
                p0 = expr.parts[0]
                if p0 in env.params:
                    arg = env.params[p0]
                    if arg.is_pure_int and isinstance(arg.pure_val, int):
                        return arg.pure_val, False
                    if arg.depends_on_sizeof and tier == "pure":
                        if allow_nonpure:
                            return None, True
                        raise MidwayError("E711", expr.loc)
                    if arg.is_str or arg.is_reg:
                        raise MidwayError("E505", expr.loc)
                    return self._eval_const_expr(arg.expr, arg.env, tier, allow_nonpure)

            # Check reserved scope properties (::start, ::end, ::size) -> non-pure
            if len(expr.parts) >= 2 and expr.parts[-1] in _RESERVED_MEMBERS:
                if allow_nonpure:
                    return None, False
                raise MidwayError("E502", expr.loc, f"::{expr.parts[-1]} is not a pure constant")

            try:
                sym = self._resolve_symbol_raw(expr, env)
            except MidwayError as exc:
                if exc.code == "E301" and not expr.rooted and len(expr.parts) == 1:
                    if expr.parts[0] == "true":
                        return 1, False
                    if expr.parts[0] == "false":
                        return 0, False
                    if expr.parts[0] == "null":
                        return 0, False
                if allow_nonpure and exc.code == "E301":
                    return None, False
                raise

            if isinstance(sym, ConstSym):
                if tier == "pure":
                    v = self._eval_pure_const(sym)
                    if sym.depends_on_sizeof:
                        if allow_nonpure:
                            return None, True
                        raise MidwayError("E711", expr.loc)
                    if v is not None:
                        return v, False
                    if allow_nonpure:
                        return None, False
                    raise MidwayError("E502", expr.loc, f"{sym.name} is not a pure constant")
                # tier == "type"
                v = self._eval_type_const(sym)
                if v is not None:
                    return v, sym.depends_on_sizeof
                if allow_nonpure:
                    return None, sym.depends_on_sizeof
                raise MidwayError("E502", expr.loc, f"{sym.name} is not a type-level constant")

            if isinstance(sym, Scope):
                raise MidwayError("E304", expr.loc, "::".join(expr.parts))

            if allow_nonpure:
                return None, False
            raise MidwayError("E502", expr.loc, f"{'::'.join(expr.parts)} is not a pure constant")

        if isinstance(expr, UnaryExpr):
            v, sz = self._eval_const_expr(expr.operand, env, tier, allow_nonpure)
            if v is None:
                return None, sz
            if expr.op == "+":
                return v, sz
            if expr.op == "-":
                return _s64(-v), sz
            if expr.op == "~":
                return _s64(~v), sz
            if expr.op == "!":
                return (1 if v == 0 else 0), sz
            raise MidwayError("E200", expr.loc, f"unknown unary op {expr.op}")

        if isinstance(expr, BinaryExpr):
            lv, lsz = self._eval_const_expr(expr.left, env, tier, allow_nonpure)
            if lv is None:
                return None, lsz
            if expr.op == "&&":
                if lv == 0:
                    return 0, lsz
                rv, rsz = self._eval_const_expr(expr.right, env, tier, allow_nonpure)
                return (None if rv is None else (1 if rv != 0 else 0)), (lsz or rsz)
            if expr.op == "||":
                if lv != 0:
                    return 1, lsz
                rv, rsz = self._eval_const_expr(expr.right, env, tier, allow_nonpure)
                return (None if rv is None else (1 if rv != 0 else 0)), (lsz or rsz)
            rv, rsz = self._eval_const_expr(expr.right, env, tier, allow_nonpure)
            if rv is None:
                return None, (lsz or rsz)
            op = expr.op
            sz = lsz or rsz
            if op == "+":
                return _s64(lv + rv), sz
            if op == "-":
                return _s64(lv - rv), sz
            if op == "*":
                return _s64(lv * rv), sz
            if op == "/":
                return _div_trunc64(lv, rv, expr.loc), sz
            if op == "%":
                return _rem_trunc64(lv, rv, expr.loc), sz
            if op == "<<":
                return _shl64(lv, rv, expr.loc), sz
            if op == ">>":
                return _shr64(lv, rv, expr.loc), sz
            if op == "&":
                return _s64(lv & rv), sz
            if op == "^":
                return _s64(lv ^ rv), sz
            if op == "|":
                return _s64(lv | rv), sz
            if op == "==":
                return (1 if lv == rv else 0), sz
            if op == "!=":
                return (1 if lv != rv else 0), sz
            if op == "<":
                return (1 if lv < rv else 0), sz
            if op == "<=":
                return (1 if lv <= rv else 0), sz
            if op == ">":
                return (1 if lv > rv else 0), sz
            if op == ">=":
                return (1 if lv >= rv else 0), sz
            raise MidwayError("E200", expr.loc, f"unknown binary op {op}")

        if isinstance(expr, TernaryExpr):
            cv, csz = self._eval_const_expr(expr.cond, env, tier, allow_nonpure)
            if cv is None:
                return None, csz
            branch = expr.then_expr if cv != 0 else expr.else_expr
            bv, bsz = self._eval_const_expr(branch, env, tier, allow_nonpure)
            return bv, (csz or bsz)

        if allow_nonpure:
            return None, False
        raise MidwayError("E502", expr.loc, "expression is not a constant")

    def _eval_type_const(self, sym: ConstSym) -> int | None:
        if sym.type_checked:
            return sym.type_val
        if sym.evaluating:
            raise MidwayError("E310", sym.loc, sym.name)
        sym.evaluating = True
        try:
            val, has_sz = self._eval_const_expr(
                sym.expr, LexicalEnv(sym.scope), tier="type", allow_nonpure=True
            )
            sym.type_checked = True
            sym.type_val = val
            if has_sz:
                sym.depends_on_sizeof = True
            return val
        finally:
            sym.evaluating = False

    # --- Pass P0f: Type Resolution & Struct Layout ---

    def _resolve_types_in_scope(self, scope: Scope) -> None:
        for sym in list(scope.members.values()):
            if isinstance(sym, TypeSym):
                self._resolve_type_sym(sym)
            elif isinstance(sym, StructSym):
                self._layout_struct_sym(sym)
            elif isinstance(sym, ConstSym) and sym.scope is scope and sym.type_expr is not None:
                sym.resolved_type = self._resolve_type_expr(
                    sym.type_expr, LexicalEnv(scope), allow_void=False
                )
            elif isinstance(sym, StaticSym) and sym.scope is scope:
                self._resolve_static_type(sym)
            elif isinstance(sym, AsmFnSym) and sym.scope is scope:
                sym.fn_type = self._resolve_fn_sig(
                    sym.stmt.params, sym.stmt.ret, sym.env, sym.loc
                )
            elif isinstance(sym, FnSym) and sym.scope is scope:
                sym.fn_type = self._resolve_fn_sig(
                    sym.stmt.params, sym.stmt.ret, sym.env, sym.loc
                )
        for ch in scope.children:
            self._resolve_types_in_scope(ch)

    def _resolve_type_sym(self, sym: TypeSym) -> MType:
        if sym.resolved is not None:
            return sym.resolved
        if sym.resolving:
            raise MidwayError("E705", sym.loc, f"cyclic @type {sym.name!r}")
        sym.resolving = True
        try:
            sym.resolved = self._resolve_type_expr(sym.type_expr, sym.env, allow_void=False)
            return sym.resolved
        finally:
            sym.resolving = False

    def _get_struct_shell(self, sym: StructSym) -> TStruct:
        if sym.ts is None:
            sym.ts = TStruct(name=sym.name, loc=sym.loc)
        return sym.ts

    def _layout_struct_sym(self, sym: StructSym) -> TStruct:
        ts = self._get_struct_shell(sym)
        if ts.layout_done:
            return ts
        if sym.laying_out:
            raise MidwayError("E705", sym.loc, f"direct @struct cycle involving {sym.name!r}")
        if len(sym.stmt.fields) == 0:
            raise MidwayError("E704", sym.loc, f"empty @struct {sym.name!r}")

        sym.laying_out = True
        try:
            off = 0
            max_align = 1
            seen_fields: set[str] = set()
            fields: list[ResolvedField] = []
            field_map: dict[str, ResolvedField] = {}
            for fd in sym.stmt.fields:
                if fd.name in seen_fields:
                    raise MidwayError("E706", fd.loc, f"duplicate field {fd.name!r}")
                seen_fields.add(fd.name)
                fty = self._resolve_type_expr(
                    fd.type_expr, sym.env, allow_void=False, require_complete=True
                )
                off = align_up(off, fty.align)
                rf = ResolvedField(
                    name=fd.name,
                    ty=fty,
                    offset=off,
                    default_expr=fd.default,
                    default_env=sym.env,
                    loc=fd.loc,
                )
                fields.append(rf)
                field_map[fd.name] = rf
                off += fty.size
                if fty.align > max_align:
                    max_align = fty.align

            ts.fields = fields
            ts.field_map = field_map
            ts.align = max_align
            ts.size = align_up(off, max_align)
            ts.layout_done = True
            return ts
        finally:
            sym.laying_out = False

    def _resolve_type_expr(
        self,
        te: TypeExpr,
        env: LexicalEnv,
        *,
        allow_void: bool = False,
        require_complete: bool = True,
        allow_inferred_array: bool = False,
    ) -> MType:
        if isinstance(te, PrimTypeExpr):
            if te.name == "void" and not allow_void:
                raise MidwayError("E712", te.loc, "'void' is only valid as '*void'")
            return TPrim(te.name)

        if isinstance(te, PtrTypeExpr):
            # Pointers break struct value cycles: don't require pointee struct layout yet
            inner = self._resolve_type_expr(
                te.inner, env, allow_void=True, require_complete=False
            )
            return TPtr(inner)

        if isinstance(te, ArrayTypeExpr):
            elem = self._resolve_type_expr(
                te.elem, env, allow_void=False, require_complete=require_complete
            )
            if te.length is None:
                if not allow_inferred_array:
                    raise MidwayError("E703", te.loc, "inferred array length '_' only valid in @static")
                return TArray(elem, -1)
            nval, _ = self._eval_const_expr(te.length, env, tier="type", allow_nonpure=False)
            if nval is None or nval <= 0:
                raise MidwayError("E703", te.loc, f"array length must be > 0, got {nval}")
            return TArray(elem, int(nval))

        if isinstance(te, FnTypeExpr):
            if len(te.params) > 8:
                raise MidwayError("E801", te.loc, "function type exceeds 8 parameters")
            rparams = tuple(
                self._resolve_type_expr(p, env, allow_void=False, require_complete=False)
                for p in te.params
            )
            rret = (
                self._resolve_type_expr(te.ret, env, allow_void=False, require_complete=False)
                if te.ret is not None
                else None
            )
            return TFn(rparams, rret)

        if isinstance(te, NamedTypeExpr):
            path = te.path
            # Check @tmpl parameter substitution first
            if not path.rooted and len(path.parts) == 1 and path.parts[0] in env.params:
                arg = env.params[path.parts[0]]
                if isinstance(arg.expr, PathExpr):
                    # Could be a primitive type name passed to @tmpl!
                    if not arg.expr.rooted and len(arg.expr.parts) == 1 and arg.expr.parts[0] in PRIM_INFO:
                        pname = arg.expr.parts[0]
                        if pname == "void" and not allow_void:
                            raise MidwayError("E712", te.loc)
                        return TPrim(pname)
                    return self._resolve_type_expr(
                        NamedTypeExpr(arg.expr, te.loc),
                        arg.env,
                        allow_void=allow_void,
                        require_complete=require_complete,
                    )
                raise MidwayError("E701", te.loc, path.parts[0])

            try:
                sym = self._resolve_symbol_raw(path, env)
            except MidwayError as exc:
                if exc.code == "E301":
                    raise MidwayError("E701", te.loc, "::".join(path.parts)) from exc
                raise

            if isinstance(sym, TypeSym):
                ty = self._resolve_type_sym(sym)
                if require_complete and isinstance(ty, TStruct) and not ty.layout_done:
                    # Find its StructSym? StructSym already sets ts.layout_done when needed
                    pass
                return ty
            if isinstance(sym, StructSym):
                if require_complete:
                    return self._layout_struct_sym(sym)
                return self._get_struct_shell(sym)
            raise MidwayError("E701", te.loc, "::".join(path.parts))

        raise MidwayError("E701", te.loc, "unknown type")

    def _resolve_sizeof_target(
        self, target: TypeExpr | PathExpr, env: LexicalEnv, loc: SourceLoc
    ) -> MType:
        if isinstance(target, NamedTypeExpr):
            # Could be either a type OR a @static variable!
            path = target.path
            if not path.rooted and len(path.parts) == 1 and path.parts[0] in env.params:
                return self._resolve_type_expr(target, env, allow_void=False, require_complete=True)
            try:
                sym = self._resolve_symbol_raw(path, env)
            except MidwayError as exc:
                if exc.code == "E301":
                    raise MidwayError("E701", loc, "::".join(path.parts)) from exc
                raise
            if isinstance(sym, StaticSym):
                return self._resolve_static_type(sym)
            if isinstance(sym, TypeSym):
                return self._resolve_type_sym(sym)
            if isinstance(sym, StructSym):
                return self._layout_struct_sym(sym)
            raise MidwayError("E710", loc, "::".join(path.parts))

        assert isinstance(target, TypeExpr)
        return self._resolve_type_expr(target, env, allow_void=False, require_complete=True)

    def _resolve_offsetof(
        self, target: TypeExpr, fields: tuple[str, ...], env: LexicalEnv, loc: SourceLoc
    ) -> int:
        ty = self._resolve_type_expr(target, env, allow_void=False, require_complete=True)
        if not isinstance(ty, TStruct):
            raise MidwayError("E710", loc, f"@offsetof requires a struct type, got {ty}")
        total = 0
        cur: MType = ty
        for fname in fields:
            if not isinstance(cur, TStruct):
                raise MidwayError(
                    "E710", loc, f"cannot access field {fname!r} on non-struct type {cur}"
                )
            if fname not in cur.field_map:
                raise MidwayError("E706", loc, f"unknown field {fname!r} on {cur.name}")
            rf = cur.field_map[fname]
            total += rf.offset
            cur = rf.ty
        return total

    def _resolve_static_type(self, sym: StaticSym) -> MType:
        if sym.resolved_type is not None:
            return sym.resolved_type
        ty = self._resolve_type_expr(
            sym.stmt.type_expr,
            sym.env,
            allow_void=False,
            require_complete=True,
            allow_inferred_array=True,
        )
        if isinstance(ty, TArray) and ty.length == -1:
            init = sym.stmt.init
            if isinstance(init, StrLit) and isinstance(ty.elem, TPrim) and ty.elem.name == "u8":
                n = len(init.value)
            elif isinstance(init, ArrayLitExpr):
                n = len(init.elems)
            else:
                raise MidwayError("E709", sym.loc, "cannot infer [T; _] length from initializer")
            if n <= 0:
                raise MidwayError("E703", sym.loc, "inferred array length must be > 0")
            ty = TArray(ty.elem, n)
        sym.resolved_type = ty
        return ty

    def _resolve_fn_sig(
        self,
        params: tuple[Any, ...],
        ret: TypeExpr | None,
        env: LexicalEnv,
        loc: SourceLoc,
    ) -> TFn:
        if len(params) > 8:
            raise MidwayError("E801", loc, f"function has {len(params)} parameters (max 8)")
        ptypes: list[MType] = []
        for p in params:
            pty = self._resolve_type_expr(p.type_expr, env, allow_void=False, require_complete=True)
            if isinstance(pty, TStruct):
                raise MidwayError("E707", loc, f"struct parameter {p.name!r} cannot be passed by value")
            if isinstance(pty, TArray):
                raise MidwayError("E702", loc, f"array parameter {p.name!r} must be passed as pointer")
            ptypes.append(pty)
        rty: MType | None = None
        if ret is not None:
            rty = self._resolve_type_expr(ret, env, allow_void=False, require_complete=True)
            if isinstance(rty, TStruct):
                raise MidwayError("E707", loc, "struct cannot be returned by value")
            if isinstance(rty, TArray):
                raise MidwayError("E702", loc, "array cannot be returned by value")
        return TFn(tuple(ptypes), rty)

    # --- Pass P1: Lower to Pure Midway Core (.core.mw) ---

    def _emit_core_program(self) -> str:
        lines: list[str] = []
        multi = len(self.module_order) > 1
        cur_file: list[str | None] = [None]
        cur_line: list[int] = [0]
        cur_pinned: list[bool] = [False]

        def add_line(text: str) -> None:
            lines.append(text)
            if not cur_pinned[0]:
                cur_line[0] += 1

        def emit_line_tag(loc: SourceLoc, pad: str, pin: bool = False) -> None:
            if cur_pinned[0] == pin and cur_file[0] == loc.file and cur_line[0] == loc.line:
                return
            directive = "@bigline" if pin else "@line"
            if cur_file[0] != loc.file:
                lines.append(f"{pad}{directive} {loc.line} {escape_bytes(loc.file.encode('cp437'))}")
            else:
                lines.append(f"{pad}{directive} {loc.line}")
            cur_file[0] = loc.file
            cur_line[0] = loc.line
            cur_pinned[0] = pin

        if multi:
            add_line("__mods {")
            for mod in self.module_order:
                add_line(f"  m{mod.mod_index} {{")
                self._emit_scope_body(
                    mod, indent=2, multi=True, add_line=add_line, emit_line_tag=emit_line_tag
                )
                add_line("  }")
            add_line("}")
            # Emit all @outputs at file top-level
            for out_st, out_env, out_mod in self.outputs:
                emit_line_tag(out_st.loc, "")
                tpath = self._lower_path(out_st.target, out_env, multi=True)
                if not tpath.startswith("::"):
                    tpath = f"::__mods::m{out_mod.mod_index}::{tpath}"
                add_line(f"@output {escape_bytes(out_st.outfile)} {tpath}")
        else:
            mod = self.module_order[0]
            self._emit_scope_body(
                mod, indent=0, multi=False, add_line=add_line, emit_line_tag=emit_line_tag
            )

        return "\n".join(lines) + ("\n" if lines else "")

    def _scope_rooted_parts(self, sc: Scope, multi: bool) -> list[str] | None:
        parts: list[str] = []
        cur: Scope | None = sc
        while cur is not None and cur.parent is not None:
            if cur.name is None:
                return None
            parts.append(cur.name)
            cur = cur.parent
        parts.reverse()
        if multi:
            root = sc.root()
            return ["__mods", f"m{root.mod_index}", *parts]
        return parts

    def _lower_path(self, expr: PathExpr, env: LexicalEnv, multi: bool, top: bool = True) -> str:
        parts = expr.parts
        first = parts[0]

        if not expr.rooted and first in env.params:
            arg = env.params[first]
            if len(parts) == 1:
                if arg.is_reg:
                    raise MidwayError("E505", expr.loc, f"register parameter {first!r} used as integer")
                if arg.is_str and isinstance(arg.pure_val, bytes):
                    return escape_bytes(arg.pure_val)
                if arg.is_pure_int and isinstance(arg.pure_val, int):
                    return str(arg.pure_val)
                return self._lower_expr(arg.expr, arg.env, multi, top=top)
            if isinstance(arg.expr, PathExpr):
                prefix = self._lower_path(arg.expr, arg.env, multi, top=True)
                return prefix + "::" + "::".join(parts[1:])

        # In multi-file mode, rewrite rooted paths and ImportSym/cross-module paths via ::__mods::mK
        if multi:
            if expr.rooted:
                root_sc = (env.tmpl_scope or env.scope).root()
                # Check if first segment is an ImportSym on root_sc
                if first in root_sc.members and isinstance(root_sc.members[first], ImportSym):
                    imp = root_sc.members[first]
                    return "::__mods::" + f"m{imp.target_module.mod_index}" + (
                        "::" + "::".join(parts[1:]) if len(parts) > 1 else ""
                    )
                return f"::__mods::m{root_sc.mod_index}::" + "::".join(parts)

            # Walk lexical chain to see if leading segment is an ImportSym or in a different module
            s: Scope | None = env.tmpl_scope if env.tmpl_scope is not None else env.scope
            if env.tmpl_scope is not None and first in env.scope.members:
                s = env.scope
            while s is not None:
                if first in s.members:
                    sym = s.members[first]
                    if isinstance(sym, ImportSym):
                        return f"::__mods::m{sym.target_module.mod_index}" + (
                            "::" + "::".join(parts[1:]) if len(parts) > 1 else ""
                        )
                    if s.root() is not env.scope.root():
                        bp = self._scope_rooted_parts(s, multi=True)
                        if bp is not None:
                            return "::" + "::".join([*bp, *parts])
                    break
                s = s.parent

        # Qualify free variables captured from a @tmpl's definition-site scope
        if not expr.rooted and env.tmpl_scope is not None and first not in env.scope.members:
            s = env.tmpl_scope
            while s is not None:
                if first in s.members:
                    sym = s.members[first]
                    if isinstance(sym, ImportSym) and multi:
                        return f"::__mods::m{sym.target_module.mod_index}" + (
                            "::" + "::".join(parts[1:]) if len(parts) > 1 else ""
                        )
                    bp = self._scope_rooted_parts(s, multi=multi)
                    if bp is not None:
                        return "::" + "::".join([*bp, *parts])
                    break
                s = s.parent

        # Handle bool/null literal names if not bound in scope
        if not expr.rooted and len(parts) == 1 and first in ("true", "false", "null"):
            try:
                self._resolve_symbol_raw(expr, env)
            except MidwayError as exc:
                if exc.code == "E301":
                    return "1" if first == "true" else "0"

        prefix = "::" if expr.rooted else ""
        return prefix + "::".join(parts)

    def _lower_expr(self, expr: Expr, env: LexicalEnv, multi: bool, top: bool = True) -> str:
        if isinstance(expr, IntLit):
            return str(expr.value)
        if isinstance(expr, StrLit):
            return escape_bytes(expr.value)
        if isinstance(expr, PcExpr):
            return "@pc"
        if isinstance(expr, (SizeofExpr, AlignofExpr)):
            ty = self._resolve_sizeof_target(expr.target, env, expr.loc)
            return str(ty.size if isinstance(expr, SizeofExpr) else ty.align)
        if isinstance(expr, OffsetofExpr):
            return str(self._resolve_offsetof(expr.target, expr.fields, env, expr.loc))
        if isinstance(expr, AddrOfExpr):
            return self._lower_path(expr.target, env, multi, top=top)
        if isinstance(expr, PathExpr):
            return self._lower_path(expr, env, multi, top=top)
        if isinstance(expr, UnaryExpr):
            inner = self._lower_expr(expr.operand, env, multi, top=False)
            s = f"{expr.op}{inner}"
            return s if top else f"({s})"
        if isinstance(expr, BinaryExpr):
            ls = self._lower_expr(expr.left, env, multi, top=False)
            rs = self._lower_expr(expr.right, env, multi, top=False)
            s = f"{ls} {expr.op} {rs}"
            return s if top else f"({s})"
        if isinstance(expr, TernaryExpr):
            cs = self._lower_expr(expr.cond, env, multi, top=False)
            ts = self._lower_expr(expr.then_expr, env, multi, top=False)
            es = self._lower_expr(expr.else_expr, env, multi, top=False)
            s = f"{cs} ? {ts} : {es}"
            return s if top else f"({s})"
        raise MidwayError("E200", expr.loc, f"cannot lower expression {type(expr).__name__}")

    def _lower_str_arg(self, expr: Expr, env: LexicalEnv, loc: SourceLoc, directive: str) -> str:
        if isinstance(expr, StrLit):
            return escape_bytes(expr.value)
        if isinstance(expr, PathExpr) and not expr.rooted and len(expr.parts) == 1:
            pname = expr.parts[0]
            if pname in env.params:
                arg = env.params[pname]
                if arg.is_str and isinstance(arg.pure_val, bytes):
                    return escape_bytes(arg.pure_val)
                raise MidwayError("E505", arg.expr.loc, f"parameter {pname!r} expected string")
        return self._lower_expr(expr, env, False)

    def _lower_operand(
        self, op: Operand, env: LexicalEnv, multi: bool, mnemonic: str = "", op_idx: int = 0
    ) -> str:
        if isinstance(op, ExprOperand):
            if (
                isinstance(op.expr, PathExpr)
                and not op.expr.rooted
                and len(op.expr.parts) == 1
                and op.expr.parts[0] in env.params
            ):
                pname = op.expr.parts[0]
                arg = env.params[pname]
                if arg.is_reg and isinstance(arg.pure_val, str):
                    return arg.pure_val
                # Check if operand 0 must be a register (catch non-reg @tmpl arg as [E505])
                if op_idx == 0 and mnemonic not in (
                    "j", "jal", "call", "tail", "c.j", "c.jal",
                    "fence", "fence.i", "ecall", "ebreak", "mret", "wfi", "nop", "ret",
                ):
                    if arg.is_pure_int or arg.is_str:
                        raise MidwayError("E505", op.loc, f"parameter {pname!r} expected register")
            return self._lower_expr(op.expr, env, multi, top=True)
        if isinstance(op, MemOperand):
            base = op.base
            if base in env.params:
                arg = env.params[base]
                if arg.is_reg and isinstance(arg.pure_val, str):
                    base = arg.pure_val
                else:
                    raise MidwayError("E505", op.loc, f"parameter {base!r} expected register")
            if op.offset is None:
                return f"({base})"
            off_s = self._lower_expr(op.offset, env, multi, top=False)
            return f"{off_s}({base})"
        return ""

    def _emit_scope_body(
        self,
        sc: Scope,
        indent: int,
        multi: bool,
        add_line: Any,
        emit_line_tag: Any,
    ) -> None:
        pad = "  " * indent
        sc_env = LexicalEnv(sc)

        # Static declarations (@const and @use — @type/@struct/@tmpl/@import are erased)
        for st in sc.raw_stmts:
            if isinstance(st, ConstStmt):
                emit_line_tag(st.loc, pad)
                add_line(f"{pad}@const {st.name} = {self._lower_expr(st.expr, sc_env, multi)}")
            elif isinstance(st, TypedConstStmt):
                emit_line_tag(st.loc, pad)
                add_line(f"{pad}@const {st.name} = {self._lower_expr(st.expr, sc_env, multi)}")
            elif isinstance(st, UseStmt):
                if st.wildcard:
                    emit_line_tag(st.loc, pad)
                    tpath = self._lower_path(PathExpr(st.rooted, st.parts, st.loc), sc_env, multi)
                    add_line(f"{pad}@use {tpath}::*")
                else:
                    target = self._lookup_static_scope_path(sc, st.rooted, st.parts)
                    if isinstance(target, (TypeSym, StructSym)):
                        continue
                    emit_line_tag(st.loc, pad)
                    prefix = f"{st.alias} " if st.alias else ""
                    tpath = self._lower_path(PathExpr(st.rooted, st.parts, st.loc), sc_env, multi)
                    add_line(f"{pad}{prefix}@use {tpath}")

        opt_ctx: _ScopeOptCtx | None = None
        if sc.kind != "namespace" and self.opt_mode != "basic":
            fn_cnt = sum(1 for es in sc.elab_stmts if isinstance(es.stmt, FnStmt))
            opt_ctx = _ScopeOptCtx(fn_count=fn_cnt)

        self._emit_elab_stmts(
            sc.elab_stmts, indent, multi, add_line, emit_line_tag, in_norvc=False, opt_ctx=opt_ctx
        )

        # Emit per-scope deduplicated string pool and shared save/restore stubs
        if opt_ctx is not None:
            if opt_ctx.used_stubs:
                from .fn_codegen_o1 import emit_save_restore_stubs

                emit_save_restore_stubs(opt_ctx.used_stubs, pad, add_line, compress=True)
            for slbl, raw in opt_ctx.str_order:
                add_line(f"{pad}{slbl}:")
                add_line(f"{pad}@text {escape_bytes(raw + b'\x00')}")

    def _emit_elab_stmts(
        self,
        elab_stmts: list[ElabStmt],
        indent: int,
        multi: bool,
        add_line: Any,
        emit_line_tag: Any,
        in_norvc: bool = False,
        opt_ctx: _ScopeOptCtx | None = None,
    ) -> None:
        pad = "  " * indent
        for es in elab_stmts:
            st = es.stmt
            env = es.env

            if isinstance(st, OutputStmt):
                if not multi:
                    emit_line_tag(st.loc, pad)
                    add_line(
                        f"{pad}@output {escape_bytes(st.outfile)} {self._lower_path(st.target, env, multi)}"
                    )
                continue

            if isinstance(st, ScopeStmt):
                child = env.scope
                at_env = child.at_env or env
                emit_line_tag(st.loc, pad)
                add_line(f"{pad}{self._format_at_header(st, at_env, multi)}")
                self._emit_scope_body(child, indent + 1, multi, add_line, emit_line_tag)
                add_line(f"{pad}}}")
                continue

            if isinstance(st, _ExpandedNorvc):
                emit_line_tag(st.loc, pad)
                add_line(f"{pad}@norvc {{")
                self._emit_elab_stmts(
                    st.items, indent + 1, multi, add_line, emit_line_tag, in_norvc=True, opt_ctx=opt_ctx
                )
                add_line(f"{pad}}}")
                continue

            if isinstance(st, StaticStmt):
                sym = env.scope.members[st.name]
                assert isinstance(sym, StaticSym)
                self._emit_static_lowered(sym, pad, multi, add_line, emit_line_tag)
                continue

            if isinstance(st, AsmFnStmt):
                sym = env.scope.members[st.name]
                assert isinstance(sym, AsmFnSym)
                assert sym.body_scope is not None
                emit_line_tag(st.loc, pad)
                add_line(f"{pad}@align 4")
                add_line(f"{pad}{st.name}:")
                add_line(f"{pad}{{")
                self._emit_scope_body(
                    sym.body_scope, indent + 1, multi, add_line, emit_line_tag
                )
                add_line(f"{pad}}}")
                continue

            if isinstance(st, FnStmt):
                sym = env.scope.members[st.name]
                assert isinstance(sym, FnSym)
                self._lower_fn(
                    sym, pad, multi, add_line, emit_line_tag, in_norvc=in_norvc, opt_ctx=opt_ctx
                )
                continue

            emit_line_tag(st.loc, pad)
            if isinstance(st, LabelStmt):
                add_line(f"{pad}{st.name}:")
            elif isinstance(st, AlignStmt):
                add_line(f"{pad}@align {self._lower_expr(st.expr, env, multi)}")
            elif isinstance(st, AssertStmt):
                if st.message is not None:
                    msg_s = self._lower_str_arg(st.message, env, st.loc, "@assert")
                    add_line(
                        f"{pad}@assert {self._lower_expr(st.expr, env, multi)}, {msg_s}"
                    )
                else:
                    add_line(f"{pad}@assert {self._lower_expr(st.expr, env, multi)}")
            elif isinstance(st, DataStmt):
                vals = ", ".join(self._lower_expr(v, env, multi) for v in st.values)
                add_line(f"{pad}{st.directive} {vals}")
            elif isinstance(st, TextStmt):
                add_line(f"{pad}@text {self._lower_str_arg(st.expr, env, st.loc, '@text')}")
            elif isinstance(st, BitsStmt):
                add_line(
                    f"{pad}{st.directive} {self._lower_str_arg(st.expr, env, st.loc, st.directive)}"
                )
            elif isinstance(st, IncbinStmt):
                add_line(f"{pad}@incbin {self._lower_incbin_arg(st, env, multi)}")
            elif isinstance(st, FillStmt):
                add_line(
                    f"{pad}@fill {self._lower_expr(st.count, env, multi)}, "
                    f"{self._lower_expr(st.byte, env, multi)}"
                )
            elif isinstance(st, Crc32Stmt):
                tgts = ", ".join(self._lower_path(t, env, multi) for t in st.targets)
                add_line(f"{pad}@crc32 {tgts}")
            elif isinstance(st, PlaceStmt):
                prefix = f"{st.alias} " if st.alias else ""
                add_line(f"{pad}{prefix}@place {self._lower_path(st.target, env, multi)}")
            elif isinstance(st, DisplaceStmt):
                prefix = f"{st.alias} " if st.alias else ""
                add_line(f"{pad}{prefix}@displace {self._lower_path(st.target, env, multi)}")
            elif isinstance(st, InsnStmt):
                if st.operands:
                    ops = ", ".join(
                        self._lower_operand(o, env, multi, st.mnemonic, idx)
                        for idx, o in enumerate(st.operands)
                    )
                    add_line(f"{pad}{st.mnemonic} {ops}")
                else:
                    add_line(f"{pad}{st.mnemonic}")

    def _lower_incbin_arg(self, st: IncbinStmt, env: LexicalEnv, multi: bool) -> str:
        # Resolve relative @incbin path against its original source file directory
        raw_bytes: bytes | None = None
        base_scope = env.tmpl_scope or env.scope
        if isinstance(st.expr, StrLit):
            raw_bytes = st.expr.value
        elif isinstance(st.expr, PathExpr) and not st.expr.rooted and len(st.expr.parts) == 1:
            pname = st.expr.parts[0]
            if pname in env.params:
                arg = env.params[pname]
                if not arg.is_str:
                    raise MidwayError("E505", arg.expr.loc, f"parameter {pname!r} expected string")
                raw_bytes = arg.pure_val  # type: ignore[assignment]
                base_scope = arg.env.scope
        if raw_bytes is not None:
            raw_str = raw_bytes.decode("cp437")
            root_fp = base_scope.root().file_path
            cur_dir = root_fp.parent if root_fp is not None else Path(".")
            p = Path(raw_str)
            if not p.is_absolute():
                cand = cur_dir / p
                if cand.is_file():
                    return escape_bytes(str(cand.resolve()).encode("cp437"))
            return escape_bytes(raw_bytes)
        return self._lower_expr(st.expr, env, multi)

    def _format_at_header(self, st: ScopeStmt, env: LexicalEnv, multi: bool) -> str:
        name_part = f"{st.name} " if st.name else ""
        align_part = (
            f"@align {self._lower_expr(st.align_expr, env, multi)} "
            if st.align_expr is not None
            else ""
        )
        if st.at_kind == "pending":
            return f"{name_part}@at ? {align_part}{{"
        if st.at_kind == "range":
            if st.start_expr is not None and st.end_expr is not None:
                s = self._lower_expr(st.start_expr, env, multi)
                e = self._lower_expr(st.end_expr, env, multi)
                return f"{name_part}@at {s}..{e} {align_part}{{"
            if st.start_expr is not None:
                s = self._lower_expr(st.start_expr, env, multi)
                return f"{name_part}@at {s} {align_part}{{"
            assert st.end_expr is not None
            e = self._lower_expr(st.end_expr, env, multi)
            return f"{name_part}@at ..{e} {align_part}{{"
        return f"{name_part}{align_part}{{"

    def _emit_static_lowered(
        self,
        sym: StaticSym,
        pad: str,
        multi: bool,
        add_line: Any,
        emit_line_tag: Any,
    ) -> None:
        ty = self._resolve_static_type(sym)
        emit_line_tag(sym.loc, pad, pin=True)
        if ty.align > 1:
            add_line(f"{pad}@align {ty.align}")
        add_line(f"{pad}{sym.name}:")
        self._emit_typed_data(ty, sym.stmt.init, sym.env, sym.loc, pad, multi, add_line)

    def _emit_typed_data(
        self,
        ty: MType,
        init: Expr | None,
        env: LexicalEnv,
        loc: SourceLoc,
        pad: str,
        multi: bool,
        add_line: Any,
    ) -> None:
        if isinstance(ty, TPrim):
            if init is None:
                add_line(f"{pad}@fill {ty.size}, 0")
                return
            if isinstance(init, (StrLit, ArrayLitExpr, StructLitExpr, AddrOfExpr)):
                raise MidwayError("E709", loc, f"invalid initializer for {ty}")
            dir_map = {
                "u8": "@u8",
                "i8": "@i8",
                "u16": "@u16",
                "i16": "@i16",
                "u32": "@u32",
                "i32": "@i32",
                "bool": "@u8",
            }
            add_line(f"{pad}{dir_map[ty.name]} {self._lower_expr(init, env, multi)}")
            return

        if isinstance(ty, (TPtr, TFn)):
            if init is None:
                add_line(f"{pad}@u32 0")
                return
            if isinstance(init, (StrLit, ArrayLitExpr, StructLitExpr)):
                raise MidwayError("E709", loc, f"invalid initializer for {ty}")
            add_line(f"{pad}@u32 {self._lower_expr(init, env, multi)}")
            return

        if isinstance(ty, TArray):
            if init is None:
                if isinstance(ty.elem, TStruct):
                    for _ in range(ty.length):
                        self._emit_typed_data(ty.elem, None, env, loc, pad, multi, add_line)
                else:
                    add_line(f"{pad}@fill {ty.size}, 0")
                return
            if isinstance(init, StrLit):
                if not (isinstance(ty.elem, TPrim) and ty.elem.name == "u8"):
                    raise MidwayError("E709", loc, "string initializer requires [u8; N]")
                if len(init.value) != ty.length:
                    raise MidwayError(
                        "E709",
                        loc,
                        f"string length {len(init.value)} does not match [u8; {ty.length}]",
                    )
                add_line(f"{pad}@text {escape_bytes(init.value)}")
                return
            if isinstance(init, ArrayLitExpr):
                if len(init.elems) != ty.length:
                    raise MidwayError(
                        "E709",
                        loc,
                        f"array literal length {len(init.elems)} does not match {ty}",
                    )
                for el in init.elems:
                    self._emit_typed_data(ty.elem, el, env, el.loc, pad, multi, add_line)
                return
            raise MidwayError("E709", loc, f"invalid initializer for {ty}")

        if isinstance(ty, TStruct):
            provided: dict[str, Expr] = {}
            if init is not None:
                if not isinstance(init, StructLitExpr):
                    raise MidwayError("E709", loc, f"expected struct literal for {ty.name}")
                lit_ty = self._resolve_type_expr(
                    NamedTypeExpr(init.type_path, init.loc), env, allow_void=False, require_complete=True
                )
                if lit_ty is not ty:
                    raise MidwayError("E702", init.loc, f"struct literal type mismatch: expected {ty}")
                for sf in init.fields:
                    if sf.name not in ty.field_map:
                        raise MidwayError("E706", sf.loc, f"unknown field {sf.name!r} on {ty.name}")
                    if sf.name in provided:
                        raise MidwayError("E706", sf.loc, f"duplicate field {sf.name!r}")
                    provided[sf.name] = sf.value
                if not init.has_dotdot and len(provided) != len(ty.fields):
                    raise MidwayError("E708", init.loc, f"missing fields in {ty.name} literal without '..'")

            cur_off = 0
            for rf in ty.fields:
                if rf.offset > cur_off:
                    add_line(f"{pad}@fill {rf.offset - cur_off}, 0")
                    cur_off = rf.offset
                if rf.name in provided:
                    self._emit_typed_data(rf.ty, provided[rf.name], env, loc, pad, multi, add_line)
                elif rf.default_expr is not None:
                    self._emit_typed_data(
                        rf.ty, rf.default_expr, rf.default_env or env, loc, pad, multi, add_line
                    )
                else:
                    self._emit_typed_data(rf.ty, None, env, loc, pad, multi, add_line)
                cur_off += rf.ty.size
            if ty.size > cur_off:
                add_line(f"{pad}@fill {ty.size - cur_off}, 0")
            return

        raise MidwayError("E709", loc, f"unsupported static type {ty}")

    def _lower_fn(
        self,
        sym: FnSym,
        pad: str,
        multi: bool,
        add_line: Any,
        emit_line_tag: Any,
        *,
        in_norvc: bool = False,
        opt_ctx: _ScopeOptCtx | None = None,
    ) -> None:
        if self.opt_mode != "basic":
            from .fn_codegen_o1 import lower_fn_o1

            lower_fn_o1(
                self, sym, pad, multi, add_line, emit_line_tag, in_norvc=in_norvc, opt_ctx=opt_ctx
            )
        else:
            from .fn_codegen import lower_fn_o0

            lower_fn_o0(self, sym, pad, multi, add_line, emit_line_tag)
