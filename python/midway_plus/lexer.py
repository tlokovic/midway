"""Midway Plus outer-layer CP437 lexer (superset of Midway Core lexer).

Captures `@fn` bodies verbatim as `FN_BODY` tokens so inner `@fn` lexical rules
(semicolon terminators, bare keywords, zero `@` sigils) remain strictly
isolated from outer RV32 assembly lexical rules.
"""

from __future__ import annotations

from midway_core.errors import MidwayError, SourceLoc
from midway_core.lexer import (
    Token,
    _CORE_DIRECTIVES,
    _is_ident_cont,
    _is_ident_start,
    _parse_number,
    _read_escape,
)

_PLUS_DIRECTIVES = _CORE_DIRECTIVES | frozenset(
    {
        "@fn",
        "@asm_fn",
        "@struct",
        "@type",
        "@static",
        "@sizeof",
        "@alignof",
        "@offsetof",
    }
)

_TWO_CHAR_OPS = {
    "::": "COLONCOLON",
    "..": "DOTDOT",
    "->": "ARROW",
    "<<": "SHL",
    ">>": "SHR",
    "==": "EQEQ",
    "!=": "NEQ",
    "<=": "LE",
    ">=": "GE",
    "&&": "ANDAND",
    "||": "OROR",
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
    "?": "QUESTION",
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
}


def _scan_fn_body(src: str, start_idx: int, cur_file: str, line: int) -> tuple[str, int, int]:
    """Scan balanced `{ ... }` body of an `@fn` starting at `{` (index `start_idx`).

    Returns `(inner_text, next_idx_after_rbrace, updated_line)`.
    """
    n = len(src)
    assert src[start_idx] == "{"
    open_loc = SourceLoc(cur_file, line)
    i = start_idx + 1
    depth = 1
    while i < n:
        ch = src[i]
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
            cmt_loc = SourceLoc(cur_file, line)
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
            str_loc = SourceLoc(cur_file, line)
            i += 1
            closed = False
            while i < n and src[i] not in ("\r", "\n"):
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == '"':
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise MidwayError("E101", str_loc)
            continue
        if ch == "'":
            ch_loc = SourceLoc(cur_file, line)
            i += 1
            closed = False
            while i < n and src[i] not in ("\r", "\n"):
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == "'":
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise MidwayError("E102", ch_loc)
            continue
        if ch == "{":
            depth += 1
            i += 1
            continue
        if ch == "}":
            depth -= 1
            if depth == 0:
                return src[start_idx + 1 : i], i + 1, line
            i += 1
            continue
        i += 1
    raise MidwayError("E201", open_loc, "unterminated '@fn' body")


