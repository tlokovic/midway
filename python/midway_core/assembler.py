"""Midway Core assembler: Stratum-1 indexing, Stratum-2 elaboration, layout, emission."""

from __future__ import annotations

import os
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import MidwayError, SourceLoc
from .lexer import tokenize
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
    IfStmt,
    ImportStmt,
    IncbinStmt,
    InsnStmt,
    InstStmt,
    IntLit,
    LabelStmt,
    MemOperand,
    NorvcStmt,
    OutputStmt,
    Parser,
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
from .rv32 import REGS, encode_insn, insn_size, is_reserved_word

_RESERVED_MEMBERS = frozenset({"start", "end", "size"})
_MAX_NON_TAIL_DEPTH = 256
_MAX_EXPANSION_STEPS = 50_000


# --- 64-bit signed arithmetic helpers ---


def _s64(v: int) -> int:
    v &= 0xFFFFFFFFFFFFFFFF
    return v - 0x10000000000000000 if v >= 0x8000000000000000 else v


def _div_trunc64(a: int, b: int, loc: SourceLoc) -> int:
    if b == 0:
        raise MidwayError("E602", loc)
    q = abs(a) // abs(b)
    if (a < 0) ^ (b < 0):
        q = -q
    return _s64(q)


def _rem_trunc64(a: int, b: int, loc: SourceLoc) -> int:
    if b == 0:
        raise MidwayError("E602", loc)
    r = abs(a) % abs(b)
    if a < 0:
        r = -r
    return _s64(r)


def _shl64(a: int, b: int, loc: SourceLoc) -> int:
    if b < 0 or b >= 64:
        raise MidwayError("E603", loc, f"shift count {b}")
    return _s64(a << b)


def _shr64(a: int, b: int, loc: SourceLoc) -> int:
    if b < 0 or b >= 64:
        raise MidwayError("E603", loc, f"shift count {b}")
    return _s64(a >> b)


# --- Template / Lexical Environment ---


@dataclass
class BoundArg:
    expr: Expr
    env: LexicalEnv
    pure_val: int | bytes | str | None = None
    is_pure_int: bool = False
    is_str: bool = False
    is_reg: bool = False
    pc_snapshot: int | None = None


@dataclass
class LexicalEnv:
    scope: Scope
    params: dict[str, BoundArg] = field(default_factory=dict)
    parent_env: LexicalEnv | None = None
    tmpl_scope: Scope | None = None  # non-None when inside a @tmpl expansion


# --- Symbols & Scopes ---


@dataclass
class ConstSym:
    name: str
    expr: Expr
    scope: Scope
    loc: SourceLoc
    pure_val: int | None = None
    pure_checked: bool = False
    is_pure: bool = False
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
    addr: int | None = None


@dataclass
class PlaceSym:
    alias: str
    target: Scope
    loc: SourceLoc


@dataclass
class DisplaceSym:
    alias: str
    target: Scope
    loc: SourceLoc
    addr: int | None = None  # effective address in enclosing scope


@dataclass
class ElabStmt:
    stmt: Stmt
    env: LexicalEnv


@dataclass
class LayoutItem:
    kind: str  # "pad"|"data"|"text"|"fill"|"insn"|"crc32"|"child"|"place"|"displace"
    pc: int
    size: int
    loc: SourceLoc
    payload: Any = None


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
    align_expr: Expr | None = None
    at_env: LexicalEnv | None = None
    file_path: Path | None = None
    origin_stmt: ScopeStmt | None = None

    members: dict[str, Any] = field(default_factory=dict)
    use_stmts: list[UseStmt] = field(default_factory=list)
    raw_stmts: list[Stmt] = field(default_factory=list)
    elab_stmts: list[ElabStmt] = field(default_factory=list)
    children: list[Scope] = field(default_factory=list)

    # Layout state
    resolved: bool = False
    laid_out: bool = False
    laying_out: bool = False
    start: int | None = None
    end: int | None = None
    fixed_end: int | None = None
    pc: int = 0
    placed_in: Scope | None = None
    layout_items: list[LayoutItem] = field(default_factory=list)
    has_crc32: bool = False

    def root(self) -> Scope:
        return self.module_root if self.module_root is not None else self


