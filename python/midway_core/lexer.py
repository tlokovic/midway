"""CP437 lexer for Midway Core."""

from __future__ import annotations

from dataclasses import dataclass

from .errors import MidwayError, SourceLoc

_CORE_DIRECTIVES = frozenset(
    {
        "@at",
        "@align",
        "@norvc",
        "@u8",
        "@i8",
        "@u16",
        "@i16",
        "@u32",
        "@i32",
        "@text",
        "@bits",
        "@bits_msb",
        "@incbin",
        "@fill",
        "@const",
        "@place",
        "@displace",
        "@tmpl",
        "@inst",
        "@if",
        "@elif",
        "@else",
        "@use",
        "@crc32",
        "@output",
        "@import",
        "@line",
        "@bigline",
        "@pc",
        "@assert",
    }
)

_ESCAPES = {
    "0": 0x00,
    "b": 0x08,
    "t": 0x09,
    "n": 0x0A,
    "r": 0x0D,
    "\\": 0x5C,
}

_TWO_CHAR_OPS = {
    "::": "COLONCOLON",
    "..": "DOTDOT",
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


@dataclass(frozen=True)
class Token:
    kind: str  # IDENT, DIR, INT, STR, NEWLINE, EOF, or operator kind
    value: object
    loc: SourceLoc


def _is_ident_start(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ch == "_"


def _is_ident_cont(ch: str) -> bool:
    return _is_ident_start(ch) or ("0" <= ch <= "9")


def _is_hex(ch: str) -> bool:
    return ("0" <= ch <= "9") or ("a" <= ch <= "f") or ("A" <= ch <= "F")


def _parse_number(raw: str, loc: SourceLoc) -> int:
    if raw.startswith(("0x", "0X")):
        digits = raw[2:]
        base = 16
        valid_fn = _is_hex
    elif raw.startswith(("0b", "0B")):
        digits = raw[2:]
        base = 2
        valid_fn = lambda c: c in "01"
    else:
        digits = raw
        base = 10
        valid_fn = lambda c: "0" <= c <= "9"

    if not digits or digits[0] == "_" or digits[-1] == "_" or "__" in digits:
        raise MidwayError("E105", loc, f"invalid literal {raw!r}")

    cleaned_chars: list[str] = []
    for ch in digits:
        if ch == "_":
            continue
        if not valid_fn(ch):
            raise MidwayError("E105", loc, f"invalid digit in {raw!r}")
        cleaned_chars.append(ch)

    if not cleaned_chars:
        raise MidwayError("E105", loc, f"invalid literal {raw!r}")
    return int("".join(cleaned_chars), base)


def _read_escape(src: str, pos: int, quote: str, loc: SourceLoc) -> tuple[int, int]:
    """Read escape sequence starting after '\\'. Returns (byte_val, new_pos)."""
    if pos >= len(src):
        raise MidwayError("E104", loc)
    ch = src[pos]
    if ch in _ESCAPES:
        return _ESCAPES[ch], pos + 1
    if ch == quote:
        return ord(quote), pos + 1
    if ch == "x":
        if pos + 2 >= len(src) or not (_is_hex(src[pos + 1]) and _is_hex(src[pos + 2])):
            raise MidwayError("E104", loc, "expected \\xHH")
        return int(src[pos + 1 : pos + 3], 16), pos + 3
    raise MidwayError("E104", loc, f"unknown escape '\\{ch}'")


def tokenize(data: bytes, filename: str) -> list[Token]:
    """Tokenize CP437 source bytes into a list of Tokens ending with EOF."""
    src = data.decode("cp437")
    tokens: list[Token] = []
    n = len(src)
    i = 0
    line = 1
    line_pinned = False
    cur_file = filename

    def loc_here() -> SourceLoc:
        return SourceLoc(cur_file, line)

    while i < n:
        ch = src[i]

        # Horizontal whitespace
        if ch in (" ", "\t"):
            i += 1
            continue

        # Line endings
        if ch == "\r":
            if i + 1 < n and src[i + 1] == "\n":
                i += 2
            else:
                i += 1
            tokens.append(Token("NEWLINE", "\n", SourceLoc(cur_file, line)))
            if not line_pinned:
                line += 1
            continue
        if ch == "\n":
            i += 1
            tokens.append(Token("NEWLINE", "\n", SourceLoc(cur_file, line)))
            if not line_pinned:
                line += 1
            continue

        # Line comment //
        if ch == "/" and i + 1 < n and src[i + 1] == "/":
            i += 2
            while i < n and src[i] not in ("\r", "\n"):
                i += 1
            continue

        # Block comment /* ... */ (non-nesting; multiline acts as statement terminator)
        if ch == "/" and i + 1 < n and src[i + 1] == "*":
            start_loc = loc_here()
            i += 2
            crossed_nl = False
            closed = False
            while i < n:
                if src[i] == "*" and i + 1 < n and src[i + 1] == "/":
                    i += 2
                    closed = True
                    break
                if src[i] == "\r":
                    crossed_nl = True
                    if not line_pinned:
                        line += 1
                    i += 2 if (i + 1 < n and src[i + 1] == "\n") else 1
                elif src[i] == "\n":
                    crossed_nl = True
                    if not line_pinned:
                        line += 1
                    i += 1
                else:
                    i += 1
            if not closed:
                raise MidwayError("E103", start_loc)
            if crossed_nl:
                tokens.append(Token("NEWLINE", "\n", SourceLoc(cur_file, line)))
            continue

        # String literal "..."
        if ch == '"':
            start_loc = loc_here()
            i += 1
            buf = bytearray()
            closed = False
            while i < n:
                c = src[i]
                if c in ("\r", "\n"):
                    break
                if c == '"':
                    i += 1
                    closed = True
                    break
                if c == "\\":
                    bval, i = _read_escape(src, i + 1, '"', start_loc)
                    buf.append(bval)
                else:
                    buf.extend(c.encode("cp437"))
                    i += 1
            if not closed:
                raise MidwayError("E101", start_loc)
            tokens.append(Token("STR", bytes(buf), start_loc))
            continue

        # Character literal '...'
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

        # @ directives / builtins
        if ch == "@":
            start_loc = loc_here()
            j = i + 1
            while j < n and _is_ident_cont(src[j]):
                j += 1
            word = src[i:j]
            if j == i + 1 or word not in _CORE_DIRECTIVES:
                raise MidwayError("E200", start_loc, f"unknown directive {word!r}")
            i = j
            if word in ("@line", "@bigline"):
                # Handle @line/@bigline <num> ["file"] immediately so subsequent tokens get remapped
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
                # Consume to end of @line/@bigline statement (optional comment + newline)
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

            tokens.append(Token("DIR", word, start_loc))
            continue

        # Number literal
        if "0" <= ch <= "9":
            start_loc = loc_here()
            j = i
            while j < n and (_is_ident_cont(src[j])):
                j += 1
            raw = src[i:j]
            val = _parse_number(raw, start_loc)
            tokens.append(Token("INT", val, start_loc))
            i = j
            continue

        # Identifier (including dotted RV32 mnemonics like fence.i, c.addi, lr.w.aqrl)
        if _is_ident_start(ch):
            start_loc = loc_here()
            j = i + 1
            while j < n and _is_ident_cont(src[j]):
                j += 1
            # Allow single dots followed by ident inside RV32 mnemonics (not '..')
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

        # Two-char operators
        if i + 1 < n and src[i : i + 2] in _TWO_CHAR_OPS:
            op = src[i : i + 2]
            tokens.append(Token(_TWO_CHAR_OPS[op], op, loc_here()))
            i += 2
            continue

        # One-char operators
        if ch in _ONE_CHAR_OPS:
            tokens.append(Token(_ONE_CHAR_OPS[ch], ch, loc_here()))
            i += 1
            continue

        raise MidwayError("E106", loc_here(), f"unexpected character {ch!r}")

    eof_loc = tokens[-1].loc if (tokens and tokens[-1].kind == "NEWLINE") else SourceLoc(cur_file, line)
    tokens.append(Token("EOF", None, eof_loc))
    return tokens
