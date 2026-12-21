# midway

Midway (`.mw`) is a whole-program `RV32IMAC_Zifencei` assembler and embedded
systems language designed for bare-metal targets (specifically
[Oasis32](https://github.com/tlokovic/Oasis32)) while remaining clean enough
for independent implementations.

Midway is defined at two purely additive conformance levels:

- **Midway Core:** A complete `RV32IMAC_Zifencei` assembler with scoped-block
  memory layout (`@at`, `@place`, `@displace`), templates (`@tmpl`/`@inst`),
  stratified conditionals (`@if`/`@elif`/`@else`), hermetic cyclic modules
  (`@import`, `@use`), compile-time expressions (`@const`), `@crc32`, and
  format-agnostic `@output`.
- **Midway Plus:** A purely additive superset of Midway Core adding static
  types (`@type`, `@struct`), typed static storage (`@static`), typed `@const`,
  and an embedded structured function language (`@fn`, `@asm_fn`) that always
  lowers to Midway Core without running any layout passes.

## Specification (`helpfiles/`)

Portable language documentation lives in plain-text, pure 7-bit ASCII,
80-column helpfiles formatted for direct use on Oasis32 (`help <topic>`):

- [`helpfiles/midway.txt`](helpfiles/midway.txt) — Overview, conformance levels, and topic index
- [`helpfiles/midway-core.txt`](helpfiles/midway-core.txt) — Midway Core assembler & layout specification
- [`helpfiles/midway-plus.txt`](helpfiles/midway-plus.txt) — Midway Plus types & embedded functions specification
- [`helpfiles/midway-errors.txt`](helpfiles/midway-errors.txt) — Normative error codes (`E101–E812`) and diagnostic rules

Oasis32-specific documentation lives in [`oasis32/helpfiles/`](oasis32/helpfiles/):

- [`oasis32/helpfiles/midway-oasis32.txt`](oasis32/helpfiles/midway-oasis32.txt) — Oasis32 CLI (`mwa`, `mwc`), `/lib/midway/errors.txt`, and TPA/OAFS limits

## Repository Layout

- `helpfiles/` — Portable Midway language specification (7-bit ASCII, `<= 80` cols)
- `docs/` — Non-normative implementation architecture notes and guides (`docs/Architecture.md`, `docs/DesignRationale.md`, `docs/GasToMidway.md`)
- `errors.txt` — Shared non-normative error message catalog (`E1xx–E8xx`), installed at `/lib/midway/errors.txt` on Oasis32
- `tests/` — Shared data-driven `.mwtest` conformance test suites (`tests/README.txt` defines the format)
- `python/` — Reference Python implementation (Midway Core + Midway Plus), `gas`-backed ISA vector generator, and `.mwtest` test driver
- `oasis32/` — Native Oasis32 implementation (written in Midway once bootstrapped), design notes (`oasis32/README.md`), and Oasis32 helpfiles (`oasis32/helpfiles/`)
- `TASKS.md` — In-flight implementation roadmap and task tracking

## Running Tests

*(Once the Python test runner is implemented in Stage 1:)*

```sh
python python/mw_test.py
```