class Assembler:
    def __init__(
        self,
        search_dirs: list[Path] | None = None,
        out_dir: Path | None = None,
    ) -> None:
        self.search_dirs = search_dirs or []
        self.out_dir = out_dir
        self.modules: dict[str, Scope] = {}  # normalized abs path -> root Scope
        self.module_order: list[Scope] = []
        self.outputs: list[tuple[OutputStmt, LexicalEnv, Path]] = []
        self.assertions: list[tuple[AssertStmt, LexicalEnv, int | None]] = []
        self.incbin_files: list[Path] = []
        self.expansion_steps = 0

    def input_files(self) -> list[Path]:
        """Return deduplicated list of all input files (entry, @import, @incbin)."""
        seen: set[str] = set()
        result: list[Path] = []
        for mod in self.module_order:
            if mod.file_path is not None:
                key = self._norm_file_key(mod.file_path)
                if key not in seen:
                    seen.add(key)
                    result.append(mod.file_path)
        for p in self.incbin_files:
            key = self._norm_file_key(p)
            if key not in seen:
                seen.add(key)
                result.append(p)
        return result

    # --- Public Entry Point ---

    def assemble(
        self, entry_path: Path, emit_expanded: bool = False
    ) -> tuple[dict[Path, bytes], str | None]:
        entry_abs = entry_path.resolve()
        if not entry_abs.is_file():
            raise MidwayError("E309", SourceLoc(str(entry_path), 1), "entry file not found")

        # Pass C0a: Load module graph (deduplicated, cyclic @import allowed)
        self._load_module(entry_abs, entry_path.name)

        # Pass C0b: Stratum-1 static indexing across all modules
        for mod in self.module_order:
            self._index_static_scope(mod, mod.raw_stmts, in_dynamic=False)

        # Pass C0c: Resolve @use aliases (iteratively until fixed point)
        self._resolve_all_uses()

        # Pass C0d: Evaluate pure @const values
        for mod in self.module_order:
            self._eval_pure_consts_in_scope(mod)

        # Pass C0e: Stratum-2 elaboration (@if/@elif/@else and @inst)
        for mod in self.module_order:
            self._elaborate_scope(mod, LexicalEnv(mod))

        expanded_dump: str | None = None
        if emit_expanded:
            expanded_dump = self._format_expanded()

        # Pass C1: Layout & Sizing of all anchored scopes
        for mod in self.module_order:
            self._layout_namespace_children(mod)

        # Pass C1.5: Evaluate compile-time @assert directives
        for st, env, pc in self.assertions:
            msg_text: str | None = None
            if st.message is not None:
                raw_msg = self._eval_str(st.message, env, st.loc, directive="@assert")
                msg_text = raw_msg.decode("cp437", errors="replace")
            val = self._eval_expr(st.expr, env, tier="final", pc=pc)
            assert val is not None
            if val == 0:
                raise MidwayError("E614", st.loc, msg_text)

        # Pass C2: Emit all @output targets & patch @crc32
        emitted: dict[Path, bytes] = {}
        seen_out: dict[str, SourceLoc] = {}
        for out_stmt, env, src_dir in self.outputs:
            target = self._resolve_scope_path(out_stmt.target, env, for_output=True)
            if target.kind == "namespace" or not target.resolved:
                raise MidwayError("E412", out_stmt.loc)
            rel_str = out_stmt.outfile.decode("cp437")
            base_dir = self.out_dir if self.out_dir is not None else src_dir
            out_path = (base_dir / rel_str).resolve()
            norm_key = os.path.normcase(os.path.normpath(str(out_path)))
            if norm_key in seen_out:
                raise MidwayError("E413", out_stmt.loc, f"duplicate output {rel_str!r}")
            seen_out[norm_key] = out_stmt.loc

            buf = self._emit_output_scope(target)
            emitted[out_path] = bytes(buf)

        return emitted, expanded_dump

    # --- Pass C0a: Module Loading ---

    def _norm_file_key(self, p: Path) -> str:
        return os.path.normpath(str(p.resolve())).replace("\\", "/")

    def _load_module(self, abs_path: Path, display_name: str) -> Scope:
        key = self._norm_file_key(abs_path)
        if key in self.modules:
            return self.modules[key]

        data = abs_path.read_bytes()
        tokens = tokenize(data, display_name)
        stmts = Parser(tokens).parse_file()

        mod = Scope(
            name=None,
            kind="namespace",
            parent=None,
            module_root=None,
            loc=SourceLoc(display_name, 1),
            file_path=abs_path,
            raw_stmts=list(stmts),
        )
        mod.module_root = mod
        self.modules[key] = mod
        self.module_order.append(mod)

        # Scan top-level @import statements immediately so module graph is complete
        for st in stmts:
            if isinstance(st, ImportStmt):
                self._check_member_name(mod, st.alias, st.loc)
                imp_path = self._resolve_import_path(st.path.decode("cp437"), abs_path.parent, st.loc)
                rel_disp = st.path.decode("cp437")
                target_mod = self._load_module(imp_path, rel_disp)
                mod.members[st.alias] = ImportSym(st.alias, target_mod, st.loc)
        return mod

    def _resolve_import_path(self, raw_path: str, cur_dir: Path, loc: SourceLoc) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            if p.is_file():
                return p.resolve()
            raise MidwayError("E309", loc, raw_path)
        cand = (cur_dir / p).resolve()
        if cand.is_file():
            return cand
        for sd in self.search_dirs:
            cand2 = (sd / p).resolve()
            if cand2.is_file():
                return cand2
        raise MidwayError("E309", loc, raw_path)

    def _resolve_incbin_path(self, raw_path: str, cur_dir: Path, loc: SourceLoc) -> Path:
        p = Path(raw_path)
        if p.is_absolute():
            if p.is_file():
                return p.resolve()
            raise MidwayError("E612", loc, raw_path)
        cand = (cur_dir / p).resolve()
        if cand.is_file():
            return cand
        for sd in self.search_dirs:
            cand2 = (sd / p).resolve()
            if cand2.is_file():
                return cand2
        raise MidwayError("E612", loc, raw_path)

    # --- Pass C0b: Stratum-1 Static Indexing ---

    def _check_member_name(self, scope: Scope, name: str, loc: SourceLoc, is_use: bool = False) -> None:
        if name in _RESERVED_MEMBERS:
            raise MidwayError("E303", loc, f"reserved member name {name!r}")
        if is_reserved_word(name):
            raise MidwayError("E200", loc, f"reserved RISC-V word {name!r} cannot be used as an identifier")
        if name in scope.members:
            raise MidwayError("E308" if is_use else "E302", loc, f"duplicate {name!r}")

    def _index_static_scope(self, scope: Scope, stmts: list[Stmt], in_dynamic: bool) -> None:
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

            if isinstance(st, IfStmt):
                for br in st.branches:
                    self._validate_no_static_in_dynamic(br.body)
                continue

            if isinstance(st, ScopeStmt):
                child = self._create_child_scope(scope, st, LexicalEnv(scope))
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

    def _validate_no_static_in_dynamic(self, stmts: tuple[Stmt, ...]) -> None:
        for st in stmts:
            if isinstance(st, (ImportStmt, ConstStmt, TmplStmt, UseStmt)):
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
            align_expr=st.align_expr,
            at_env=env,
            origin_stmt=st,
            raw_stmts=list(st.body),
            resolved=(kind == "anchored"),
        )

    # --- Pass C0c: Resolve @use ---

    def _collect_all_scopes(self, scope: Scope, out: list[Scope]) -> None:
        out.append(scope)
        for ch in scope.children:
            self._collect_all_scopes(ch, out)

    def _resolve_all_uses(self) -> None:
        all_scopes: list[Scope] = []
        for mod in self.module_order:
            self._collect_all_scopes(mod, all_scopes)

        # Track pending use directives; iterate until all resolved (handles chained @use)
        pending: list[tuple[Scope, UseStmt]] = []
        for sc in all_scopes:
            for u in sc.use_stmts:
                pending.append((sc, u))

        while pending:
            progressed = False
            still: list[tuple[Scope, UseStmt]] = []
            last_err: MidwayError | None = None
            for sc, u in pending:
                try:
                    self._apply_use(sc, u)
                    progressed = True
                except MidwayError as exc:
                    if exc.code == "E307":
                        last_err = exc
                        still.append((sc, u))
                    else:
                        raise
            if not still:
                break
            if not progressed:
                assert last_err is not None
                raise last_err
            pending = still

    def _lookup_static_path(self, start_scope: Scope, rooted: bool, parts: tuple[str, ...]) -> Any:
        cur: Any = None
        if rooted:
            cur = start_scope.root().members.get(parts[0])
        else:
            s: Scope | None = start_scope
            while s is not None:
                if parts[0] in s.members:
                    cur = s.members[parts[0]]
                    break
                s = s.parent
        if cur is None:
            return None
        for seg in parts[1:]:
            if isinstance(cur, ImportSym):
                cur = cur.target_module
            if isinstance(cur, Scope):
                cur = cur.members.get(seg)
            else:
                return None
            if cur is None:
                return None
        if isinstance(cur, ImportSym):
            return cur.target_module
        return cur

    def _apply_use(self, scope: Scope, u: UseStmt) -> None:
        if u.wildcard:
            target = self._lookup_static_path(scope, u.rooted, u.parts)
            if not isinstance(target, Scope):
                raise MidwayError("E307", u.loc, "::".join(u.parts))
            # Index labels inside target if it's a layout scope with static labels
            self._preindex_static_labels(target)
            for k, sym in list(target.members.items()):
                if isinstance(sym, ImportSym) or k in _RESERVED_MEMBERS or k.startswith("__"):
                    continue
                if k in scope.members:
                    if scope.members[k] is not sym:
                        raise MidwayError("E308", u.loc, f"conflicting @use name {k!r}")
                else:
                    scope.members[k] = sym
            return

        if len(u.parts) < 2:
            raise MidwayError("E307", u.loc, "::".join(u.parts))
        parent_sc = self._lookup_static_path(scope, u.rooted, u.parts[:-1])
        if not isinstance(parent_sc, Scope):
            raise MidwayError("E307", u.loc, "::".join(u.parts))
        self._preindex_static_labels(parent_sc)
        sym_name = u.parts[-1]
        if sym_name not in parent_sc.members or isinstance(parent_sc.members[sym_name], ImportSym):
            raise MidwayError("E307", u.loc, "::".join(u.parts))
        sym = parent_sc.members[sym_name]
        bind_name = u.alias if u.alias is not None else sym_name
        if bind_name in _RESERVED_MEMBERS:
            raise MidwayError("E303", u.loc, f"reserved member name {bind_name!r}")
        if bind_name in scope.members and scope.members[bind_name] is not sym:
            raise MidwayError("E308", u.loc, f"conflicting @use name {bind_name!r}")
        scope.members[bind_name] = sym

    def _preindex_static_labels(self, scope: Scope) -> None:
        """Register top-level static labels in a scope so @use can alias them."""
        for st in scope.raw_stmts:
            if isinstance(st, LabelStmt):
                if st.name in _RESERVED_MEMBERS:
                    raise MidwayError("E303", st.loc, st.name)
                if is_reserved_word(st.name):
                    raise MidwayError("E200", st.loc, f"reserved word {st.name!r}")
                if st.name not in scope.members:
                    scope.members[st.name] = LabelSym(st.name, scope, st.loc)

    # --- Pass C0d: Pure @const Evaluation ---

    def _eval_pure_consts_in_scope(self, scope: Scope) -> None:
        for sym in list(scope.members.values()):
            if isinstance(sym, ConstSym):
                self._try_eval_pure_const(sym)
        for ch in scope.children:
            self._eval_pure_consts_in_scope(ch)

    def _try_eval_pure_const(self, sym: ConstSym) -> int | None:
        if sym.pure_checked:
            return sym.pure_val if sym.is_pure else None
        if sym.evaluating:
            raise MidwayError("E310", sym.loc, sym.name)
        sym.evaluating = True
        try:
            val = self._eval_expr(sym.expr, LexicalEnv(sym.scope), tier="pure", pc=None, allow_nonpure=True)
            sym.pure_checked = True
            if val is not None:
                sym.is_pure = True
                sym.pure_val = val
            return val
        finally:
            sym.evaluating = False

    # --- Pass C0e: Stratum-2 Elaboration (@if, @inst) ---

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
        # Iterative loop for tail-call reuse on @inst
        work_stmts: list[Stmt] | tuple[Stmt, ...] = stmts
        work_env = env
        while True:
            tail_call: tuple[TmplSym, LexicalEnv] | None = None
            n = len(work_stmts)
            for idx, st in enumerate(work_stmts):
                is_last = idx == n - 1

                if isinstance(st, (ImportStmt, ConstStmt, TmplStmt, UseStmt)):
                    continue

                if isinstance(st, OutputStmt):
                    if scope.parent is not None:
                        raise MidwayError("E202", st.loc, "@output only allowed at file top-level")
                    src_dir = scope.root().file_path.parent if scope.root().file_path else Path(".")
                    self.outputs.append((st, work_env, src_dir))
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
                        cval = self._eval_expr(br.cond, work_env, tier="pure", pc=None, allow_nonpure=False)
                        assert cval is not None
                        if cval != 0:
                            taken_body = br.body
                            break
                    if taken_body is not None:
                        # Check for tail-call @inst at end of taken branch when @if is last in @tmpl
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

                if isinstance(st, ScopeStmt):
                    # If already indexed as a static child, reuse it; otherwise create dynamically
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
                    out.append(ElabStmt(NorvcStmt(tuple(e.stmt for e in inner_out), st.loc), work_env))
                    # Preserve per-statement env by wrapping expanded norvc block
                    out[-1] = ElabStmt(_ExpandedNorvc(inner_out, st.loc), work_env)
                    continue

                # Layout-only statements check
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
                        if st.name in _RESERVED_MEMBERS:
                            raise MidwayError("E303", st.loc, st.name)
                        if is_reserved_word(st.name):
                            raise MidwayError("E200", st.loc, f"reserved word {st.name!r}")
                        if st.name in scope.members:
                            existing = scope.members[st.name]
                            if not (isinstance(existing, LabelSym) and existing.loc == st.loc):
                                raise MidwayError("E302", st.loc, f"duplicate label {st.name!r}")
                        else:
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
            if isinstance(existing, Scope) and existing.origin_stmt is st and existing.parent is parent:
                return existing
        for ch in parent.children:
            if ch.name is None and ch.origin_stmt is st and ch.parent is parent and env.tmpl_scope is None:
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
                and caller_env.params[arg_expr.parts[0]].is_reg
            ):
                src_arg = caller_env.params[arg_expr.parts[0]]
                bound[pname] = BoundArg(src_arg.expr, src_arg.env, pure_val=src_arg.pure_val, is_reg=True)
            else:
                # Eagerly evaluate pure-constant integer arguments in caller's frame
                pval = self._try_eval_pure_arg(arg_expr, caller_env)
                if pval is not None:
                    bound[pname] = BoundArg(arg_expr, caller_env, pure_val=pval, is_pure_int=True)
                else:
                    bound[pname] = BoundArg(arg_expr, caller_env)

        call_env = LexicalEnv(
            scope=caller_env.scope,
            params=bound,
            parent_env=None,
            tmpl_scope=sym.def_scope,
        )
        return sym, call_env

    def _try_eval_pure_arg(self, expr: Expr, env: LexicalEnv) -> int | None:
        try:
            return self._eval_expr(expr, env, tier="pure", pc=None, allow_nonpure=True)
        except MidwayError as exc:
            if exc.code in ("E301", "E304", "E502"):
                return None
            raise

    # --- Pass C1: Layout & Sizing ---

    def _layout_namespace_children(self, ns: Scope) -> None:
        for es in ns.elab_stmts:
            if isinstance(es.stmt, AssertStmt):
                self.assertions.append((es.stmt, es.env, None))
        for ch in ns.children:
            if ch.kind == "namespace":
                self._layout_namespace_children(ch)
            elif ch.kind == "anchored":
                self._layout_scope(ch, parent_pc=None, norvc=False)

    def _eval_scope_align(self, scope: Scope, pc: int | None) -> int:
        if scope.align_expr is None:
            return 1
        env = scope.at_env or LexicalEnv(scope.parent or scope)
        n = self._eval_expr(scope.align_expr, env, tier="layout", pc=pc)
        assert n is not None
        if n <= 0 or (n & (n - 1)) != 0:
            raise MidwayError("E407", scope.loc, f"@align {n}")
        return n

    def _layout_scope(self, scope: Scope, parent_pc: int | None, norvc: bool) -> None:
        if scope.laid_out:
            return
        if scope.laying_out:
            raise MidwayError("E414", scope.loc, scope.name or "<anon>")
        scope.laying_out = True
        try:
            env = scope.at_env or LexicalEnv(scope.parent or scope)
            align_n = self._eval_scope_align(scope, pc=None if scope.is_pending_root else parent_pc)
            if scope.at_start_expr is not None:
                start_val = self._eval_expr(scope.at_start_expr, env, tier="layout", pc=parent_pc)
                assert start_val is not None
                if parent_pc is not None and start_val < parent_pc:
                    raise MidwayError("E406", scope.loc, f"start 0x{start_val:X} < pc 0x{parent_pc:X}")
                if align_n > 1 and (start_val % align_n) != 0:
                    raise MidwayError(
                        "E407", scope.loc, f"explicit start 0x{start_val:X} not aligned to {align_n}"
                    )
            else:
                assert parent_pc is not None
                start_val = parent_pc
                if align_n > 1:
                    rem = start_val % align_n
                    if rem != 0:
                        start_val += align_n - rem
            scope.start = start_val

            if scope.at_end_expr is not None:
                end_val = self._eval_expr(scope.at_end_expr, env, tier="layout", pc=scope.start)
                assert end_val is not None
                if end_val < scope.start:
                    raise MidwayError("E404", scope.loc, f"end 0x{end_val:X} < start 0x{scope.start:X}")
                scope.fixed_end = end_val
                scope.end = end_val

            scope.pc = scope.start
            scope.layout_items = []
            self._layout_stmt_list(scope, scope.elab_stmts, norvc=norvc)

            if scope.fixed_end is not None:
                if scope.pc > scope.fixed_end:
                    raise MidwayError("E404", scope.loc, f"overflow: pc 0x{scope.pc:X} > end 0x{scope.fixed_end:X}")
                if scope.pc < scope.fixed_end:
                    pad = scope.fixed_end - scope.pc
                    scope.layout_items.append(LayoutItem("pad", scope.pc, pad, scope.loc))
                    scope.pc = scope.fixed_end
                scope.end = scope.fixed_end
            else:
                scope.end = scope.pc

            # Containment check against parent layout scope
            if scope.parent is not None and scope.parent.kind != "namespace":
                p = scope.parent
                if p.start is not None and scope.start < p.start:
                    raise MidwayError("E405", scope.loc)
                if p.fixed_end is not None and scope.end > p.fixed_end:
                    raise MidwayError("E405", scope.loc)

            scope.laid_out = True
        finally:
            scope.laying_out = False

    def _layout_stmt_list(self, scope: Scope, elab_stmts: list[ElabStmt], norvc: bool) -> None:
        for es in elab_stmts:
            st = es.stmt
            env = es.env

            # Snapshot @pc for any template args that haven't been snapped yet
            self._snapshot_arg_pcs(env, scope.pc)

            if isinstance(st, _ExpandedNorvc):
                self._layout_stmt_list(scope, st.items, norvc=True)
                continue

            if isinstance(st, LabelStmt):
                sym = scope.members[st.name]
                assert isinstance(sym, LabelSym)
                sym.addr = scope.pc
                continue

            if isinstance(st, AssertStmt):
                self.assertions.append((st, env, scope.pc))
                continue

            if isinstance(st, ScopeStmt):
                child = env.scope
                if scope.resolved:
                    child.resolved = True
                # If child has explicit start or @align > scope.pc, pad gap
                align_n = self._eval_scope_align(child, pc=scope.pc)
                if child.at_start_expr is not None:
                    c_start = self._eval_expr(
                        child.at_start_expr, child.at_env or env, tier="layout", pc=scope.pc
                    )
                    assert c_start is not None
                    if c_start < scope.pc:
                        raise MidwayError("E406", child.loc)
                    if align_n > 1 and (c_start % align_n) != 0:
                        raise MidwayError(
                            "E407", child.loc, f"explicit start 0x{c_start:X} not aligned to {align_n}"
                        )
                else:
                    c_start = scope.pc
                    if align_n > 1:
                        rem = c_start % align_n
                        if rem != 0:
                            c_start += align_n - rem
                if c_start > scope.pc:
                    gap = c_start - scope.pc
                    scope.layout_items.append(LayoutItem("pad", scope.pc, gap, child.loc))
                    scope.pc = c_start
                    self._check_overflow(scope, child.loc)
                self._layout_scope(child, parent_pc=scope.pc, norvc=norvc)
                assert child.start is not None and child.end is not None
                if child.has_crc32:
                    scope.has_crc32 = True
                scope.layout_items.append(
                    LayoutItem("child", child.start, child.end - child.start, child.loc, child)
                )
                scope.pc = child.end
                self._check_overflow(scope, child.loc)
                continue

            if isinstance(st, AlignStmt):
                n = self._eval_expr(st.expr, env, tier="layout", pc=scope.pc)
                assert n is not None
                if n <= 0 or (n & (n - 1)) != 0:
                    raise MidwayError("E407", st.loc, f"@align {n}")
                rem = scope.pc % n
                if rem != 0:
                    pad = n - rem
                    scope.layout_items.append(LayoutItem("pad", scope.pc, pad, st.loc))
                    scope.pc += pad
                    self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, DataStmt):
                w = {"@u8": 1, "@i8": 1, "@u16": 2, "@i16": 2, "@u32": 4, "@i32": 4}[st.directive]
                sz = w * len(st.values)
                scope.layout_items.append(LayoutItem("data", scope.pc, sz, st.loc, (st, env)))
                scope.pc += sz
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, TextStmt):
                raw = self._eval_str(st.expr, env, st.loc)
                scope.layout_items.append(LayoutItem("text", scope.pc, len(raw), st.loc, raw))
                scope.pc += len(raw)
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, BitsStmt):
                raw = self._eval_str(st.expr, env, st.loc, directive=st.directive)
                encoded = self._encode_bits(raw, msb=(st.directive == "@bits_msb"), loc=st.loc)
                scope.layout_items.append(LayoutItem("text", scope.pc, len(encoded), st.loc, encoded))
                scope.pc += len(encoded)
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, IncbinStmt):
                raw_path_bytes = self._eval_str(st.expr, env, st.loc, directive="@incbin")
                raw_path = raw_path_bytes.decode("cp437")
                base_scope = env.tmpl_scope or scope
                if isinstance(st.expr, PathExpr) and not st.expr.rooted and len(st.expr.parts) == 1:
                    pname = st.expr.parts[0]
                    if pname in env.params:
                        base_scope = env.params[pname].env.scope
                root_fp = base_scope.root().file_path
                cur_dir = root_fp.parent if root_fp is not None else Path(".")
                resolved = self._resolve_incbin_path(raw_path, cur_dir, st.loc)
                try:
                    sz = resolved.stat().st_size
                except OSError as exc:
                    raise MidwayError("E612", st.loc, f"{raw_path}: {exc}") from exc
                self.incbin_files.append(resolved)
                scope.layout_items.append(LayoutItem("incbin", scope.pc, sz, st.loc, resolved))
                scope.pc += sz
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, FillStmt):
                cnt = self._eval_expr(st.count, env, tier="layout", pc=scope.pc)
                assert cnt is not None
                if cnt < 0:
                    raise MidwayError("E408", st.loc, f"@fill count {cnt}")
                if cnt > 0:
                    scope.layout_items.append(LayoutItem("fill", scope.pc, cnt, st.loc, (st, env)))
                    scope.pc += cnt
                    self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, Crc32Stmt):
                scope.has_crc32 = True
                scope.layout_items.append(LayoutItem("crc32", scope.pc, 4, st.loc, (st, env)))
                scope.pc += 4
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, PlaceStmt):
                target = self._resolve_scope_path(st.target, env)
                if not target.is_pending_root:
                    raise MidwayError("E409", st.loc)
                if target.laying_out:
                    raise MidwayError("E414", st.loc, target.name or "")
                if target.placed_in is not None:
                    raise MidwayError("E410", st.loc, target.name or "")
                target.placed_in = scope
                if scope.resolved:
                    self._mark_resolved(target)
                if st.alias is not None:
                    self._check_member_name(scope, st.alias, st.loc)
                    scope.members[st.alias] = PlaceSym(st.alias, target, st.loc)
                align_n = self._eval_scope_align(target, pc=None)
                if align_n > 1:
                    rem = scope.pc % align_n
                    if rem != 0:
                        pad = align_n - rem
                        scope.layout_items.append(LayoutItem("pad", scope.pc, pad, st.loc))
                        scope.pc += pad
                        self._check_overflow(scope, st.loc)
                self._layout_scope(target, parent_pc=scope.pc, norvc=norvc)
                assert target.start is not None and target.end is not None
                if target.has_crc32:
                    scope.has_crc32 = True
                scope.layout_items.append(
                    LayoutItem("place", target.start, target.end - target.start, st.loc, target)
                )
                scope.pc = target.end
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, DisplaceStmt):
                target = self._resolve_scope_path(st.target, env)
                if target.kind == "namespace" or not target.resolved:
                    raise MidwayError("E411", st.loc)
                if not target.laid_out:
                    self._layout_scope(target, parent_pc=None, norvc=False)
                assert target.start is not None and target.end is not None
                sz = target.end - target.start
                dsym: DisplaceSym | None = None
                if st.alias is not None:
                    self._check_member_name(scope, st.alias, st.loc)
                    dsym = DisplaceSym(st.alias, target, st.loc, addr=scope.pc)
                    scope.members[st.alias] = dsym
                if target.has_crc32:
                    scope.has_crc32 = True
                scope.layout_items.append(
                    LayoutItem("displace", scope.pc, sz, st.loc, (target, dsym))
                )
                scope.pc += sz
                self._check_overflow(scope, st.loc)
                continue

            if isinstance(st, InsnStmt):
                if (scope.pc & 1) != 0:
                    raise MidwayError("E606", st.loc, f"pc=0x{scope.pc:X}")
                sz = insn_size(
                    st,
                    norvc,
                    lambda e: self._try_eval_layout(e, env, scope.pc),
                )
                scope.layout_items.append(LayoutItem("insn", scope.pc, sz, st.loc, (st, env, norvc)))
                scope.pc += sz
                self._check_overflow(scope, st.loc)
                continue

    def _snapshot_arg_pcs(self, env: LexicalEnv, pc: int) -> None:
        for arg in env.params.values():
            if arg.pc_snapshot is None:
                arg.pc_snapshot = pc

    def _check_overflow(self, scope: Scope, loc: SourceLoc) -> None:
        if scope.fixed_end is not None and scope.pc > scope.fixed_end:
            raise MidwayError("E404", loc, f"pc 0x{scope.pc:X} > end 0x{scope.fixed_end:X}")

    def _mark_resolved(self, scope: Scope) -> None:
        scope.resolved = True
        for ch in scope.children:
            self._mark_resolved(ch)

    # --- Pass C2: Emission & @crc32 Back-Patching ---

    def _emit_output_scope(self, root: Scope) -> bytearray:
        buf = bytearray()
        # Map Scope or DisplaceSym id -> (start_off, end_off, has_crc32)
        emitted_spans: dict[int, tuple[int, int, bool]] = {}
        crc_fixups: list[tuple[int, Crc32Stmt, LexicalEnv]] = []

        def emit_rec(sc: Scope) -> tuple[int, int]:
            s_off = len(buf)
            for item in sc.layout_items:
                if item.kind == "pad":
                    buf.extend(b"\x00" * item.size)
                elif item.kind == "text":
                    buf.extend(item.payload)
                elif item.kind == "incbin":
                    inc_path: Path = item.payload
                    try:
                        data = inc_path.read_bytes()
                    except OSError as exc:
                        raise MidwayError("E612", item.loc, f"{inc_path}: {exc}") from exc
                    buf.extend(data)
                elif item.kind == "fill":
                    st, env = item.payload
                    bval = self._eval_expr(st.byte, env, tier="final", pc=item.pc)
                    assert bval is not None
                    if bval < -128 or bval > 255:
                        raise MidwayError("E609", st.loc, f"@fill byte {bval}")
                    buf.extend(bytes([bval & 0xFF]) * item.size)
                elif item.kind == "data":
                    st, env = item.payload
                    buf.extend(self._encode_data(st, env, item.pc))
                elif item.kind == "insn":
                    st, env, norvc = item.payload
                    encoded = encode_insn(
                        st,
                        item.pc,
                        norvc,
                        item.size,
                        lambda e, _env=env, _pc=item.pc: self._eval_final(e, _env, _pc),
                        resolve_reg=lambda rname, rloc, _env=env: self._resolve_reg_param(rname, rloc, _env),
                    )
                    assert len(encoded) == item.size
                    buf.extend(encoded)
                elif item.kind == "crc32":
                    st, env = item.payload
                    crc_fixups.append((len(buf), st, env))
                    buf.extend(b"\x00\x00\x00\x00")
                elif item.kind in ("child", "place"):
                    child: Scope = item.payload
                    cs, ce = emit_rec(child)
                    emitted_spans[id(child)] = (cs, ce, child.has_crc32)
                elif item.kind == "displace":
                    target, dsym = item.payload
                    ds, de = emit_rec(target)
                    emitted_spans[id(target)] = (ds, de, target.has_crc32)
                    if dsym is not None:
                        emitted_spans[id(dsym)] = (ds, de, target.has_crc32)
            e_off = len(buf)
            emitted_spans[id(sc)] = (s_off, e_off, sc.has_crc32)
            return s_off, e_off

        emit_rec(root)

        # Patch all @crc32 placeholders
        for patch_off, st, env in crc_fixups:
            crc_val = 0
            for tpath in st.targets:
                obj = self._resolve_crc_target(tpath, env)
                span = emitted_spans.get(id(obj))
                if span is None:
                    raise MidwayError("E610", st.loc, "::".join(tpath.parts))
                s_off, e_off, has_crc = span
                if has_crc or (s_off <= patch_off < e_off):
                    raise MidwayError("E611", st.loc, "::".join(tpath.parts))
                crc_val = zlib.crc32(buf[s_off:e_off], crc_val)
            buf[patch_off : patch_off + 4] = (crc_val & 0xFFFFFFFF).to_bytes(4, "little")

        return buf

    def _encode_bits(self, raw: bytes, msb: bool, loc: SourceLoc) -> bytes:
        bits: list[int] = []
        for b in raw:
            if b == 0x20:  # ' ' visual separator
                continue
            if b == 0x2E:  # '.'
                bits.append(0)
            elif b == 0x23:  # '#'
                bits.append(1)
            else:
                raise MidwayError("E613", loc, f"invalid bitmap character 0x{b:02X}")
        if not bits or (len(bits) % 8) != 0:
            raise MidwayError("E613", loc, f"bitmap length {len(bits)} is not a positive multiple of 8")
        out = bytearray()
        for off in range(0, len(bits), 8):
            val = 0
            if msb:
                for i in range(8):
                    if bits[off + i]:
                        val |= 1 << (7 - i)
            else:
                for i in range(8):
                    if bits[off + i]:
                        val |= 1 << i
            out.append(val)
        return bytes(out)

    def _encode_data(self, st: DataStmt, env: LexicalEnv, pc: int) -> bytes:
        out = bytearray()
        specs = {
            "@u8": (1, 0, 0xFF, False),
            "@i8": (1, -128, 127, True),
            "@u16": (2, 0, 0xFFFF, False),
            "@i16": (2, -32768, 32767, True),
            "@u32": (4, 0, 0xFFFFFFFF, False),
            "@i32": (4, -0x80000000, 0x7FFFFFFF, True),
        }
        w, lo, hi, signed = specs[st.directive]
        for expr in st.values:
            val = self._eval_final(expr, env, pc)
            if val < lo or val > hi:
                raise MidwayError("E609", expr.loc, f"{val} out of range for {st.directive}")
            out.extend(val.to_bytes(w, "little", signed=signed))
        return bytes(out)

    # --- Symbol & Expression Resolution ---

    def _resolve_symbol_raw(self, path: PathExpr, env: LexicalEnv) -> Any:
        """Resolve a PathExpr to its underlying symbol object (without evaluating @const)."""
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
            # Inside @tmpl: (1) params (handled above), (2) current expansion scope, (3) def-site chain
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
            elif isinstance(cur, PlaceSym):
                cur = cur.target
            elif isinstance(cur, DisplaceSym):
                cur = cur.target
            if isinstance(cur, Scope):
                if seg in cur.members:
                    cur = cur.members[seg]
                else:
                    raise MidwayError("E301", path.loc, "::".join(path.parts))
            else:
                raise MidwayError("E301", path.loc, "::".join(path.parts))
        return cur

    def _resolve_scope_path(self, path: PathExpr, env: LexicalEnv, for_output: bool = False) -> Scope:
        sym = self._resolve_symbol_raw(path, env)
        if isinstance(sym, ImportSym):
            sym = sym.target_module
        elif isinstance(sym, PlaceSym):
            sym = sym.target
        elif isinstance(sym, DisplaceSym):
            sym = sym.target
        if not isinstance(sym, Scope):
            raise MidwayError("E412" if for_output else "E301", path.loc, "::".join(path.parts))
        return sym

    def _resolve_crc_target(self, path: PathExpr, env: LexicalEnv) -> Scope | DisplaceSym:
        sym = self._resolve_symbol_raw(path, env)
        if isinstance(sym, PlaceSym):
            sym = sym.target
        if isinstance(sym, (Scope, DisplaceSym)):
            return sym
        raise MidwayError("E610", path.loc, "::".join(path.parts))

    def _resolve_reg_param(self, name: str, loc: SourceLoc, env: LexicalEnv) -> str | None:
        if name in env.params:
            arg = env.params[name]
            if arg.is_reg and isinstance(arg.pure_val, str):
                return arg.pure_val
            raise MidwayError("E505", loc, f"parameter {name!r} expected register")
        return None

    def _eval_str(self, expr: Expr, env: LexicalEnv, loc: SourceLoc, directive: str = "@text") -> bytes:
        if isinstance(expr, StrLit):
            return expr.value
        if isinstance(expr, PathExpr) and not expr.rooted and len(expr.parts) == 1:
            name = expr.parts[0]
            if name in env.params:
                arg = env.params[name]
                if arg.is_str and isinstance(arg.pure_val, bytes):
                    return arg.pure_val
                raise MidwayError("E505", arg.expr.loc, f"parameter {name!r} expected string")
        raise MidwayError("E200", loc, f"{directive} expects string literal")

    def _try_eval_layout(self, expr: Expr, env: LexicalEnv, pc: int) -> int | None:
        try:
            return self._eval_expr(expr, env, tier="layout", pc=pc, allow_nonpure=True)
        except MidwayError as exc:
            if exc.code == "E601":
                return None
            raise

    def _eval_final(self, expr: Expr, env: LexicalEnv, pc: int) -> int:
        val = self._eval_expr(expr, env, tier="final", pc=pc)
        assert val is not None
        return val

    def _eval_expr(
        self,
        expr: Expr,
        env: LexicalEnv,
        tier: str,  # "pure" | "layout" | "final"
        pc: int | None,
        allow_nonpure: bool = False,
    ) -> int | None:
        if isinstance(expr, IntLit):
            return _s64(expr.value)

        if isinstance(expr, StrLit):
            raise MidwayError("E505", expr.loc, "string literal cannot be used as integer")

        if isinstance(expr, PcExpr):
            if tier == "pure":
                if allow_nonpure:
                    return None
                raise MidwayError("E502", expr.loc, "@pc is not a pure constant")
            if pc is None:
                raise MidwayError("E202", expr.loc, "@pc is only valid in a layout scope")
            return _s64(pc)

        if isinstance(expr, PathExpr):
            return self._eval_path_value(expr, env, tier, pc, allow_nonpure)

        if isinstance(expr, UnaryExpr):
            v = self._eval_expr(expr.operand, env, tier, pc, allow_nonpure)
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
            raise MidwayError("E200", expr.loc, f"unknown unary op {expr.op}")

        if isinstance(expr, BinaryExpr):
            lv = self._eval_expr(expr.left, env, tier, pc, allow_nonpure)
            if lv is None:
                return None
            if expr.op == "&&":
                if lv == 0:
                    return 0
                rv = self._eval_expr(expr.right, env, tier, pc, allow_nonpure)
                return None if rv is None else (1 if rv != 0 else 0)
            if expr.op == "||":
                if lv != 0:
                    return 1
                rv = self._eval_expr(expr.right, env, tier, pc, allow_nonpure)
                return None if rv is None else (1 if rv != 0 else 0)
            rv = self._eval_expr(expr.right, env, tier, pc, allow_nonpure)
            if rv is None:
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
            if op == "==":
                return 1 if lv == rv else 0
            if op == "!=":
                return 1 if lv != rv else 0
            if op == "<":
                return 1 if lv < rv else 0
            if op == "<=":
                return 1 if lv <= rv else 0
            if op == ">":
                return 1 if lv > rv else 0
            if op == ">=":
                return 1 if lv >= rv else 0
            raise MidwayError("E200", expr.loc, f"unknown binary op {op}")

        if isinstance(expr, TernaryExpr):
            cv = self._eval_expr(expr.cond, env, tier, pc, allow_nonpure)
            if cv is None:
                return None
            branch = expr.then_expr if cv != 0 else expr.else_expr
            return self._eval_expr(branch, env, tier, pc, allow_nonpure)

        raise MidwayError("E200", expr.loc, "unsupported expression")

    def _eval_path_value(
        self,
        path: PathExpr,
        env: LexicalEnv,
        tier: str,
        pc: int | None,
        allow_nonpure: bool,
    ) -> int | None:
        # Walk path tracking cumulative @displace shift!
        parts = path.parts
        first = parts[0]
        cur: Any = None
        shift = 0
        idx = 1

        if not path.rooted and first in env.params:
            arg = env.params[first]
            if len(parts) == 1:
                if arg.is_str:
                    raise MidwayError("E505", path.loc, f"string parameter {first!r} used as integer")
                if arg.is_reg:
                    raise MidwayError("E505", path.loc, f"register parameter {first!r} used as integer")
                if arg.is_pure_int:
                    return int(arg.pure_val)  # type: ignore[arg-type]
                arg_pc = arg.pc_snapshot if arg.pc_snapshot is not None else pc
                return self._eval_expr(arg.expr, arg.env, tier, arg_pc, allow_nonpure)
            if isinstance(arg.expr, PathExpr):
                cur, shift = self._walk_prefix(arg.expr, arg.env, tier, allow_nonpure)
            else:
                raise MidwayError("E505", path.loc, f"parameter {first!r} is not a scope")
        else:
            cur, shift = self._walk_leading(first, path.rooted, env, path.loc)

        while idx < len(parts):
            seg = parts[idx]
            idx += 1

            if isinstance(cur, ImportSym):
                cur = cur.target_module
            elif isinstance(cur, PlaceSym):
                cur = cur.target
            elif isinstance(cur, DisplaceSym):
                if tier == "pure":
                    if allow_nonpure:
                        return None
                    raise MidwayError("E502", path.loc)
                if cur.addr is None or cur.target.start is None:
                    raise MidwayError("E601", path.loc)
                shift += cur.addr - cur.target.start
                cur = cur.target

            if not isinstance(cur, Scope):
                raise MidwayError("E301", path.loc, "::".join(parts))

            # Built-in scope properties: start, end, size
            if seg in _RESERVED_MEMBERS and idx == len(parts):
                return self._eval_scope_prop(cur, seg, shift, tier, allow_nonpure, path.loc)

            if seg not in cur.members:
                raise MidwayError("E301", path.loc, "::".join(parts))
            cur = cur.members[seg]

        # Resolve final symbol value
        if isinstance(cur, ConstSym):
            if tier == "pure":
                pval = self._try_eval_pure_const(cur)
                if pval is None:
                    if allow_nonpure:
                        return None
                    raise MidwayError("E502", path.loc, f"{cur.name} is not a pure constant")
                return pval
            if cur.is_pure and cur.pure_val is not None:
                return cur.pure_val
            if cur.evaluating:
                raise MidwayError("E310", cur.loc, cur.name)
            cur.evaluating = True
            try:
                return self._eval_expr(cur.expr, LexicalEnv(cur.scope), tier, pc, allow_nonpure)
            finally:
                cur.evaluating = False

        if isinstance(cur, LabelSym):
            if tier == "pure":
                if allow_nonpure:
                    return None
                raise MidwayError("E502", path.loc, f"label {cur.name!r} is not a pure constant")
            if not cur.scope.resolved:
                raise MidwayError("E305", path.loc, cur.name)
            if cur.addr is None:
                raise MidwayError("E601", path.loc, f"forward label {cur.name!r}")
            return _s64(cur.addr + shift)

        if isinstance(cur, (Scope, ImportSym, PlaceSym, DisplaceSym)):
            raise MidwayError("E304", path.loc, "::".join(parts))

        raise MidwayError("E301", path.loc, "::".join(parts))

    def _walk_leading(self, name: str, rooted: bool, env: LexicalEnv, loc: SourceLoc) -> tuple[Any, int]:
        cur: Any = None
        if rooted:
            cur = (env.tmpl_scope or env.scope).root().members.get(name)
        elif env.tmpl_scope is not None:
            if name in env.scope.members:
                cur = env.scope.members[name]
            else:
                s: Scope | None = env.tmpl_scope
                while s is not None:
                    if name in s.members:
                        cur = s.members[name]
                        break
                    s = s.parent
        else:
            s = env.scope
            while s is not None:
                if name in s.members:
                    cur = s.members[name]
                    break
                s = s.parent
        if cur is None:
            raise MidwayError("E301", loc, name)
        return cur, 0

    def _walk_prefix(
        self, path: PathExpr, env: LexicalEnv, tier: str, allow_nonpure: bool
    ) -> tuple[Any, int]:
        cur, shift = self._walk_leading(path.parts[0], path.rooted, env, path.loc)
        for seg in path.parts[1:]:
            if isinstance(cur, ImportSym):
                cur = cur.target_module
            elif isinstance(cur, PlaceSym):
                cur = cur.target
            elif isinstance(cur, DisplaceSym):
                if cur.addr is None or cur.target.start is None:
                    raise MidwayError("E601", path.loc)
                shift += cur.addr - cur.target.start
                cur = cur.target
            if not isinstance(cur, Scope) or seg not in cur.members:
                raise MidwayError("E301", path.loc, "::".join(path.parts))
            cur = cur.members[seg]
        return cur, shift

    def _eval_scope_prop(
        self,
        sc: Scope,
        prop: str,
        shift: int,
        tier: str,
        allow_nonpure: bool,
        loc: SourceLoc,
    ) -> int | None:
        if sc.kind == "namespace":
            raise MidwayError("E306", loc, f"{sc.name or '<ns>'}::{prop}")
        if tier == "pure":
            if allow_nonpure:
                return None
            raise MidwayError("E502", loc, f"::{prop} is not a pure constant")
        if not sc.resolved:
            raise MidwayError("E305", loc, f"{sc.name or '<scope>'}::{prop}")

        if prop == "start":
            if sc.start is None:
                raise MidwayError("E601", loc)
            return _s64(sc.start + shift)
        if prop == "end":
            end_v = sc.end if sc.end is not None else sc.fixed_end
            if end_v is None:
                raise MidwayError("E601", loc)
            return _s64(end_v + shift)
        if prop == "size":
            end_v = sc.end if sc.end is not None else sc.fixed_end
            if sc.start is None or end_v is None:
                raise MidwayError("E601", loc)
            # ::size is a pure length and NEVER shifts across @displace
            return _s64(end_v - sc.start)
        raise MidwayError("E301", loc, prop)

    # --- --emit-expanded Dump (Valid, @if-free, @tmpl-free Midway Core) ---

    def _format_expanded(self) -> str:
        from .pretty import emit_expanded_module

        if len(self.module_order) == 1:
            return emit_expanded_module(self, self.module_order[0])
        chunks: list[str] = []
        for mod in self.module_order:
            chunks.append(f"// --- module: {mod.loc.file} ---\n{emit_expanded_module(self, mod)}")
        return "\n".join(chunks)


@dataclass(frozen=True)
class _ExpandedNorvc(Stmt):
    items: list[ElabStmt]
    loc: SourceLoc


def assemble_file(
    entry_path: Path,
    search_dirs: list[Path] | None = None,
    out_dir: Path | None = None,
    emit_expanded: bool = False,
) -> tuple[dict[Path, bytes], str | None]:
    asm = Assembler(search_dirs=search_dirs, out_dir=out_dir)
    return asm.assemble(entry_path, emit_expanded=emit_expanded)
