"""Resolved canonical Midway Plus type representation and natural C layout."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from midway_core.errors import SourceLoc

PRIM_INFO: dict[str, tuple[int, int, bool]] = {
    # name -> (size, align, is_signed)
    "u8": (1, 1, False),
    "i8": (1, 1, True),
    "u16": (2, 2, False),
    "i16": (2, 2, True),
    "u32": (4, 4, False),
    "i32": (4, 4, True),
    "bool": (1, 1, False),
    "void": (0, 1, False),
}

INT_PRIMS = frozenset({"u8", "i8", "u16", "i16", "u32", "i32"})
UNSIGNED_PRIMS = frozenset({"u8", "u16", "u32"})
SIGNED_PRIMS = frozenset({"i8", "i16", "i32"})


class MType:
    """Base class for resolved canonical Midway Plus types."""

    size: int
    align: int


@dataclass(frozen=True)
class TPrim(MType):
    name: str  # u8, i8, u16, i16, u32, i32, bool, void

    @property
    def size(self) -> int:
        return PRIM_INFO[self.name][0]

    @property
    def align(self) -> int:
        return PRIM_INFO[self.name][1]

    @property
    def is_int(self) -> bool:
        return self.name in INT_PRIMS

    @property
    def is_signed(self) -> bool:
        return PRIM_INFO[self.name][2]

    @property
    def is_unsigned(self) -> bool:
        return self.name in UNSIGNED_PRIMS

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class TPtr(MType):
    inner: MType

    @property
    def size(self) -> int:
        return 4

    @property
    def align(self) -> int:
        return 4

    def __str__(self) -> str:
        return f"*{self.inner}"


@dataclass(frozen=True)
class TArray(MType):
    elem: MType
    length: int

    @property
    def size(self) -> int:
        return self.elem.size * self.length

    @property
    def align(self) -> int:
        return self.elem.align

    def __str__(self) -> str:
        return f"[{self.elem}; {self.length}]"


@dataclass(frozen=True)
class TFn(MType):
    params: tuple[MType, ...]
    ret: MType | None  # None = void

    @property
    def size(self) -> int:
        return 4

    @property
    def align(self) -> int:
        return 4

    def __str__(self) -> str:
        ps = ", ".join(str(p) for p in self.params)
        if self.ret is None:
            return f"fn({ps})"
        return f"fn({ps}) -> {self.ret}"


@dataclass
class ResolvedField:
    name: str
    ty: MType
    offset: int
    default_expr: Any = None  # Expr | None
    default_env: Any = None   # LexicalEnv | None
    loc: SourceLoc | None = None


@dataclass(eq=False)
class TStruct(MType):
    """Nominal struct type (identity equality, natural C layout)."""

    name: str
    loc: SourceLoc
    fields: list[ResolvedField] = field(default_factory=list)
    field_map: dict[str, ResolvedField] = field(default_factory=dict)
    size: int = 0
    align: int = 1
    layout_done: bool = False

    def __str__(self) -> str:
        return self.name


def align_up(value: int, align: int) -> int:
    if align <= 1:
        return value
    return (value + align - 1) & ~(align - 1)


def int_range(ty: TPrim) -> tuple[int, int]:
    if ty.name == "u8":
        return 0, 0xFF
    if ty.name == "i8":
        return -128, 127
    if ty.name == "u16":
        return 0, 0xFFFF
    if ty.name == "i16":
        return -32768, 32767
    if ty.name == "u32":
        return 0, 0xFFFFFFFF
    if ty.name == "i32":
        return -0x80000000, 0x7FFFFFFF
    raise ValueError(f"not an integer type: {ty}")


def is_void_ptr(ty: MType) -> bool:
    return isinstance(ty, TPtr) and isinstance(ty.inner, TPrim) and ty.inner.name == "void"


def is_assignable(actual: MType, expected: MType) -> bool:
    """Return True if `actual` implicitly converts to `expected` (exact match or `*T -> *void`)."""
    if actual == expected:
        return True
    return isinstance(actual, TPtr) and is_void_ptr(expected)


def is_ptr_eq_compatible(lty: MType, rty: MType) -> bool:
    """Return True if two pointer/fn-pointer types are valid operands for `==` or `!=`."""
    if lty == rty:
        return True
    if isinstance(lty, TPtr) and isinstance(rty, TPtr):
        return is_void_ptr(lty) or is_void_ptr(rty)
    return False
