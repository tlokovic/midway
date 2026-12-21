# Midway (`.mw`) — Motivation, Design Rationale & Planning

**Role:** A whole-program `RV32IMAC_Zifencei` assembler with an embedded, statically typed, Rust-flavored function language. Midway combines the explicit memory-layout control and raw instruction expression of an assembler with structured functions, static types/structs, and automated stack/ABI management—running natively under Oasis32 DOS as well as on the host.

**Authoritative Language Specification:** [`../helpfiles/`](../helpfiles/) (`midway.txt`, `midway-core.txt`, `midway-plus.txt`, `midway-errors.txt`). This document captures motivation, design rationale, Oasis32 stack fit, TPA/OAFS resource sizing, and development/bootstrapping plans without duplicating the formal rules. For the two-stage streaming pipeline overview, see [`Architecture.md`](Architecture.md).

Midway is planned as **one unified language and tool**, delivered in two conformance stages:
* **Stage 1 — Midway Core:** Complete `RV32IMAC_Zifencei` assembler, scoped-block memory layout (`@at`/`@place`/`@displace`), `@tmpl`/`@inst`, `@if`/`@elif`/`@else`, `@use`, `@const`, `@crc32`, `@output`, and hermetic `@import`.
* **Stage 2 — Midway Plus:** Purely additive superset adding `@fn`, `@asm_fn`, `@struct`, `@type`, `@static`, and typed `@const` integrated directly into the same outer syntax, scope stack, and symbol table.

---

## 1. Motivation, Goal & Long-Term Trajectory

Oasis32's BIOS, DOS, utilities, and `itty` were all written in raw RISC-V assembly cross-assembled from a host (`gas`/`ld`). While `itty` provides a high-level, garbage-collected language on Oasis32, systems and performance-sensitive software still need direct control over Oasis32's flat memory map, BIOS/DOS ABIs, and binary layout—without the tedium and error-proneness of hand-managing stack frames, register spills, and branch labels.

* **No ELF, no `.o` files, no linker, no `malloc`:** The entry `.mw` file (plus `@import`ed modules) describes the complete memory map and output artifacts directly.
* **One mental model:** Keeping the assembler and structured function language unified eliminates syntax drift, `extern` signature duplication, and separate linker/layout files.
* **Long-term host-toolchain independence:** Once host Midway Core is operational, CMake integration allows gradually porting Oasis32's existing `gas`/`ld` codebase (BIOS, DOS, libraries, tests, tools, `itty`) to `.mw`—reducing external host build dependencies toward just CMake/Ninja and Python (paired with a tiny host UF2 packager for RP2350 BIOS flashing).

---

## 2. Key Design Rationale

* **Scoped layout instead of linker scripts:** Separating three static scope layout types—`namespace` (no layout), `anchored` (`@at <range>`), and `pending` (`@at ?`)—lets library modules expose clean public symbol names (`@use`) without coupling callers to final memory placement, while a single layout file decides where everything lives (`@place`) and how resolved scopes are packaged (`@displace`, `@output`).
* **In-language binary packaging (except `.uf2`):** DOS executables (`"OAEX"`), boot images (`"OA32"`), multi-segment formats, and raw Flash images are expressed in-language via `@tmpl`/`@inst`, `@displace`, `@crc32`, and virtual unemitted scopes rather than hardcoded format enums. RP2350 `.uf2` packaging stays outside Midway (handled on the host by a ~30-line `bin2uf2.py` or `picotool`), because UF2 interleaves headers/trailers around every 256-byte slice and is only ever needed on the host for USB BOOTSEL flashing (`rp2350-datasheet.pdf §5.5.2–§5.5.3, pp. 365–366, Table 469`).
* **Clean outer/inner syntax boundary:** Using `@` exclusively on outer directives/builtins keeps assembly mnemonics, register names, and labels clash-free, while keeping `@fn` bodies free of `@` sigils so structured code reads cleanly.
* **Single-register runtime values:** Restricting runtime expression values to 32-bit registers (pointer-only struct ABI, no `i64`/`f32`/`f64` in v1) keeps code generation compact and predictable on RV32.
* **`@asm_fn` over inline `asm()` and `volatile`:** Prohibiting inline `asm()` inside `@fn` avoids fragile coupling with stack frames and register allocation. Instead, raw assembly lives outside `@fn` or inside typed `@asm_fn` blocks—which also cover BIOS/DOS `ecall` wrappers (3 instructions for single-return syscalls, out-pointer structs for multi-return BIOS calls) and MMIO/`volatile` helpers (`read_u32`/`write_u32` as opaque side-effecting calls that remain safe under future optimization with zero type-system complexity).
* **Intermingled & tail-pool static data:** Because Oasis32 SRAM is flat and unprotected (no MMU or W^X), static data can sit right next to `@fn`s or in a function's post-`ret` tail pool with zero jump-over overhead. In Flash builds (BIOS at `0x1000_0000`), only read-only data lives alongside code; mutable state lives in virtual RAM scopes (USB DPRAM or Scratchpad Banks 8/9).
* **No stack unwinding / exceptions:** Programs use explicit return codes, plus a future `DOS_SYS_EXIT(code)` syscall for clean fatal aborts from deeply nested callers (such as recursive-descent parsers).

