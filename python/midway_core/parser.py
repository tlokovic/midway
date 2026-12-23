"""Recursive-descent parser and AST definitions for Midway Core."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import MidwayError, SourceLoc
from .lexer import Token

# --- Expression AST ---


class Expr:
    loc: SourceLoc


@dataclass(frozen=True)
class IntLit(Expr):
    value: int
    loc: SourceLoc


@dataclass(frozen=True)
class StrLit(Expr):
    value: bytes
    loc: SourceLoc


@dataclass(frozen=True)
class PcExpr(Expr):
    loc: SourceLoc


@dataclass(frozen=True)
class PathExpr(Expr):
    rooted: bool
    parts: tuple[str, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class UnaryExpr(Expr):
    op: str
    operand: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class BinaryExpr(Expr):
    op: str
    left: Expr
    right: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class TernaryExpr(Expr):
    cond: Expr
    then_expr: Expr
    else_expr: Expr
    loc: SourceLoc


# --- Instruction Operands ---


class Operand:
    loc: SourceLoc


@dataclass(frozen=True)
class ExprOperand(Operand):
    expr: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class MemOperand(Operand):
    offset: Expr | None  # None for `(rs1)` in RV32A
    base: str
    loc: SourceLoc


# --- Statement AST ---


class Stmt:
    loc: SourceLoc


@dataclass(frozen=True)
class ImportStmt(Stmt):
    alias: str
    path: bytes
    loc: SourceLoc


@dataclass(frozen=True)
class ConstStmt(Stmt):
    name: str
    expr: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class UseStmt(Stmt):
    alias: str | None
    rooted: bool
    parts: tuple[str, ...]
    wildcard: bool
    loc: SourceLoc


@dataclass(frozen=True)
class TmplStmt(Stmt):
    name: str
    params: tuple[str, ...]
    body: tuple[Stmt, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class InstStmt(Stmt):
    target: PathExpr
    args: tuple[Expr, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class IfBranch:
    cond: Expr | None  # None for @else
    body: tuple[Stmt, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class IfStmt(Stmt):
    branches: tuple[IfBranch, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class ScopeStmt(Stmt):
    name: str | None
    at_kind: str | None  # None | "pending" | "range"
    start_expr: Expr | None
    end_expr: Expr | None
    body: tuple[Stmt, ...]
    loc: SourceLoc
    align_expr: Expr | None = None


@dataclass(frozen=True)
class NorvcStmt(Stmt):
    body: tuple[Stmt, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class LabelStmt(Stmt):
    name: str
    loc: SourceLoc


@dataclass(frozen=True)
class AlignStmt(Stmt):
    expr: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class DataStmt(Stmt):
    directive: str  # @u8, @i8, @u16, @i16, @u32, @i32
    values: tuple[Expr, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class TextStmt(Stmt):
    expr: Expr  # StrLit or PathExpr (tmpl param)
    loc: SourceLoc


@dataclass(frozen=True)
class BitsStmt(Stmt):
    directive: str  # @bits or @bits_msb
    expr: Expr  # StrLit or PathExpr (tmpl param)
    loc: SourceLoc


@dataclass(frozen=True)
class IncbinStmt(Stmt):
    expr: Expr  # StrLit or PathExpr (tmpl param)
    loc: SourceLoc


@dataclass(frozen=True)
class FillStmt(Stmt):
    count: Expr
    byte: Expr
    loc: SourceLoc


@dataclass(frozen=True)
class Crc32Stmt(Stmt):
    targets: tuple[PathExpr, ...]
    loc: SourceLoc


@dataclass(frozen=True)
class PlaceStmt(Stmt):
    alias: str | None
    target: PathExpr
    loc: SourceLoc


@dataclass(frozen=True)
class DisplaceStmt(Stmt):
    alias: str | None
    target: PathExpr
    loc: SourceLoc


@dataclass(frozen=True)
class AssertStmt(Stmt):
    expr: Expr
    message: Expr | None
    loc: SourceLoc


@dataclass(frozen=True)
class OutputStmt(Stmt):
    outfile: bytes
    target: PathExpr
    loc: SourceLoc


@dataclass(frozen=True)
class InsnStmt(Stmt):
    mnemonic: str
    operands: tuple[Operand, ...]
    loc: SourceLoc


class Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.pos = 0

    def peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def advance(self) -> Token:
        tok = self.tokens[self.pos]
        if tok.kind != "EOF":
            self.pos += 1
        return tok

    def skip_seps(self) -> None:
        while self.peek().kind in ("NEWLINE", "SEMI"):
            self.advance()

    def skip_newlines(self) -> None:
        while self.peek().kind == "NEWLINE":
            self.advance()

    def expect(self, kind: str, msg: str = "") -> Token:
        tok = self.peek()
        if tok.kind != kind:
            if tok.kind == "EOF":
                raise MidwayError("E201", tok.loc, msg or f"expected {kind}")
            raise MidwayError("E200", tok.loc, msg or f"expected {kind}, got {tok.kind}")
        return self.advance()

    def expect_stmt_end(self) -> None:
        tok = self.peek()
        if tok.kind in ("NEWLINE", "SEMI", "RBRACE", "EOF"):
            if tok.kind in ("NEWLINE", "SEMI"):
                self.advance()
            return
        raise MidwayError("E200", tok.loc, f"expected end of statement, got {tok.kind}")

    def parse_file(self) -> tuple[Stmt, ...]:
        stmts: list[Stmt] = []
        self.skip_seps()
        while self.peek().kind != "EOF":
            stmts.append(self.parse_stmt())
            self.skip_seps()
        return tuple(stmts)

    def parse_block(self) -> tuple[Stmt, ...]:
        self.expect("LBRACE", "expected '{'")
        stmts: list[Stmt] = []
        self.skip_seps()
        while self.peek().kind not in ("RBRACE", "EOF"):
            stmts.append(self.parse_stmt())
            self.skip_seps()
        if self.peek().kind == "EOF":
            raise MidwayError("E201", self.peek().loc, "unterminated '{' block")
        self.advance()  # '}'
        return tuple(stmts)

    def parse_path(self) -> PathExpr:
        tok = self.peek()
        loc = tok.loc
        rooted = False
        if tok.kind == "COLONCOLON":
            rooted = True
            self.advance()
        first = self.expect("IDENT", "expected identifier in path")
        parts = [str(first.value)]
        while self.peek().kind == "COLONCOLON":
            self.advance()
            nxt = self.expect("IDENT", "expected identifier after '::'")
            parts.append(str(nxt.value))
        return PathExpr(rooted=rooted, parts=tuple(parts), loc=loc)

    def parse_at_clause(self) -> tuple[str, Expr | None, Expr | None]:
        """Parse `@at ?`, `@at <start>`, `@at <start>..`, `@at <start>..<end>`, `@at ..<end>`."""
        self.expect("DIR")  # @at
        if self.peek().kind == "QUESTION":
            self.advance()
            return "pending", None, None
        if self.peek().kind == "DOTDOT":
            self.advance()
            end_expr = self.parse_expr()
            return "range", None, end_expr
        start_expr = self.parse_expr()
        if self.peek().kind == "DOTDOT":
            self.advance()
            if self.peek().kind == "LBRACE" or (
                self.peek().kind == "DIR" and self.peek().value == "@align"
            ):
                return "range", start_expr, None
            end_expr = self.parse_expr()
            return "range", start_expr, end_expr
        return "range", start_expr, None

    def _parse_opt_scope_align(self) -> Expr | None:
        if self.peek().kind == "DIR" and self.peek().value == "@align":
            self.advance()
            return self.parse_expr()
        return None

    def parse_stmt(self) -> Stmt:
        tok = self.peek()

        # Anonymous scope `{ ... }`
        if tok.kind == "LBRACE":
            body = self.parse_block()
            return ScopeStmt(None, None, None, None, body, tok.loc)

        # Directives starting with '@'
        if tok.kind == "DIR":
            d = str(tok.value)
            if d == "@at":
                at_kind, s_expr, e_expr = self.parse_at_clause()
                align_expr = self._parse_opt_scope_align()
                body = self.parse_block()
                return ScopeStmt(None, at_kind, s_expr, e_expr, body, tok.loc, align_expr)
            if d == "@const":
                self.advance()
                name = str(self.expect("IDENT", "@const expects name").value)
                self.expect("EQ", "@const expects '='")
                expr = self.parse_expr()
                self.expect_stmt_end()
                return ConstStmt(name, expr, tok.loc)
            if d == "@use":
                return self._parse_use(None, tok.loc)
            if d == "@tmpl":
                return self._parse_tmpl()
            if d == "@inst":
                self.advance()
                target = self.parse_path()
                self.expect("LPAREN", "@inst expects '('")
                args: list[Expr] = []
                if self.peek().kind != "RPAREN":
                    args.append(self.parse_expr())
                    while self.peek().kind == "COMMA":
                        self.advance()
                        args.append(self.parse_expr())
                self.expect("RPAREN", "@inst expects ')'")
                self.expect_stmt_end()
                return InstStmt(target, tuple(args), tok.loc)
            if d == "@if":
                return self._parse_if()
            if d == "@norvc":
                self.advance()
                body = self.parse_block()
                return NorvcStmt(body, tok.loc)
            if d == "@align":
                self.advance()
                expr = self.parse_expr()
                self.expect_stmt_end()
                return AlignStmt(expr, tok.loc)
            if d == "@assert":
                self.advance()
                expr = self.parse_expr()
                msg: Expr | None = None
                if self.peek().kind == "COMMA":
                    self.advance()
                    msg = self.parse_expr()
                self.expect_stmt_end()
                return AssertStmt(expr, msg, tok.loc)
            if d in ("@u8", "@i8", "@u16", "@i16", "@u32", "@i32"):
                self.advance()
                vals = [self.parse_expr()]
                while self.peek().kind == "COMMA":
                    self.advance()
                    vals.append(self.parse_expr())
                self.expect_stmt_end()
                return DataStmt(d, tuple(vals), tok.loc)
            if d == "@text":
                self.advance()
                expr = self.parse_expr()
                self.expect_stmt_end()
                return TextStmt(expr, tok.loc)
            if d in ("@bits", "@bits_msb"):
                self.advance()
                expr = self.parse_expr()
                self.expect_stmt_end()
                return BitsStmt(d, expr, tok.loc)
            if d == "@incbin":
                self.advance()
                expr = self.parse_expr()
                self.expect_stmt_end()
                return IncbinStmt(expr, tok.loc)
            if d == "@fill":
                self.advance()
                cnt = self.parse_expr()
                self.expect("COMMA", "@fill expects ','")
                val = self.parse_expr()
                self.expect_stmt_end()
                return FillStmt(cnt, val, tok.loc)
            if d == "@crc32":
                self.advance()
                targets = [self.parse_path()]
                while self.peek().kind == "COMMA":
                    self.advance()
                    targets.append(self.parse_path())
                self.expect_stmt_end()
                return Crc32Stmt(tuple(targets), tok.loc)
            if d == "@place":
                self.advance()
                target = self.parse_path()
                self.expect_stmt_end()
                return PlaceStmt(None, target, tok.loc)
            if d == "@displace":
                self.advance()
                target = self.parse_path()
                self.expect_stmt_end()
                return DisplaceStmt(None, target, tok.loc)
            if d == "@output":
                self.advance()
                out_tok = self.expect("STR", "@output expects string path")
                target = self.parse_path()
                self.expect_stmt_end()
                return OutputStmt(bytes(out_tok.value), target, tok.loc)
            raise MidwayError("E200", tok.loc, f"unexpected directive {d}")

        # Statements starting with an identifier
        if tok.kind == "IDENT":
            nxt = self.peek(1)
            # Label: `name:`
            if nxt.kind == "COLON":
                self.advance()
                self.advance()
                return LabelStmt(str(tok.value), tok.loc)
            # Named scope: `name { ... }`
            if nxt.kind == "LBRACE":
                name = str(self.advance().value)
                body = self.parse_block()
                return ScopeStmt(name, None, None, None, body, tok.loc)
            # Named directives: `name @at ...`, `name @import ...`, `name @use ...`,
            # `name @place ...`, `name @displace ...`
            if nxt.kind == "DIR":
                d = str(nxt.value)
                if d == "@at":
                    name = str(self.advance().value)
                    at_kind, s_expr, e_expr = self.parse_at_clause()
                    align_expr = self._parse_opt_scope_align()
                    body = self.parse_block()
                    return ScopeStmt(name, at_kind, s_expr, e_expr, body, tok.loc, align_expr)
                if d == "@align":
                    name = str(self.advance().value)
                    self.advance()  # @align
                    align_expr = self.parse_expr()
                    body = self.parse_block()
                    return ScopeStmt(name, None, None, None, body, tok.loc, align_expr)
                if d == "@import":
                    name = str(self.advance().value)
                    self.advance()
                    p_tok = self.expect("STR", "@import expects string path")
                    self.expect_stmt_end()
                    return ImportStmt(name, bytes(p_tok.value), tok.loc)
                if d == "@use":
                    name = str(self.advance().value)
                    return self._parse_use(name, tok.loc)
                if d == "@place":
                    name = str(self.advance().value)
                    self.advance()
                    target = self.parse_path()
                    self.expect_stmt_end()
                    return PlaceStmt(name, target, tok.loc)
                if d == "@displace":
                    name = str(self.advance().value)
                    self.advance()
                    target = self.parse_path()
                    self.expect_stmt_end()
                    return DisplaceStmt(name, target, tok.loc)

            # Otherwise: RISC-V instruction `mnemonic [op1, op2, ...]`
            return self._parse_insn()

        raise MidwayError("E200", tok.loc, f"unexpected token {tok.kind}")

    def _parse_use(self, alias: str | None, loc: SourceLoc) -> UseStmt:
        self.expect("DIR")  # @use
        rooted = False
        if self.peek().kind == "COLONCOLON":
            rooted = True
            self.advance()
        parts = [str(self.expect("IDENT", "@use expects path").value)]
        wildcard = False
        while self.peek().kind == "COLONCOLON":
            self.advance()
            if self.peek().kind == "STAR":
                self.advance()
                wildcard = True
                break
            parts.append(str(self.expect("IDENT", "@use expects identifier after '::'").value))
        if wildcard and alias is not None:
            raise MidwayError("E200", loc, "cannot alias wildcard @use")
        self.expect_stmt_end()
        return UseStmt(alias, rooted, tuple(parts), wildcard, loc)

    def _parse_tmpl(self) -> TmplStmt:
        loc = self.advance().loc  # @tmpl
        name = str(self.expect("IDENT", "@tmpl expects name").value)
        self.expect("LPAREN", "@tmpl expects '('")
        params: list[str] = []
        if self.peek().kind != "RPAREN":
            params.append(str(self.expect("IDENT", "@tmpl expects parameter name").value))
            while self.peek().kind == "COMMA":
                self.advance()
                params.append(str(self.expect("IDENT", "@tmpl expects parameter name").value))
        self.expect("RPAREN", "@tmpl expects ')'")
        body = self.parse_block()
        return TmplStmt(name, tuple(params), body, loc)

    def _parse_if(self) -> IfStmt:
        loc = self.advance().loc  # @if
        cond = self.parse_expr()
        body = self.parse_block()
        branches = [IfBranch(cond, body, loc)]

        while True:
            save = self.pos
            self.skip_newlines()
            if self.peek().kind == "DIR" and self.peek().value == "@elif":
                eloc = self.advance().loc
                econd = self.parse_expr()
                ebody = self.parse_block()
                branches.append(IfBranch(econd, ebody, eloc))
                continue
            if self.peek().kind == "DIR" and self.peek().value == "@else":
                eloc = self.advance().loc
                ebody = self.parse_block()
                branches.append(IfBranch(None, ebody, eloc))
                break
            self.pos = save
            break

        return IfStmt(tuple(branches), loc)

    def _parse_insn(self) -> InsnStmt:
        mn_tok = self.advance()
        mnemonic = str(mn_tok.value)
        operands: list[Operand] = []
        if self.peek().kind not in ("NEWLINE", "SEMI", "RBRACE", "EOF"):
            operands.append(self._parse_operand())
            while self.peek().kind == "COMMA":
                self.advance()
                operands.append(self._parse_operand())
        self.expect_stmt_end()
        return InsnStmt(mnemonic, tuple(operands), mn_tok.loc)

    def _parse_operand(self) -> Operand:
        tok = self.peek()
        # RV32A bare `(rs1)` memory operand: `(` IDENT `)` followed by COMMA/NEWLINE/SEMI/RBRACE/EOF
        if (
            tok.kind == "LPAREN"
            and self.peek(1).kind == "IDENT"
            and self.peek(2).kind == "RPAREN"
            and self.peek(3).kind in ("COMMA", "NEWLINE", "SEMI", "RBRACE", "EOF")
        ):
            self.advance()
            reg = str(self.advance().value)
            self.advance()
            return MemOperand(None, reg, tok.loc)

        expr = self.parse_expr()
        # Check for `offset(rs1)` memory operand
        if self.peek().kind == "LPAREN":
            self.advance()
            base_tok = self.expect("IDENT", "expected base register in memory operand")
            self.expect("RPAREN", "expected ')' after base register")
            return MemOperand(expr, str(base_tok.value), tok.loc)
        return ExprOperand(expr, tok.loc)

    # --- Expressions (precedence 12 down to 1) ---

    def parse_expr(self) -> Expr:
        return self._parse_ternary()

    def _parse_ternary(self) -> Expr:
        expr = self._parse_or()
        if self.peek().kind == "QUESTION":
            loc = self.advance().loc
            then_e = self.parse_expr()
            self.expect("COLON", "expected ':' in ternary expression")
            else_e = self._parse_ternary()
            return TernaryExpr(expr, then_e, else_e, loc)
        return expr

    def _parse_or(self) -> Expr:
        expr = self._parse_and()
        while self.peek().kind == "OROR":
            op = self.advance()
            expr = BinaryExpr("||", expr, self._parse_and(), op.loc)
        return expr

    def _parse_and(self) -> Expr:
        expr = self._parse_cmp()
        while self.peek().kind == "ANDAND":
            op = self.advance()
            expr = BinaryExpr("&&", expr, self._parse_cmp(), op.loc)
        return expr

    def _parse_cmp(self) -> Expr:
        expr = self._parse_bitor()
        while self.peek().kind in ("EQEQ", "NEQ", "LT", "LE", "GT", "GE"):
            op = self.advance()
            expr = BinaryExpr(str(op.value), expr, self._parse_bitor(), op.loc)
        return expr

    def _parse_bitor(self) -> Expr:
        expr = self._parse_bitxor()
        while self.peek().kind == "PIPE":
            op = self.advance()
            expr = BinaryExpr("|", expr, self._parse_bitxor(), op.loc)
        return expr

    def _parse_bitxor(self) -> Expr:
        expr = self._parse_bitand()
        while self.peek().kind == "CARET":
            op = self.advance()
            expr = BinaryExpr("^", expr, self._parse_bitand(), op.loc)
        return expr

    def _parse_bitand(self) -> Expr:
        expr = self._parse_shift()
        while self.peek().kind == "AMP":
            op = self.advance()
            expr = BinaryExpr("&", expr, self._parse_shift(), op.loc)
        return expr

    def _parse_shift(self) -> Expr:
        expr = self._parse_add()
        while self.peek().kind in ("SHL", "SHR"):
            op = self.advance()
            expr = BinaryExpr(str(op.value), expr, self._parse_add(), op.loc)
        return expr

    def _parse_add(self) -> Expr:
        expr = self._parse_mul()
        while self.peek().kind in ("PLUS", "MINUS"):
            op = self.advance()
            expr = BinaryExpr(str(op.value), expr, self._parse_mul(), op.loc)
        return expr

    def _parse_mul(self) -> Expr:
        expr = self._parse_unary()
        while self.peek().kind in ("STAR", "SLASH", "PERCENT"):
            op = self.advance()
            expr = BinaryExpr(str(op.value), expr, self._parse_unary(), op.loc)
        return expr

    def _parse_unary(self) -> Expr:
        tok = self.peek()
        if tok.kind in ("MINUS", "PLUS", "TILDE", "BANG"):
            self.advance()
            return UnaryExpr(str(tok.value), self._parse_unary(), tok.loc)
        return self._parse_primary()

    def _parse_primary(self) -> Expr:
        tok = self.peek()
        if tok.kind == "INT":
            self.advance()
            return IntLit(int(tok.value), tok.loc)
        if tok.kind == "STR":
            self.advance()
            return StrLit(bytes(tok.value), tok.loc)
        if tok.kind == "DIR" and tok.value == "@pc":
            self.advance()
            return PcExpr(tok.loc)
        if tok.kind in ("IDENT", "COLONCOLON"):
            return self.parse_path()
        if tok.kind == "LPAREN":
            self.advance()
            inner = self.parse_expr()
            self.expect("RPAREN", "expected ')'")
            return inner
        if tok.kind == "EOF":
            raise MidwayError("E201", tok.loc, "unexpected end of file in expression")
        raise MidwayError("E200", tok.loc, f"unexpected token {tok.kind} in expression")
