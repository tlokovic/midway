"""Normative Midway error representation and errors.txt catalog loader."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

_DEFAULT_CATALOG = Path(__file__).resolve().parent.parent.parent / "errors.txt"
_CATALOG_CACHE: dict[str, str] | None = None


def load_error_catalog(path: Path | None = None) -> dict[str, str]:
    global _CATALOG_CACHE
    if path is None and _CATALOG_CACHE is not None:
        return _CATALOG_CACHE
    cat_path = path or _DEFAULT_CATALOG
    catalog: dict[str, str] = {}
    if cat_path.is_file():
        for raw in cat_path.read_text(encoding="cp437", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) == 2:
                catalog[parts[0]] = parts[1]
    if path is None:
        _CATALOG_CACHE = catalog
    return catalog


@dataclass(frozen=True)
class SourceLoc:
    file: str
    line: int


class MidwayError(Exception):
    def __init__(self, code: str, loc: SourceLoc, detail: str | None = None) -> None:
        self.code = code
        self.loc = loc
        self.detail = detail
        super().__init__(self.format())

    def format(self) -> str:
        catalog = load_error_catalog()
        base = catalog.get(self.code, "Error")
        if self.detail:
            msg = f"{base} ({self.detail})"
        else:
            msg = base
        return f"{self.loc.file}:{self.loc.line}: error [{self.code}]: {msg}"