---

## 3. Expressiveness & Fit Across the Oasis32 Stack

| Oasis32 Layer | `@fn` Coverage | What Lives in Raw Assembly / `@asm_fn` | Practical Constraints |
| :--- | :--- | :--- | :--- |
| **DOS Utilities, Libraries, `itty`** | **~100%** | Thin `@asm_fn` `ecall` wrappers in `bios.mw` / `dos.mw`. | Runs in 392 KB TPA; initial 2×–3× codegen size vs. hand-tuned asm is comfortable. VM dispatch loops rewrite computed-goto as `match` or function-pointer tables. |
| **Oasis32 DOS (`disks/dos/`)** | **~98%** | Stack-switching `dos_exe_invoke` shim, `fence.i`, VRAM boot trampoline entry/exit (`sp` switch + jump). (`dos_ecall_handler` fits ILP32 naturally since `a7` is the 8th arg register.) | Resident DOS must fit in its **64 KB** budget (`0x2000_0000–0x2000_FFFF`), so codegen compactness matters more here than in user tools. |
| **Oasis32 BIOS (`internal/bios/`)** | **~95%** | Reset `_start` (no valid `sp`), vectored `mtvec` table (`@norvc` uncompressed 4-byte `j` entries), IRQ & `ecall` trap wrappers (`mscratch` swap, 16-GPR save/restore, `mret`), CSR/hint helpers, and potentially Core 1's hot scanline loop. | Core 1's HSTX scanline compositor has a hard **31.75 µs (~4,000 cycle)** budget; unoptimized codegen may not meet timing there. Uses virtual RAM scopes for USB DPRAM and Scratchpad Banks 8/9. |

---

## 4. On-Machine Resource, I/O & Diagnostic Constraints

* **392 KB TPA budget (`0x2001_0000–0x2007_1FFF`) & two-stage pipeline:**
  * **Primary compilation architecture (`mwc` -> `.core.mw` -> Core assembler):** Because Midway Plus is normatively lowerable to Midway Core without running any layout passes, both the Python and native Oasis32 implementations lower Midway Plus into an intermediate Midway Core file (tagged with `@line` directives for accurate diagnostics) and hand it to the standalone Midway Core assembler (chained via `/tmp/cmdqueue` on Oasis32).
  * Each stage gets the **full 392 KB TPA** (~25–45 KB for Midway Core, ~55–70 KB for the Plus front-end, leaving ~320+ KB free for symbol/type tables and I/O buffers in each stage), `--emit-core` is free (keep the lowered `.core.mw` file), and Python/Oasis32 stages can be cross-verified against each other.
* **Streaming inputs larger than RAM (`OAFS`):** Source files may exceed 392 KB, so Midway streams files across passes rather than holding source text or a whole-program AST in RAM (see [`Architecture.md`](Architecture.md)).
  * *`OAFS` streaming fit:* `OAFS` v1's doubly-linked blocks embed `next_lba` in every 512 B sector (496 B payload), so sequential multi-pass streaming incurs zero separate table lookups. At 12.60 MHz SPI0 (~0.5–0.7 ms/sector, ~700–950 KB/s), streaming 256 KB takes ~0.3 s and 1 MB (~30k lines) takes ~1.2–1.5 s per pass.
* **Buffered I/O (`lib/bufio`) & `oafs_disk` invariant:** Because `oafs_file_read`/`oafs_file_write` are write-through over a single 512 B `sector_buf` per `oafs_disk`, Midway should use `lib/bufio` with 1–4 KB RAM buffers per open stream, and always share **one `oafs_disk`** per writable volume across multiple `oafs_file` streams so cached superblocks never diverge on allocation.
* **Inspectability & diagnostics:** Report file name, line number (honoring `@line` tags), and normative error codes (`E1xx–E8xx`; see [`../helpfiles/midway-errors.txt`](../helpfiles/midway-errors.txt) and [`../errors.txt`](../errors.txt)). On Oasis32, human-readable error message text lives in a sidecar file (`/lib/midway/errors.txt`) read only on error so it consumes zero resident TPA RAM (falling back to printing just the code if absent). Support `--emit-expanded` (dumping `@if`-free, `@tmpl`-free post-elaboration Midway source) and `--emit-core` (dumping lowered `.core.mw` assembly for on-machine inspection in `ed`).

---

## 5. Development, Verification & Bootstrapping Strategy

