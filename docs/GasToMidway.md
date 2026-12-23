# Midway Core for `gas`/`ld` RISC-V Programmers

A compact Rosetta Stone for translating GNU `gas`/`ld` RV32IMAC muscle memory
into Midway Core (`.mw`). For full normative rules, see
[`../helpfiles/midway-core.txt`](../helpfiles/midway-core.txt).

## 1. Quick Translation Table

| `gas` / `ld` / C Preprocessor | Midway Core (`.mw`) | Notes |
| :--- | :--- | :--- |
| `# comment` | `// comment` or `/* ... */` | `#` is **not** a comment (causes `E106`). |
| `#include "foo.h"` | `foo @import "foo.mw"` | Hermetic namespace; access via `foo::SYM`. Cyclic `@import` is allowed. |
| `#define X 42` / `.equ X, 42` | `@const X = 42` | Signed 64-bit compile-time arithmetic; forward refs allowed. |
| `.byte` / `.half` / `.word` | `@u8`/`@i8`, `@u16`/`@i16`, `@u32`/`@i32` | Little-endian, range-checked (`E609`). |
| `.ascii "hi"` | `@text "hi"` | Raw CP437 bytes, **no** automatic NUL. |
| `.asciz "hi"` / `.string "hi"` | `@text "hi\0"` | **Always** write explicit `\0` for C-strings! |
| `.space N` / `.zero N` | `@fill N, 0` | `N` must be a layout-time expression (`E601`). |
| `.balign N` | `@align N` | `N` must be a power of 2 (`E407`); zero-pads (`0x00`, not `nop`). |
| `.option norvc` ... `.option rvc` | `@norvc { ... }` | Restores enclosing RVC mode at `}`; does **not** create a lexical scope. |
| `.section .text.foo` + `.global foo` | `code @at ? { foo: ... }` + `@use code::foo` | Library defines pending `@at ?` code; caller places it via `@place`. |
| `.Llocal:` (file-local label) | `local:` inside `{ ... }` or scope | Scopes hide inner labels naturally; no `.L` prefix needed. |
| `.macro m a, b` (`\a`, `\b`) | `@tmpl m(a, b) { ... }` | Invoke with `@inst m(x, y)`. Args: ints, strings, scopes, or registers. |
| `.if COND` / `.elseif` / `.else` | `@if COND { ... } @elif ... @else { ... }` | `COND` must be a pure constant (`E502`); no static decls inside (`E501`). |
| Linker script `MEMORY` / `SECTIONS` | `app @at 0x2001_0000 { @place ... }` | Explicit half-open `@at start..end` bounds & automatic overflow checks. |
| `AT(...)` load vs. VMA (`LMA != VMA`) | `d @displace target` | `target::sym` = logical VMA; `d::sym` = staged/physical address. |
| `.bss` / VRAM symbols (`NOLOAD`) | `vram @at 0x2007_2000..0x2008_0000 { ... }` | Any resolved scope not in `@output` emits zero bytes. |
| `objcopy -Obinary` + `patch_crc.py` | `@crc32 body` + `@output "out.bin" img` | IEEE 802.3 CRC-32 and binary emission are built into the language. |

## 2. Top `gas` Muscle-Memory Traps

1. **Forgetting `\0` on `@text`:** `@text "Usage: cls\n"` emits 11 bytes with no NUL terminator. Always write `@text "Usage: cls\n\0"` for BIOS/DOS C-string syscalls.
2. **Short RV32 mnemonics & registers are reserved words:** You cannot name a scope, label, `@const`, `@tmpl` param, or `@import` alias after any RV32 register (`a0`..`t6`, `sp`, `ra`, `zero`), CSR (`mstatus`, `meinext`), or mnemonic (`sub`, `sh`, `div`, `rem`, `or`, `and`, `add`, `j`, `mv`) — doing so triggers `E200`.
3. **No silent RV32C auto-compression:** Writing `addi sp, sp, -16` or `ret` emits 32-bit instructions in Core v1. Write explicit `c.addi16sp sp, -16` / `c.jr ra` when 16-bit encoding is desired.
4. **No silent branch relaxation:** Out-of-range branches (`> ±4 KB`) or `c.j`/`c.beqz` are compile-time errors (`E608`), not silently rewritten.
5. **No `.global` / `.type` / `.size` / `.section`:** Omit ELF directives completely. Expose module symbols via `@use code::sym` (or `@use code::*`) and place code with `@place mod::code`.
6. **Scopes are not integers:** Never write `@u32 my_scope` (`E304`). Use `my_scope::start`, `my_scope::end`, or `my_scope::size`.
7. **Unaligned instruction PC is fatal (`E606`):** After odd-length `@text` or `@u8` data, insert `@align 2` (or `@align 4`) before the next instruction.
8. **Static declarations cannot live inside `@if` or `@tmpl` (`E501`):** For conditional constants, use ternary `@const X = COND ? A : B`.
9. **Parenthesized memory offsets:** Midway supports arbitrary expressions in memory operands, e.g. `lw t0, (BASE + 4)(s0)`, and bare `(rs1)` for RV32A atomics (`lr.w t0, (s0)`).

## 3. Canonical Unified `memmap` Layout Pattern (Replacing Linker Scripts)

Instead of separate `.ld.S` sections and manual `*_BASE`/`*_END` constants,
lay out a program's entire RAM window inside one virtual `memmap` scope and
`@displace` only its loaded `app` sub-scope into `@output`:

```midway
memmap @at dos::memmap::tpa::start..dos::memmap::tpa::end {
    app {
        @place main
        // ...other code/rodata scopes...
        @align 4
    }
    bss @align 4 {              // optional; omit if zero BSS
        @place my_bss
        @align 4
    }
    stack @at ..dos::memmap::tpa::end {}
}
@assert memmap::stack::size >= 16 * 1024, "Need >= 16 KB stack"

exe @at 0 {
    @inst oaex::exe_file(memmap::app, main::entry)
}
@output "mw_tool.oasis32-exe" exe
```

- Programs with a dynamic heap insert `heap @at ..(dos::memmap::tpa::end - STACK_BUDGET) @align 4 {}` before `stack` and initialize `stk::set_bounds(memmap::stack::start, memmap::stack::end)` / `heap::init(memmap::heap::start, memmap::heap::end)`.
- Prefer scope properties (`dos::memmap::tpa::start`/`::end`/`::size`) over hardcoded addresses, and use `@assert`s to enforce headroom and alignment invariants.

## 4. Useful CLI Flags (`python/mw_core.py`)

- `-I <dir>` — add `@import` search directory (repeatable; Oasis32 CMake passes `include/midway` and `lib`).
- `--out-dir <dir>` — redirect relative `@output` files.
- `--emit-expanded` — print valid, `@if`-free, `@tmpl`-free expanded Midway Core source to stdout for debugging templates/conditionals.
