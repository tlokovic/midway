# Midway Reference Compilation Strategy (Non-Normative)

The authoritative Midway language specification lives in `../helpfiles/`
(`midway-core.txt`, `midway-plus.txt`, and `midway-errors.txt`) and defines
language semantics independent of compiler internals.

Because Midway Plus obeys the **Normative Lowerability Invariant** (every valid
Midway Plus program can be type-checked and lowered to Midway Core without
running any layout passes), the reference compiler is structured as a clean
**two-stage streaming pipeline** (`Midway Plus -> .core.mw -> Midway Core ->
binary`). This allows each stage to fit comfortably inside Oasis32's 392 KB TPA
without holding full source text or a whole-program AST in RAM.

## Stage A — Midway Plus Front-End (Lowers `.mw` -> `.core.mw`)

* **Pass P0 (Static Index & Elaboration):** Walks the `@import` module graph
  once (deduplicated by normalized file path; cyclic `@import`s terminate via a
  visited-files set), indexing Stratum-1 static declarations (`@const`, `@tmpl`,
  `@use`, static scopes), evaluating pure `@const`s, and elaborating
  `@if`/`@elif`/`@else` and `@inst`. Optionally dumps valid, `@if`-free,
  `@tmpl`-free Midway source via `--emit-expanded` (with `@line` tags and
  qualified module paths for debugging). Harvests `@type` aliases, `@struct`
  layouts, `@static` types, and `@fn`/`@asm_fn` signatures while skipping `@fn`
  bodies.
* **Pass P1 (Type-Check & Lower):** Streams the elaborated program, emitting
  `@line` tags for diagnostics, passing Midway Core constructs through verbatim,
  and lowering `@static`, `@asm_fn`, `@fn`, typed `@const`, and
  `@sizeof`/`@alignof` into pure Midway Core (`.core.mw`, inspectable via
  `--emit-core`).

## Stage B — Midway Core Back-End (Assembles `.core.mw` -> `@output`)

* **Pass C0 (Static Index & Elaboration):** Walks the `@import` module graph
  once (visited-files set), indexing Stratum-1 static declarations
  (`(file_id, file_offset)` of scopes and `@tmpl`s, `@use` aliases, pure
  `@const`s) and supporting `--emit-expanded` for standalone Midway Core
  programs containing `@if`/`@inst`.
* **Pass C1 (Layout & Sizing):** Lays out `anchored` scopes (and `@at ?` scopes
  reached transitively via `@place`, seeking/re-streaming their source inline),
  resolving `@at`/`@align`, `@place`/`@displace`/`@inst`, layout-time
  expressions, `@crc32` 4-byte reservations, and instruction byte sizes.
  Unresolved `@at ?` scopes are skipped. Initial Stage 1 bring-up uses a fixed
  2-instruction width (`lui` + `addi`) for forward/non-layout-time `li`
  immediates; later, Pass C1 can add monotonic shrinking (start pessimistic,
  only shrink to a fixed point) identically across Python and Oasis32 so
  self-hosting remains bit-for-bit identical.
* **Pass C2 (Emission & Patching):** Emits final bytes for every `@output`
  target, resolves all final expressions (reporting `[E305]` on any reference
  from a resolved scope into an unresolved scope), writes 4 placeholder zero
  bytes for each `@crc32` while feeding tracked scope bytes into running 4-byte
  CRC accumulators, and seeks back to patch each `@crc32` placeholder at the
  end of emission.