Following the spec-first discipline proven on `itty`, augmented with an independent ISA oracle and a self-hosting bootstrap path:

1. **Spec first**, then **data-driven compliance tests** (Midway Core: `.mw` assembly snippets -> expected hex bytes + negative `(error_code, line_number)` cases; Midway Plus: `.mw` programs -> run binary -> expected output/exit code + negative `(error_code, line_number)` cases). Asserting normative `(error_code, line_number)` rather than English message prose keeps tests decoupled from wording while preventing false passes from wrong-reason failures.
2. **Python reference implementation (host):** Built for Midway Core first (~600–1,000 lines), then extended to Midway Plus (`@fn`/`@struct`/`@type`/`@static`).
   * **GNU `gas` as ISA oracle (Midway Core):** Verify RV32IMAC instruction encodings, scrambled `RV32C` bit-fields, `lui`/`auipc` + `addi` `+0x800` rounding, and branch/jump ranges bit-for-bit against host `riscv32-unknown-elf-as` so spec-reading bugs cannot propagate into both implementations.
   * **Host cross-compiler & self-hosting bootstrap:** The Python Midway implementation is immediately a working host-side cross-assembler and cross-compiler for Oasis32. Once Midway Core & Midway Plus stabilize in Python, **the native Oasis32 Midway compiler can be written in Midway itself**, cross-compiled on the host with Python Midway, deployed as an `"OAEX"` on Oasis32, and then self-hosted (compiling itself on Oasis32).
3. **Pure-module unit testing:** Decompose pure components (lexer, expression evaluator, symbol table, RV32 encoders, CRC-32) for fast RAM-only unit tests (`disks/test_suite`) alongside end-to-end compliance tests.

---

## 6. Implementation Notes & Optional Future Extensions

* **`RV32C` & pseudo-instruction relaxation:** Initial Stage 1 bring-up starts with fixed pessimistic 2-instruction width (`lui` + `addi`) on forward `li` references, and can enable monotonic shrinking (start pessimistic, only shrink to a fixed point) later across both Python and Oasis32 without changing the language specification.
* **Codegen optimization trajectory (target ~1.05×–1.20× hand-written `RV32IMAC` size for DOS's 64 KB budget):** Implementation may start with a simpler stack-oriented evaluator in v1 and layer in these compact, TPA-friendly optimizations (~500–600 LOC total, no SSA/IR required):
  1. **Register-pinned locals & `t0–t6` expression stack (~45–55% savings):** Pin non-address-taken scalar `let`s and params directly in registers (`a0–a7`/`t0–t6` for leaf `@fn`s -> zero stack frame; `s0–s11` for non-leaf `@fn`s), spilling to stack slots only for `&x`, structs/arrays, or register overflow.
  2. **Direct `RV32C` (`c.*`) emission from `@fn` codegen (~25–30% savings):** Emit explicit 16-bit `c.mv`, `c.li`, `c.addi`, `c.lwsp`, `c.swsp`, `c.lw`/`c.sw`, `c.beqz`/`c.bnez`, `c.j`, `c.jr` whenever operands fit (respecting enclosing `@norvc`), prioritizing `s0–s1` and `a0–a5` (`x8–x15` prime registers) when pinning locals.
  3. **Immediate, offset, compare-branch & narrow-store folding (~15–20% savings):** Fold `x + imm` -> `addi`, `p.field`/`p[const]` -> `lw rd, off(rs1)`, `if a < b` -> single `bge`, and omit redundant `u8`/`u16` masking immediately before `sb`/`sh`.
  4. **Shared save/restore prologue stubs (`-msave-restore` style, ~10–15% savings):** Replace per-function `sw`/`lw` prologue/epilogue chains in non-leaf functions with `call __mw_save_N` / `tail __mw_restore_N` against a ~120-byte shared runtime stub.
  5. **Cross-function string deduplication & 2-instruction peephole (~5–10% savings):** Pool identical string literals across functions and run a tiny local peephole pass on lowered code (drop redundant `mv`, jump-to-next-line, reload-after-store). *(Optional DOS-specific follow-up: `gp`-relative addressing for a unified resident `DosState` struct turns 8-byte `auipc + addi` global accesses into 4-byte `lw rd, off(gp)`.)*
* **`OAFS` in-place `@crc32` patching:** If `OAFS` needs a helper for seeking back and overwriting 4 bytes in place at `@crc32` fixup offsets (or temp buffering), we will add it at implementation time.
* **Future `@incbin`:** Binary inclusion for splicing raw assets (fonts, bitmaps) directly into the output stream.
* **Future `@constfn`:** Pure compile/assembly-time functions (e.g., `@constfn align_up(x, n) -> (x + n - 1) & ~(n - 1)`) callable from both outer expressions and `@fn` bodies (with compile-time arguments). Open design point: untyped vs. optionally typed vs. strictly typed parameters/returns.