def tokenize_plus(data: bytes, filename: str) -> list[Token]:
    """Lex CP437 Midway Plus source bytes into outer-layer Tokens."""
    src = data.decode("cp437")
    tokens: list[Token] = []
    cur_file = filename
    line = 1
    line_pinned = False
    i = 0
    n = len(src)
    expect_fn_body = False

    def loc_here() -> SourceLoc:
        return SourceLoc(cur_file, line)

    while i < n:
        ch = src[i]

        if ch in (" ", "\t"):
            i += 1
            continue

        if ch == "\r":
            tokens.append(Token("NEWLINE", "\n", loc_here()))
            if i + 1 < n and src[i + 1] == "\n":
                i += 2
            else:
                i += 1
            if not line_pinned:
                line += 1
            continue
        if ch == "\n":
            tokens.append(Token("NEWLINE", "\n", loc_here()))
            i += 1
            if not line_pinned:
                line += 1
            continue

        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] not in ("\r", "\n"):
                i += 1
            continue

        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            start_loc = loc_here()
            i += 2
            spanned_nl = False
            closed = False
            while i + 1 < n:
                if src[i] == "*" and src[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if src[i] == "\r":
                    spanned_nl = True
                    if i + 1 < n and src[i + 1] == "\n":
                        i += 2
                    else:
                        i += 1
                    if not line_pinned:
                        line += 1
                elif src[i] == "\n":
                    spanned_nl = True
                    i += 1
                    if not line_pinned:
                        line += 1
                else:
                    i += 1
            if not closed:
                raise MidwayError("E103", start_loc)
            if spanned_nl:
                tokens.append(Token("NEWLINE", "\n", start_loc))
            continue

        if ch == '"':
            start_loc = loc_here()
            i += 1
            buf = bytearray()
            closed = False
            while i < n and src[i] not in ("\r", "\n"):
                if src[i] == '"':
                    i += 1
                    closed = True
                    break
                if src[i] == "\\":
                    bval, i = _read_escape(src, i + 1, '"', start_loc)
                    buf.append(bval)
                else:
                    buf.extend(src[i].encode("cp437"))
                    i += 1
            if not closed:
                raise MidwayError("E101", start_loc)
            tokens.append(Token("STR", bytes(buf), start_loc))
            continue

        if ch == "'":
            start_loc = loc_here()
            i += 1
            if i >= n or src[i] in ("\r", "\n", "'"):
                raise MidwayError("E102", start_loc)
            if src[i] == "\\":
                bval, i = _read_escape(src, i + 1, "'", start_loc)
            else:
                bval = src[i].encode("cp437")[0]
                i += 1
            if i >= n or src[i] != "'":
                raise MidwayError("E102", start_loc)
            i += 1
            tokens.append(Token("INT", bval, start_loc))
            continue

        if ch == "@":
            start_loc = loc_here()
            j = i + 1
            while j < n and _is_ident_cont(src[j]):
                j += 1
            word = src[i:j]
            if j == i + 1 or word not in _PLUS_DIRECTIVES:
                raise MidwayError("E200", start_loc, f"unknown directive {word!r}")
            i = j
            if word in ("@line", "@bigline"):
                while i < n and src[i] in (" ", "\t"):
                    i += 1
                num_start = i
                while i < n and ("0" <= src[i] <= "9" or src[i] == "_"):
                    i += 1
                if i == num_start:
                    raise MidwayError("E200", start_loc, f"{word} expects positive line number")
                new_line = _parse_number(src[num_start:i], start_loc)
                if new_line <= 0:
                    raise MidwayError("E200", start_loc, f"{word} expects positive line number")
                while i < n and src[i] in (" ", "\t"):
                    i += 1
                new_file = cur_file
                if i < n and src[i] == '"':
                    i += 1
                    fbuf = bytearray()
                    closed = False
                    while i < n and src[i] not in ("\r", "\n"):
                        if src[i] == '"':
                            i += 1
                            closed = True
                            break
                        if src[i] == "\\":
                            bval, i = _read_escape(src, i + 1, '"', start_loc)
                            fbuf.append(bval)
                        else:
                            fbuf.extend(src[i].encode("cp437"))
                            i += 1
                    if not closed:
                        raise MidwayError("E101", start_loc)
                    new_file = fbuf.decode("cp437")
                while i < n and src[i] in (" ", "\t"):
                    i += 1
                if i + 1 < n and src[i : i + 2] == "//":
                    while i < n and src[i] not in ("\r", "\n"):
                        i += 1
                if i < n and src[i] == "\r":
                    i += 2 if (i + 1 < n and src[i + 1] == "\n") else 1
                elif i < n and src[i] == "\n":
                    i += 1
                elif i < n and src[i] == ";":
                    i += 1
                elif i < n:
                    raise MidwayError("E200", start_loc, f"unexpected token after {word}")
                cur_file = new_file
                line = new_line
                line_pinned = word == "@bigline"
                tokens.append(Token("NEWLINE", "\n", start_loc))
                continue

            if word == "@fn":
                expect_fn_body = True
            tokens.append(Token("DIR", word, start_loc))
            continue

        if ch == "{" and expect_fn_body:
            brace_loc = loc_here()
            body_text, next_i, new_line = _scan_fn_body(src, i, cur_file, line)
            tokens.append(Token("FN_BODY", (body_text, brace_loc), brace_loc))
            i = next_i
            line = new_line
            expect_fn_body = False
            continue

        if "0" <= ch <= "9":
            start_loc = loc_here()
            j = i
            while j < n and _is_ident_cont(src[j]):
                j += 1
            raw = src[i:j]
            val = _parse_number(raw, start_loc)
            tokens.append(Token("INT", val, start_loc))
            i = j
            continue

        if _is_ident_start(ch):
            start_loc = loc_here()
            j = i + 1
            while j < n and _is_ident_cont(src[j]):
                j += 1
            while (
                j + 1 < n
                and src[j] == "."
                and src[j + 1] != "."
                and _is_ident_start(src[j + 1])
            ):
                j += 1
                while j < n and _is_ident_cont(src[j]):
                    j += 1
            tokens.append(Token("IDENT", src[i:j], start_loc))
            i = j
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

        raise MidwayError("E106", loc_here(), f"unexpected character {ch!r}")

    eof_loc = (
        tokens[-1].loc
        if (tokens and tokens[-1].kind == "NEWLINE")
        else SourceLoc(cur_file, line)
    )
    tokens.append(Token("EOF", None, eof_loc))
    return tokens
