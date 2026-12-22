"""Midway Plus outer-layer recursive-descent parser (extends Midway Core Parser)."""

from __future__ import annotations

from midway_core.errors import MidwayError, SourceLoc
from midway_core.lexer import Token
from midway_core.parser import (
    ConstStmt,
    Expr,
    Parser as CoreParser,
    PathExpr,
    Stmt,
    StrLit,
)

from .ast_nodes import (
    AddrOfExpr,
    AlignofExpr,
    ArrayLitExpr,
    ArrayTypeExpr,
    AsmFnStmt,
    FnParam,
    FnStmt,
    FnTypeExpr,
    NamedTypeExpr,
    OffsetofExpr,
    PrimTypeExpr,
    PtrTypeExpr,
    SizeofExpr,
    StaticStmt,
    StructFieldDecl,
    StructLitExpr,
    StructLitField,
    StructStmt,
    TypeExpr,
    TypeStmt,
    TypedConstStmt,
)
from .types import PRIM_INFO


class PlusParser(CoreParser):
    """Recursive-descent parser for Midway Plus outer syntax."""

    def __init__(self, tokens: list[Token]) -> None:
        super().__init__(tokens)

    # --- Type Expression Parsing ---

    def parse_type(self) -> TypeExpr:
        tok = self.peek()
        loc = tok.loc

        if tok.kind == "STAR":
            self.advance()
            inner = self.parse_type()
            return PtrTypeExpr(inner, loc)

        if tok.kind == "LBRACKET":
            self.advance()
            elem = self.parse_type()
            self.expect("SEMI", "array type expects ';' before length")
            if self.peek().kind == "IDENT" and self.peek().value == "_":
                self.advance()
                length: Expr | None = None
            else:
                length = self.parse_expr()
            self.expect("RBRACKET", "array type expects ']'")
            return ArrayTypeExpr(elem, length, loc)

        if tok.kind == "IDENT" and tok.value == "fn":
            self.advance()
            self.expect("LPAREN", "function type expects '('")
            params: list[TypeExpr] = []
            self.skip_newlines()
            if self.peek().kind != "RPAREN":
                params.append(self.parse_type())
                self.skip_newlines()
                while self.peek().kind == "COMMA":
                    self.advance()
                    self.skip_newlines()
                    if self.peek().kind == "RPAREN":
                        break
                    params.append(self.parse_type())
                    self.skip_newlines()
            self.expect("RPAREN", "function type expects ')'")
            ret: TypeExpr | None = None
            if self.peek().kind == "ARROW":
                self.advance()
                ret = self.parse_type()
            return FnTypeExpr(tuple(params), ret, loc)

        if tok.kind == "IDENT" and str(tok.value) in PRIM_INFO:
            # Primitive name (only if not followed by '::')
            if self.peek(1).kind != "COLONCOLON":
                self.advance()
                return PrimTypeExpr(str(tok.value), loc)

        if tok.kind in ("IDENT", "COLONCOLON"):
            path = self.parse_path()
            return NamedTypeExpr(path, loc)

        raise MidwayError("E200", loc, f"expected type, got {tok.kind}")

    # --- Initializer Expression Parsing (@static, @struct default, typed @const) ---

    def parse_init_expr(self) -> Expr:
        tok = self.peek()
        loc = tok.loc

        if tok.kind == "LBRACKET":
            self.advance()
            elems: list[Expr] = []
            self.skip_newlines()
            if self.peek().kind != "RBRACKET":
                elems.append(self.parse_init_expr())
                self.skip_newlines()
                while self.peek().kind == "COMMA":
                    self.advance()
                    self.skip_newlines()
                    if self.peek().kind == "RBRACKET":
                        break
                    elems.append(self.parse_init_expr())
                    self.skip_newlines()
            self.expect("RBRACKET", "array literal expects ']'")
            return ArrayLitExpr(tuple(elems), loc)

        if tok.kind == "AMP":
            self.advance()
            target = self.parse_path()
            return AddrOfExpr(target, loc)

        # Lookahead for struct literal: `<path> { ... }`
        if self._is_struct_lit_ahead():
            return self._parse_struct_lit()

        return self.parse_expr()

    def _is_struct_lit_ahead(self) -> bool:
        off = 0
        if self.peek(off).kind == "COLONCOLON":
            off += 1
        if self.peek(off).kind != "IDENT":
            return False
        off += 1
        while self.peek(off).kind == "COLONCOLON":
            off += 1
            if self.peek(off).kind != "IDENT":
                return False
            off += 1
        return self.peek(off).kind == "LBRACE"

    def _parse_struct_lit(self) -> StructLitExpr:
        path = self.parse_path()
        loc = path.loc
        self.expect("LBRACE", "struct literal expects '{'")
        fields: list[StructLitField] = []
        has_dotdot = False
        self.skip_newlines()
        if self.peek().kind == "RBRACE":
            # `Cfg {}` is shorthand for `Cfg { .. }`
            self.advance()
            return StructLitExpr(path, (), True, loc)

        while self.peek().kind not in ("RBRACE", "EOF"):
            if self.peek().kind == "DOTDOT":
                self.advance()
                has_dotdot = True
                self.skip_newlines()
                if self.peek().kind == "COMMA":
                    self.advance()
                    self.skip_newlines()
                break
            ftok = self.expect("IDENT", "struct literal expects field name")
            self.expect("COLON", "struct literal expects ':' after field name")
            fval = self.parse_init_expr()
            fields.append(StructLitField(str(ftok.value), fval, ftok.loc))
            self.skip_newlines()
            if self.peek().kind == "COMMA":
                self.advance()
                self.skip_newlines()
            elif self.peek().kind not in ("RBRACE", "DOTDOT"):
                raise MidwayError("E200", self.peek().loc, "expected ',' or '}' in struct literal")

        self.expect("RBRACE", "unterminated struct literal")
        return StructLitExpr(path, tuple(fields), has_dotdot, loc)

    # --- Extended Primary Expressions (@sizeof / @alignof) ---

    def _parse_primary(self) -> Expr:
        tok = self.peek()
        if tok.kind == "DIR" and tok.value in ("@sizeof", "@alignof"):
            is_sizeof = tok.value == "@sizeof"
            self.advance()
            self.expect("LPAREN", f"{tok.value} expects '('")
            # Reject obvious non-type/non-path arguments like string/int literals as [E710]
            nxt = self.peek()
            if nxt.kind in ("INT", "STR"):
                raise MidwayError("E710", tok.loc, f"{tok.value} requires a type or named variable")
            target = self.parse_type()
            if self.peek().kind != "RPAREN":
                raise MidwayError("E710", tok.loc, f"{tok.value} requires a type or named variable")
            self.advance()  # ')'
            return SizeofExpr(target, tok.loc) if is_sizeof else AlignofExpr(target, tok.loc)
        if tok.kind == "DIR" and tok.value == "@offsetof":
            self.advance()
            self.expect("LPAREN", "@offsetof expects '('")
            if self.peek().kind in ("INT", "STR"):
                raise MidwayError("E710", tok.loc, "@offsetof requires a struct type")
            target = self.parse_type()
            self.expect("COMMA", "@offsetof expects ',' before field path")
            ftok = self.expect("IDENT", "@offsetof expects field name")
            fields = tuple(str(ftok.value).split("."))
            if self.peek().kind != "RPAREN":
                raise MidwayError("E710", tok.loc, "@offsetof expects a struct field chain")
            self.advance()  # ')'
            return OffsetofExpr(target, fields, tok.loc)
        return super()._parse_primary()

    # --- Extended Outer Statements ---

    def parse_stmt(self) -> Stmt:
        tok = self.peek()
        if tok.kind == "DIR":
            d = str(tok.value)
            if d == "@const":
                return self._parse_plus_const()
            if d == "@type":
                return self._parse_type_stmt()
            if d == "@struct":
                return self._parse_struct_stmt()
            if d == "@static":
                return self._parse_static_stmt()
            if d == "@asm_fn":
                return self._parse_asm_fn_stmt()
            if d == "@fn":
                return self._parse_fn_stmt()
        return super().parse_stmt()

    def _parse_plus_const(self) -> Stmt:
        loc = self.advance().loc  # @const
        name = str(self.expect("IDENT", "@const expects name").value)
        if self.peek().kind == "COLON":
            self.advance()
            ty = self.parse_type()
            self.expect("EQ", "typed @const expects '='")
            expr = self.parse_init_expr()
            self.expect_stmt_end()
            return TypedConstStmt(name, ty, expr, loc)
        self.expect("EQ", "@const expects '='")
        expr = self.parse_expr()
        self.expect_stmt_end()
        return ConstStmt(name, expr, loc)

    def _parse_type_stmt(self) -> TypeStmt:
        loc = self.advance().loc  # @type
        name = str(self.expect("IDENT", "@type expects name").value)
        self.expect("EQ", "@type expects '='")
        ty = self.parse_type()
        self.expect_stmt_end()
        return TypeStmt(name, ty, loc)

    def _parse_struct_stmt(self) -> StructStmt:
        loc = self.advance().loc  # @struct
        name = str(self.expect("IDENT", "@struct expects name").value)
        self.expect("LBRACE", "@struct expects '{'")
        fields: list[StructFieldDecl] = []
        self.skip_seps()
        while self.peek().kind not in ("RBRACE", "EOF"):
            ftok = self.expect("IDENT", "@struct expects field name")
            self.expect("COLON", "@struct field expects ':'")
            fty = self.parse_type()
            default: Expr | None = None
            if self.peek().kind == "EQ":
                self.advance()
                default = self.parse_init_expr()
            fields.append(StructFieldDecl(str(ftok.value), fty, default, ftok.loc))
            if self.peek().kind == "COMMA":
                self.advance()
            self.skip_seps()
        if self.peek().kind == "EOF":
            raise MidwayError("E201", self.peek().loc, "unterminated '@struct' block")
        self.advance()  # '}'
        return StructStmt(name, tuple(fields), loc)

    def _parse_static_stmt(self) -> StaticStmt:
        loc = self.advance().loc  # @static
        name = str(self.expect("IDENT", "@static expects name").value)
        self.expect("COLON", "@static expects ':'")
        ty = self.parse_type()
        init: Expr | None = None
        if self.peek().kind == "EQ":
            self.advance()
            init = self.parse_init_expr()
        self.expect_stmt_end()
        return StaticStmt(name, ty, init, loc)

    def _parse_fn_params(self) -> tuple[tuple[FnParam, ...], TypeExpr | None]:
        self.expect("LPAREN", "function signature expects '('")
        params: list[FnParam] = []
        self.skip_newlines()
        if self.peek().kind != "RPAREN":
            ptok = self.expect("IDENT", "parameter expects name")
            self.expect("COLON", "parameter expects ':'")
            pty = self.parse_type()
            params.append(FnParam(str(ptok.value), pty, ptok.loc))
            self.skip_newlines()
            while self.peek().kind == "COMMA":
                self.advance()
                self.skip_newlines()
                if self.peek().kind == "RPAREN":
                    break
                ptok = self.expect("IDENT", "parameter expects name")
                self.expect("COLON", "parameter expects ':'")
                pty = self.parse_type()
                params.append(FnParam(str(ptok.value), pty, ptok.loc))
                self.skip_newlines()
        self.expect("RPAREN", "function signature expects ')'")
        ret: TypeExpr | None = None
        if self.peek().kind == "ARROW":
            self.advance()
            ret = self.parse_type()
        return tuple(params), ret

    def _parse_asm_fn_stmt(self) -> AsmFnStmt:
        loc = self.advance().loc  # @asm_fn
        name = str(self.expect("IDENT", "@asm_fn expects name").value)
        params, ret = self._parse_fn_params()
        body = self.parse_block()
        return AsmFnStmt(name, params, ret, body, loc)

    def _parse_fn_stmt(self) -> FnStmt:
        loc = self.advance().loc  # @fn
        name = str(self.expect("IDENT", "@fn expects name").value)
        params, ret = self._parse_fn_params()
        btok = self.expect("FN_BODY", "@fn expects '{ ... }' body")
        body_text, body_loc = btok.value  # type: ignore[misc]
        assert isinstance(body_text, str) and isinstance(body_loc, SourceLoc)
        return FnStmt(name, params, ret, body_text, body_loc, loc)
