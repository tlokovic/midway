"""Inner `@fn` lexer, AST, and recursive-descent parser for Midway Plus.

Strictly isolated from outer RV32 assembly lexical rules:
  - Zero `@` sigils inside `@fn`.
  - Statements are `;`-terminated (newlines are ordinary whitespace).
  - Bare keywords (`let`, `if`, `loop`, `u32`, `sizeof`, etc.) are reserved
    only inside `@fn`; outer RV32 mnemonics and registers (`a0`, `add`, `sub`)
    are ordinary identifiers inside `@fn`.
"""

from __future__ import annotations

from dataclasses import dataclass

from midway_core.errors import MidwayError, SourceLoc
from midway_core.lexer import (
    Token,
    _is_ident_cont,
    _is_ident_start,
    _parse_number,
    _read_escape,
)
from midway_core.parser import PathExpr

from .ast_nodes import (
    ArrayTypeExpr,
    FnTypeExpr,
    NamedTypeExpr,
    PrimTypeExpr,
    PtrTypeExpr,
    TypeExpr,
)
from .types import PRIM_INFO

_FN_KEYWORDS = frozenset(
    {
        "let",
        "const",
        "static",
        "if",
        "else",
        "while",
        "for",
        "loop",
        "match",
        "break",
        "continue",
        "return",
        "null",
        "true",
        "false",
        "fn",
        "void",
        "bool",
        "u8",
        "i8",
        "u16",
        "i16",
        "u32",
        "i32",
        "sizeof",
        "alignof",
        "offsetof",
        "zext",
        "sext",
        "trunc",
        "bitcast",
        "ptr_to_u32",
        "u32_to_ptr",
        "new",
    }
)

_THREE_CHAR_OPS = {
    "<<=": "SHLEQ",
    ">>=": "SHREQ",
}

_TWO_CHAR_OPS = {
    "::": "COLONCOLON",
    "..": "DOTDOT",
    "->": "ARROW",
    "=>": "FATARROW",
    "<<": "SHL",
    ">>": "SHR",
    "==": "EQEQ",
    "!=": "NEQ",
    "<=": "LE",
    ">=": "GE",
    "&&": "ANDAND",
    "||": "OROR",
    "+=": "PLUSEQ",
    "-=": "MINUSEQ",
    "*=": "STAREQ",
    "/=": "SLASHEQ",
    "%=": "PERCENTEQ",
    "&=": "AMPEQ",
    "|=": "PIPEEQ",
    "^=": "CARETEQ",
}

_ONE_CHAR_OPS = {
    "{": "LBRACE",
    "}": "RBRACE",
    "(": "LPAREN",
    ")": "RPAREN",
    "[": "LBRACKET",
    "]": "RBRACKET",
    ",": "COMMA",
    ":": "COLON",
    ";": "SEMI",
    "=": "EQ",
    "+": "PLUS",
    "-": "MINUS",
    "*": "STAR",
    "/": "SLASH",
    "%": "PERCENT",
    "~": "TILDE",
    "!": "BANG",
    "&": "AMP",
    "^": "CARET",
    "|": "PIPE",
    "<": "LT",
    ">": "GT",
    ".": "DOT",
}

_ASSIGN_OPS = {
    "EQ": "=",
    "PLUSEQ": "+=",
    "MINUSEQ": "-=",
    "STAREQ": "*=",
    "SLASHEQ": "/=",
    "PERCENTEQ": "%=",
    "AMPEQ": "&=",
    "PIPEEQ": "|=",
    "CARETEQ": "^=",
    "SHLEQ": "<<=",
    "SHREQ": ">>=",
}


def tokenize_fn(src: str, start_loc: SourceLoc) -> list[Token]:
    """Lex the interior of an `@fn { ... }` body."""
    tokens: list[Token] = []
    cur_file = start_loc.file
    line = start_loc.line
    i = 0
    n = len(src)

    def loc_here() -> SourceLoc:
        return SourceLoc(cur_file, line)

    while i < n:
        ch = src[i]
        if ch in (" ", "\t"):
            i += 1
            continue
        if ch == "\r":
            if i + 1 < n and src[i + 1] == "\n":
                i += 2
            else:
                i += 1
            line += 1
            continue
        if ch == "\n":
            i += 1
            line += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] not in ("\r", "\n"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            cmt_loc = loc_here()
            i += 2
            closed = False
            while i + 1 < n:
                if src[i] == "*" and src[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if src[i] == "\r":
                    if i + 1 < n and src[i + 1] == "\n":
                        i += 2
                    else:
                        i += 1
                    line += 1
                elif src[i] == "\n":
                    i += 1
                    line += 1
                else:
                    i += 1
            if not closed:
                raise MidwayError("E103", cmt_loc)
            continue

        if ch == '"':
            sloc = loc_here()
            i += 1
            buf = bytearray()
            closed = False
            while i < n and src[i] not in ("\r", "\n"):
                if src[i] == '"':
                    i += 1
                    closed = True
                    break
                if src[i] == "\\":
                    bval, i = _read_escape(src, i + 1, '"', sloc)
                    buf.append(bval)
                else:
                    buf.extend(src[i].encode("cp437"))
                    i += 1
            if not closed:
                raise MidwayError("E101", sloc)
            tokens.append(Token("STR", bytes(buf), sloc))
            continue

        if ch == "'":
            cloc = loc_here()
            i += 1
            if i >= n or src[i] in ("\r", "\n", "'"):
                raise MidwayError("E102", cloc)
            if src[i] == "\\":
                bval, i = _read_escape(src, i + 1, "'", cloc)
            else:
                bval = src[i].encode("cp437")[0]
                i += 1
            if i >= n or src[i] != "'":
                raise MidwayError("E102", cloc)
            i += 1
            tokens.append(Token("INT", bval, cloc))
            continue

        if "0" <= ch <= "9":
            nloc = loc_here()
            j = i
            while j < n and _is_ident_cont(src[j]):
                j += 1
            val = _parse_number(src[i:j], nloc)
            tokens.append(Token("INT", val, nloc))
            i = j
            continue

        if _is_ident_start(ch):
            iloc = loc_here()
            j = i + 1
            while j < n and _is_ident_cont(src[j]):
                j += 1
            word = src[i:j]
            kind = "KW" if word in _FN_KEYWORDS else "IDENT"
            tokens.append(Token(kind, word, iloc))
            i = j
            continue

        if i + 2 < n and src[i : i + 3] in _THREE_CHAR_OPS:
            op = src[i : i + 3]
            tokens.append(Token(_THREE_CHAR_OPS[op], op, loc_here()))
            i += 3
            continue

        if i + 1 < n and src[i : i + 2] in _TWO_CHAR_OPS:
            op = src[i : i + 2]
            tokens.append(Token(_TWO_CHAR_OPS[op], op, loc_here()))
            i += 2
            continue

        if ch in _ONE_CHAR_OPS:
            tokens.append(Token(_ONE_CHAR_OPS[ch], ch, loc_here()))
            i += 1
            continue

        raise MidwayError("E106", loc_here(), f"unexpected character {ch!r} in @fn")

    tokens.append(Token("EOF", None, SourceLoc(cur_file, line)))
    return tokens


# --- Inner @fn AST ---


class FnExpr:
    loc: SourceLoc


@dataclass(frozen=True)
class FnIntLit(FnExpr):
    value: int
    loc: SourceLoc


@dataclass(frozen=True)
class FnBoolLit(FnExpr):
    value: bool
    loc: SourceLoc


@dataclass(frozen=True)
class FnNullLit(FnExpr):
    loc: SourceLoc


@dataclass(frozen=True)
class FnStrLit(FnExpr):
    value: bytes
    loc: SourceLoc


@dataclass(frozen=True)
class FnPathExpr(FnExpr):
    rooted: bool
    parts: tuple[str, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class FnUnaryExpr(FnExpr):
    op: str  # +, -, !, ~, *, &
    operand: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnBinaryExpr(FnExpr):
    op: str
    left: FnExpr
    right: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnCallExpr(FnExpr):
    callee: FnExpr
    args: tuple[FnExpr, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class FnIndexExpr(FnExpr):
    base: FnExpr
    index: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnFieldExpr(FnExpr):
    base: FnExpr
    field: str
    loc: SourceLoc


@dataclass(frozen=True)
class FnStructLitField:
    name: str
    value: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnStructLitExpr(FnExpr):
    type_path: PathExpr
    fields: tuple[FnStructLitField, ...]
    has_dotdot: bool
    loc: SourceLoc


@dataclass(frozen=True)
class FnSizeofExpr(FnExpr):
    is_alignof: bool
    type_arg: TypeExpr | None  # if unambiguous type or named path
    expr_arg: FnExpr | None    # if field path (e.g. s.f) or invalid expr
    loc: SourceLoc


@dataclass(frozen=True)
class FnOffsetofExpr(FnExpr):
    type_arg: TypeExpr
    fields: tuple[str, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class FnConvertExpr(FnExpr):
    op: str  # zext, sext, trunc, bitcast, ptr_to_u32, u32_to_ptr
    target_type: TypeExpr | None  # None for ptr_to_u32
    operand: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnNewExpr(FnExpr):
    scope_path: PathExpr
    elem_type: TypeExpr
    count: FnExpr | None
    loc: SourceLoc


class FnStmtNode:
    loc: SourceLoc


@dataclass(frozen=True)
class FnBlockStmt(FnStmtNode):
    stmts: tuple[FnStmtNode, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class FnLetStmt(FnStmtNode):
    name: str
    type_expr: TypeExpr | None
    init: FnExpr | None
    loc: SourceLoc


@dataclass(frozen=True)
class FnLocalConstStmt(FnStmtNode):
    name: str
    type_expr: TypeExpr | None
    expr: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnLocalStaticStmt(FnStmtNode):
    name: str
    type_expr: TypeExpr
    init: FnExpr | None
    loc: SourceLoc


@dataclass(frozen=True)
class FnIfStmt(FnStmtNode):
    cond: FnExpr
    then_blk: FnBlockStmt
    else_stmt: FnStmtNode | None  # FnBlockStmt or FnIfStmt or None
    loc: SourceLoc


@dataclass(frozen=True)
class FnWhileStmt(FnStmtNode):
    cond: FnExpr
    body: FnBlockStmt
    loc: SourceLoc


@dataclass(frozen=True)
class FnLoopStmt(FnStmtNode):
    body: FnBlockStmt
    loc: SourceLoc


@dataclass(frozen=True)
class FnForStmt(FnStmtNode):
    init: FnStmtNode | None
    cond: FnExpr | None
    step: FnStmtNode | None
    body: FnBlockStmt
    loc: SourceLoc


@dataclass(frozen=True)
class FnMatchArm:
    patterns: tuple[FnExpr, ...] | None  # None for `_`
    body: FnBlockStmt
    loc: SourceLoc


@dataclass(frozen=True)
class FnMatchStmt(FnStmtNode):
    scrutinee: FnExpr
    arms: tuple[FnMatchArm, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class FnBreakStmt(FnStmtNode):
    loc: SourceLoc


@dataclass(frozen=True)
class FnContinueStmt(FnStmtNode):
    loc: SourceLoc


@dataclass(frozen=True)
class FnReturnStmt(FnStmtNode):
    value: FnExpr | None
    loc: SourceLoc


@dataclass(frozen=True)
class FnAssignStmt(FnStmtNode):
    op: str  # =, +=, -=, ...
    lhs: FnExpr
    rhs: FnExpr
    loc: SourceLoc


@dataclass(frozen=True)
class FnExprStmt(FnStmtNode):
    expr: FnExpr
    loc: SourceLoc


# --- Recursive-Descent Parser ---


class FnParser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self, off: int = 0) -> Token:
        idx = self.pos + off
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def advance(self) -> Token:
        tok = self.peek()
        if tok.kind != "EOF":
            self.pos += 1
        return tok

    def expect(self, kind: str, msg: str = "") -> Token:
        tok = self.peek()
        if tok.kind != kind:
            if tok.kind == "EOF":
                raise MidwayError("E201", tok.loc, msg or f"expected {kind}")
            raise MidwayError("E200", tok.loc, msg or f"expected {kind}, got {tok.kind}")
        return self.advance()

    def expect_kw(self, kw: str) -> Token:
        tok = self.peek()
        if tok.kind == "KW" and tok.value == kw:
            return self.advance()
        raise MidwayError("E200", tok.loc, f"expected keyword {kw!r}")

    def parse_body(self) -> FnBlockStmt:
        loc = self.peek().loc
        stmts: list[FnStmtNode] = []
        while self.peek().kind != "EOF":
            stmts.append(self.parse_stmt())
        return FnBlockStmt(tuple(stmts), loc)

    def parse_block(self) -> FnBlockStmt:
        lb = self.expect("LBRACE", "expected '{'")
        stmts: list[FnStmtNode] = []
        while self.peek().kind not in ("RBRACE", "EOF"):
            stmts.append(self.parse_stmt())
        self.expect("RBRACE", "expected '}'")
        return FnBlockStmt(tuple(stmts), lb.loc)

    # --- Type Parsing inside @fn ---

    def parse_type(self) -> TypeExpr:
        tok = self.peek()
        loc = tok.loc
        if tok.kind == "STAR":
            self.advance()
            return PtrTypeExpr(self.parse_type(), loc)
        if tok.kind == "LBRACKET":
            self.advance()
            elem = self.parse_type()
            self.expect("SEMI", "array type expects ';'")
            # Length expression (must be a compile-time expr; reuse parse_expr)
            # Wrap in a Core-compatible IntLit/PathExpr or keep FnExpr?
            # Convert simple FnExpr or store directly on ArrayTypeExpr
            length = self._parse_type_len_expr()
            self.expect("RBRACKET", "array type expects ']'")
            return ArrayTypeExpr(elem, length, loc)  # type: ignore[arg-type]
        if tok.kind == "KW" and tok.value == "fn":
            self.advance()
            self.expect("LPAREN")
            params: list[TypeExpr] = []
            if self.peek().kind != "RPAREN":
                params.append(self.parse_type())
                while self.peek().kind == "COMMA":
                    self.advance()
                    if self.peek().kind == "RPAREN":
                        break
                    params.append(self.parse_type())
            self.expect("RPAREN")
            ret: TypeExpr | None = None
            if self.peek().kind == "ARROW":
                self.advance()
                ret = self.parse_type()
            return FnTypeExpr(tuple(params), ret, loc)
        if tok.kind == "KW" and str(tok.value) in PRIM_INFO:
            self.advance()
            return PrimTypeExpr(str(tok.value), loc)
        if tok.kind in ("IDENT", "COLONCOLON"):
            path = self._parse_path()
            return NamedTypeExpr(path, loc)
        raise MidwayError("E200", loc, f"expected type, got {tok.kind}")

    def _parse_type_len_expr(self) -> FnExpr:
        return self.parse_expr(allow_struct_lit=False)

    def _parse_path(self, allow_trailing_new: bool = False) -> PathExpr:
        tok = self.peek()
        loc = tok.loc
        rooted = False
        if tok.kind == "COLONCOLON":
            rooted = True
            self.advance()
        first = self.expect("IDENT", "expected identifier")
        parts = [str(first.value)]
        while self.peek().kind == "COLONCOLON":
            if (
                allow_trailing_new
                and self.peek(1).kind == "KW"
                and self.peek(1).value == "new"
            ):
                break
            self.advance()
            nxt = self.expect("IDENT", "expected identifier after '::'")
            parts.append(str(nxt.value))
        return PathExpr(rooted, tuple(parts), loc)

    # --- Statements ---

    def parse_stmt(self) -> FnStmtNode:
        tok = self.peek()
        if tok.kind == "LBRACE":
            return self.parse_block()
        if tok.kind == "KW":
            kw = str(tok.value)
            if kw == "let":
                stmt = self._parse_let()
                self.expect("SEMI", "expected ';' after let")
                return stmt
            if kw == "const":
                return self._parse_local_const()
            if kw == "static":
                return self._parse_local_static()
            if kw == "if":
                return self._parse_if()
            if kw == "while":
                return self._parse_while()
            if kw == "loop":
                self.advance()
                return FnLoopStmt(self.parse_block(), tok.loc)
            if kw == "for":
                return self._parse_for()
            if kw == "match":
                return self._parse_match()
            if kw == "break":
                self.advance()
                self.expect("SEMI", "expected ';' after break")
                return FnBreakStmt(tok.loc)
            if kw == "continue":
                self.advance()
                self.expect("SEMI", "expected ';' after continue")
                return FnContinueStmt(tok.loc)
            if kw == "return":
                self.advance()
                if self.peek().kind == "SEMI":
                    self.advance()
                    return FnReturnStmt(None, tok.loc)
                val = self.parse_expr(allow_struct_lit=True)
                self.expect("SEMI", "expected ';' after return")
                return FnReturnStmt(val, tok.loc)

        stmt = self._parse_assign_or_expr()
        self.expect("SEMI", "expected ';'")
        return stmt

    def _parse_let(self) -> FnLetStmt:
        loc = self.expect_kw("let").loc
        name = str(self.expect("IDENT", "let expects variable name").value)
        ty: TypeExpr | None = None
        if self.peek().kind == "COLON":
            self.advance()
            ty = self.parse_type()
        init: FnExpr | None = None
        if self.peek().kind == "EQ":
            self.advance()
            init = self.parse_expr(allow_struct_lit=True)
        return FnLetStmt(name, ty, init, loc)

    def _parse_local_const(self) -> FnLocalConstStmt:
        loc = self.expect_kw("const").loc
        name = str(self.expect("IDENT", "const expects name").value)
        ty: TypeExpr | None = None
        if self.peek().kind == "COLON":
            self.advance()
            ty = self.parse_type()
        self.expect("EQ", "const expects '='")
        expr = self.parse_expr(allow_struct_lit=False)
        self.expect("SEMI", "expected ';' after const")
        return FnLocalConstStmt(name, ty, expr, loc)

    def _parse_local_static(self) -> FnLocalStaticStmt:
        loc = self.expect_kw("static").loc
        name = str(self.expect("IDENT", "static expects name").value)
        self.expect("COLON", "static expects ':'")
        ty = self.parse_type()
        init: FnExpr | None = None
        if self.peek().kind == "EQ":
            self.advance()
            init = self.parse_expr(allow_struct_lit=True)
        self.expect("SEMI", "expected ';' after static")
        return FnLocalStaticStmt(name, ty, init, loc)

    def _parse_if(self) -> FnIfStmt:
        loc = self.expect_kw("if").loc
        cond = self.parse_expr(allow_struct_lit=False)
        then_blk = self.parse_block()
        else_stmt: FnStmtNode | None = None
        if self.peek().kind == "KW" and self.peek().value == "else":
            self.advance()
            if self.peek().kind == "KW" and self.peek().value == "if":
                else_stmt = self._parse_if()
            else:
                else_stmt = self.parse_block()
        return FnIfStmt(cond, then_blk, else_stmt, loc)

    def _parse_while(self) -> FnWhileStmt:
        loc = self.expect_kw("while").loc
        cond = self.parse_expr(allow_struct_lit=False)
        body = self.parse_block()
        return FnWhileStmt(cond, body, loc)

    def _parse_for(self) -> FnForStmt:
        loc = self.expect_kw("for").loc
        init: FnStmtNode | None = None
        if self.peek().kind != "SEMI":
            if self.peek().kind == "KW" and self.peek().value == "let":
                init = self._parse_let()
            else:
                init = self._parse_assign_or_expr()
        self.expect("SEMI", "for expects ';' after init")

        cond: FnExpr | None = None
        if self.peek().kind != "SEMI":
            cond = self.parse_expr(allow_struct_lit=False)
        self.expect("SEMI", "for expects ';' after condition")

        step: FnStmtNode | None = None
        if self.peek().kind != "LBRACE":
            step = self._parse_assign_or_expr()
        body = self.parse_block()
        return FnForStmt(init, cond, step, body, loc)

    def _parse_match(self) -> FnMatchStmt:
        loc = self.expect_kw("match").loc
        scrutinee = self.parse_expr(allow_struct_lit=False)
        self.expect("LBRACE", "match expects '{'")
        arms: list[FnMatchArm] = []
        while self.peek().kind not in ("RBRACE", "EOF"):
            aloc = self.peek().loc
            if self.peek().kind == "IDENT" and self.peek().value == "_":
                self.advance()
                pats: tuple[FnExpr, ...] | None = None
            else:
                plist = [self._parse_match_pat()]
                while self.peek().kind == "PIPE":
                    self.advance()
                    plist.append(self._parse_match_pat())
                pats = tuple(plist)
            self.expect("FATARROW", "match arm expects '=>'")
            body = self.parse_block()
            arms.append(FnMatchArm(pats, body, aloc))
        self.expect("RBRACE", "unterminated match")
        return FnMatchStmt(scrutinee, tuple(arms), loc)

    def _parse_match_pat(self) -> FnExpr:
        tok = self.peek()
        if tok.kind == "MINUS":
            self.advance()
            inner = self._parse_match_pat()
            return FnUnaryExpr("-", inner, tok.loc)
        if tok.kind == "INT":
            self.advance()
            return FnIntLit(int(tok.value), tok.loc)
        if tok.kind == "KW" and tok.value in ("true", "false"):
            self.advance()
            return FnBoolLit(tok.value == "true", tok.loc)
        if tok.kind == "KW" and tok.value in ("sizeof", "alignof"):
            return self._parse_sizeof(is_alignof=(tok.value == "alignof"))
        if tok.kind == "KW" and tok.value == "offsetof":
            return self._parse_offsetof()
        if tok.kind in ("IDENT", "COLONCOLON"):
            p = self._parse_path()
            return FnPathExpr(p.rooted, p.parts, p.loc)
        raise MidwayError("E806", tok.loc, f"invalid match pattern token {tok.kind}")

    def _parse_assign_or_expr(self) -> FnStmtNode:
        lhs = self.parse_expr(allow_struct_lit=True)
        tok = self.peek()
        if tok.kind in _ASSIGN_OPS:
            op = _ASSIGN_OPS[tok.kind]
            self.advance()
            rhs = self.parse_expr(allow_struct_lit=True)
            return FnAssignStmt(op, lhs, rhs, tok.loc)
        return FnExprStmt(lhs, lhs.loc)

    # --- Expressions (exact Midway Plus precedence) ---

    def parse_expr(self, allow_struct_lit: bool = True) -> FnExpr:
        return self._parse_logor(allow_struct_lit)

    def _parse_logor(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_logand(allow_sl)
        while self.peek().kind == "OROR":
            op = self.advance()
            expr = FnBinaryExpr("||", expr, self._parse_logand(allow_sl), op.loc)
        return expr

    def _parse_logand(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_cmp(allow_sl)
        while self.peek().kind == "ANDAND":
            op = self.advance()
            expr = FnBinaryExpr("&&", expr, self._parse_cmp(allow_sl), op.loc)
        return expr

    def _parse_cmp(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_bitor(allow_sl)
        while self.peek().kind in ("EQEQ", "NEQ", "LT", "LE", "GT", "GE"):
            op = self.advance()
            expr = FnBinaryExpr(str(op.value), expr, self._parse_bitor(allow_sl), op.loc)
        return expr

    def _parse_bitor(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_bitxor(allow_sl)
        while self.peek().kind == "PIPE":
            op = self.advance()
            expr = FnBinaryExpr("|", expr, self._parse_bitxor(allow_sl), op.loc)
        return expr

    def _parse_bitxor(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_bitand(allow_sl)
        while self.peek().kind == "CARET":
            op = self.advance()
            expr = FnBinaryExpr("^", expr, self._parse_bitand(allow_sl), op.loc)
        return expr

    def _parse_bitand(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_shift(allow_sl)
        while self.peek().kind == "AMP":
            op = self.advance()
            expr = FnBinaryExpr("&", expr, self._parse_shift(allow_sl), op.loc)
        return expr

    def _parse_shift(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_add(allow_sl)
        while self.peek().kind in ("SHL", "SHR"):
            op = self.advance()
            expr = FnBinaryExpr(str(op.value), expr, self._parse_add(allow_sl), op.loc)
        return expr

    def _parse_add(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_mul(allow_sl)
        while self.peek().kind in ("PLUS", "MINUS"):
            op = self.advance()
            expr = FnBinaryExpr(str(op.value), expr, self._parse_mul(allow_sl), op.loc)
        return expr

    def _parse_mul(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_unary(allow_sl)
        while self.peek().kind in ("STAR", "SLASH", "PERCENT"):
            op = self.advance()
            expr = FnBinaryExpr(str(op.value), expr, self._parse_unary(allow_sl), op.loc)
        return expr

    def _parse_unary(self, allow_sl: bool) -> FnExpr:
        tok = self.peek()
        if tok.kind in ("PLUS", "MINUS", "BANG", "TILDE", "STAR", "AMP"):
            self.advance()
            return FnUnaryExpr(str(tok.value), self._parse_unary(allow_sl), tok.loc)
        return self._parse_postfix(allow_sl)

    def _parse_postfix(self, allow_sl: bool) -> FnExpr:
        expr = self._parse_primary(allow_sl)
        while True:
            tok = self.peek()
            if tok.kind == "LPAREN":
                self.advance()
                args: list[FnExpr] = []
                if self.peek().kind != "RPAREN":
                    args.append(self.parse_expr(allow_struct_lit=True))
                    while self.peek().kind == "COMMA":
                        self.advance()
                        if self.peek().kind == "RPAREN":
                            break
                        args.append(self.parse_expr(allow_struct_lit=True))
                self.expect("RPAREN", "expected ')'")
                expr = FnCallExpr(expr, tuple(args), tok.loc)
            elif tok.kind == "LBRACKET":
                self.advance()
                idx = self.parse_expr(allow_struct_lit=True)
                self.expect("RBRACKET", "expected ']'")
                expr = FnIndexExpr(expr, idx, tok.loc)
            elif tok.kind == "DOT":
                self.advance()
                ftok = self.expect("IDENT", "expected field name after '.'")
                expr = FnFieldExpr(expr, str(ftok.value), ftok.loc)
            else:
                break
        return expr

    def _parse_primary(self, allow_sl: bool) -> FnExpr:
        tok = self.peek()
        if tok.kind == "INT":
            self.advance()
            return FnIntLit(int(tok.value), tok.loc)
        if tok.kind == "STR":
            self.advance()
            return FnStrLit(bytes(tok.value), tok.loc)  # type: ignore[arg-type]
        if tok.kind == "LPAREN":
            self.advance()
            e = self.parse_expr(allow_struct_lit=True)
            self.expect("RPAREN", "expected ')'")
            return e
        if tok.kind == "KW":
            kw = str(tok.value)
            if kw in ("true", "false"):
                self.advance()
                return FnBoolLit(kw == "true", tok.loc)
            if kw == "null":
                self.advance()
                return FnNullLit(tok.loc)
            if kw in ("sizeof", "alignof"):
                return self._parse_sizeof(is_alignof=(kw == "alignof"))
            if kw == "offsetof":
                return self._parse_offsetof()
            if kw in ("zext", "sext", "trunc", "bitcast", "u32_to_ptr"):
                self.advance()
                self.expect("LPAREN", f"{kw} expects '('")
                try:
                    tty = self.parse_type()
                except MidwayError as exc:
                    raise MidwayError("E810", tok.loc, f"{kw} expects target type") from exc
                self.expect("COMMA", f"{kw} expects ','")
                operand = self.parse_expr(allow_struct_lit=False)
                self.expect("RPAREN", f"{kw} expects ')'")
                return FnConvertExpr(kw, tty, operand, tok.loc)
            if kw == "ptr_to_u32":
                self.advance()
                self.expect("LPAREN", "ptr_to_u32 expects '('")
                operand = self.parse_expr(allow_struct_lit=False)
                self.expect("RPAREN", "ptr_to_u32 expects ')'")
                return FnConvertExpr("ptr_to_u32", None, operand, tok.loc)
            if kw == "new":
                raise MidwayError(
                    "E200", tok.loc, "'new' requires an explicit scope qualifier (e.g. heap::new(T))"
                )

        if tok.kind in ("IDENT", "COLONCOLON"):
            p = self._parse_path(allow_trailing_new=True)
            if (
                self.peek().kind == "COLONCOLON"
                and self.peek(1).kind == "KW"
                and self.peek(1).value == "new"
            ):
                self.advance()  # ::
                new_tok = self.advance()  # new
                return self._parse_new(p, new_tok.loc)
            if allow_sl and self.peek().kind == "LBRACE":
                return self._parse_struct_lit(p)
            return FnPathExpr(p.rooted, p.parts, p.loc)

        raise MidwayError("E200", tok.loc, f"unexpected token {tok.kind} in @fn expression")

    def _parse_new(self, scope_path: PathExpr, loc: SourceLoc) -> FnNewExpr:
        self.expect("LPAREN", "new expects '('")
        elem_type = self.parse_type()
        count: FnExpr | None = None
        if self.peek().kind == "COMMA":
            self.advance()
            count = self.parse_expr(allow_struct_lit=False)
        self.expect("RPAREN", "new expects ')'")
        return FnNewExpr(scope_path, elem_type, count, loc)

    def _parse_sizeof(self, is_alignof: bool) -> FnSizeofExpr:
        loc = self.advance().loc  # sizeof / alignof
        self.expect("LPAREN", "expected '('")
        nxt = self.peek()
        # Unambiguous type starts: *, [, fn, primitive keyword
        if nxt.kind in ("STAR", "LBRACKET") or (
            nxt.kind == "KW" and (nxt.value == "fn" or str(nxt.value) in PRIM_INFO)
        ):
            ty = self.parse_type()
            if self.peek().kind != "RPAREN":
                raise MidwayError("E710", loc, "sizeof/alignof requires a type or named variable")
            self.advance()
            return FnSizeofExpr(is_alignof, ty, None, loc)

        # Otherwise parse as expression; accept only FnPathExpr or field chain (s.f.g)
        e = self.parse_expr(allow_struct_lit=False)
        self.expect("RPAREN", "expected ')'")
        if isinstance(e, FnPathExpr):
            return FnSizeofExpr(is_alignof, NamedTypeExpr(PathExpr(e.rooted, e.parts, e.loc), e.loc), e, loc)
        if isinstance(e, FnFieldExpr):
            return FnSizeofExpr(is_alignof, None, e, loc)
        raise MidwayError("E710", loc, "sizeof/alignof requires a type or named variable/field")

    def _parse_offsetof(self) -> FnOffsetofExpr:
        loc = self.advance().loc  # offsetof
        self.expect("LPAREN", "offsetof expects '('")
        if self.peek().kind in ("INT", "STR"):
            raise MidwayError("E710", loc, "offsetof requires a struct type")
        ty = self.parse_type()
        self.expect("COMMA", "offsetof expects ',' before field path")
        fields = [str(self.expect("IDENT", "offsetof expects field name").value)]
        while self.peek().kind == "DOT":
            self.advance()
            fields.append(str(self.expect("IDENT", "offsetof expects field name after '.'").value))
        if self.peek().kind != "RPAREN":
            raise MidwayError("E710", loc, "offsetof expects a struct field chain")
        self.advance()
        return FnOffsetofExpr(ty, tuple(fields), loc)

    def _parse_struct_lit(self, path: PathExpr) -> FnStructLitExpr:
        self.expect("LBRACE")
        fields: list[FnStructLitField] = []
        has_dotdot = False
        if self.peek().kind == "RBRACE":
            self.advance()
            return FnStructLitExpr(path, (), True, path.loc)
        while self.peek().kind not in ("RBRACE", "EOF"):
            if self.peek().kind == "DOTDOT":
                self.advance()
                has_dotdot = True
                if self.peek().kind == "COMMA":
                    self.advance()
                break
            ftok = self.expect("IDENT", "struct literal expects field name")
            self.expect("COLON", "struct literal expects ':'")
            fval = self.parse_expr(allow_struct_lit=True)
            fields.append(FnStructLitField(str(ftok.value), fval, ftok.loc))
            if self.peek().kind == "COMMA":
                self.advance()
            elif self.peek().kind not in ("RBRACE", "DOTDOT"):
                raise MidwayError("E200", self.peek().loc, "expected ',' or '}' in struct literal")
        self.expect("RBRACE", "unterminated struct literal")
        return FnStructLitExpr(path, tuple(fields), has_dotdot, path.loc)
