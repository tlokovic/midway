# midway

Midway (`.mw`) is a **"medium-level language"** — a whole-program
`RV32IMAC_Zifencei` assembler and embedded systems language featuring **lexical
scoping**, **hermetic modules and templates**, and a high-level statically typed
function syntax. It is designed for bare-metal targets (specifically
[Oasis32](https://github.com/tlokovic/Oasis32)) while remaining clean enough
for independent implementations.

- **Like an assembler**, Midway gives you direct, deterministic control over
  memory layout, alignment, binary packaging, and raw RISC-V instructions. It
  provides no runtime memory abstraction such as garbage collection or
  `malloc`: you decide where everything lives in RAM, ROM, and output files,
  and you manage memory directly.
- **Like a high-level language**, Midway lets you write structured functions
  with static types, structs, local variables, control flow, and automated
  stack/register management — right alongside raw assembly, with no external
  linker scripts or `.o` object files.

Midway is defined at two purely additive conformance levels:

- **Midway Core:** A complete `RV32IMAC_Zifencei` assembler with scoped-block
  memory layout (`@at`, `@place`, `@displace`), templates (`@tmpl`/`@inst`),
  stratified conditionals (`@if`/`@elif`/`@else`), hermetic cyclic modules
  (`@import`, `@use`), compile-time expressions (`@const`, `@assert`), visual
  bitmaps (`@bits`), binary assets (`@incbin`), `@crc32`, and format-agnostic
  `@output`.
- **Midway Plus:** A purely additive superset of Midway Core adding static
  types (`@type`, `@struct`), typed static storage (`@static`), typed `@const`,
  and an embedded structured function language (`@fn`, `@asm_fn`) that always
  lowers to Midway Core without running any layout passes.

## A Taste of Midway

Below is a complete, self-contained bare-metal executable — no linker script,
no header generator, and no external build glue:

```text
// Import another .mw file into its own isolated namespace (no global symbol
// pollution; cyclic imports are allowed), and pull one constant into scope.
bios @import "bios.mw"
@use bios::SYS_TEXT_PUTS

// Function-pointer type alias and a C-aligned struct with default field values.
@type PutcFn = fn(u8) -> i32

@struct Sprite {
    x: u16 = 0,
    y: u16 = 0,
    flags: u8 = 1,
}

// Describe a hardware memory region (VRAM) with typed variables. Because
// `vram` is never written to an @output file, it emits 0 bytes to disk while
// still giving @fn code typed access to the real hardware addresses.
vram @at 0x2007_2000..0x2008_0000 {
    @static framebuf: [u8; 38400]
    @static text_buf: [u8; 4800]
}

// A relocatable region (@at ?) that must be @place'd at a concrete address to
// be included in the build (anything left unplaced is automatically omitted).
// Raw assembly, structured functions, bitmaps, and binary assets all live
// together in the same lexical scope.
game @at ? {
    @static player: Sprite = Sprite { x: 160, y: 120, .. }

    // Raw RISC-V assembly with a typed signature (no compiler prologue or
    // epilogue; internal labels stay private to this function).
    @asm_fn puts(s: *u8) -> i32 {
        li a7, SYS_TEXT_PUTS
        ecall
        ret
    }

    // Structured function: static types, local variables, and automatic
    // stack/register management (no '@' sigils inside function bodies).
    @fn draw_banner(s: *Sprite) -> i32 {
        puts("Hello from Midway!\n");
        let col: u32 = zext(u32, s.x) >> 3;
        vram::text_buf[col] = '!';
        return 0;
    }

    @fn entry() -> i32 {
        return draw_banner(&player);
    }

    // Inline 1-bpp visual bitmap (LSB-left) and raw external binary asset.
    @align 4
    cursor_icon:
        @bits "#......."
        @bits "##......"
        @bits "###....."
        @bits "####...."
    splash_art:
        @incbin "assets/splash.bin"
}

// Place the relocatable `game` region at its real RAM load address, and
// assert at compile time that it fits within our 64 KB budget.
ram_image @at 0x2001_0000 {
    @place game
}
@assert ram_image::size <= 65536, "program exceeds 64 KB budget"

// Define an executable file format right in the language (no linker script or
// external header tool). Templates are lexically scoped and hermetic.
// @displace writes `img`'s bytes here at file offset 32 while keeping all of
// its internal code and pointers linked for their real 0x2001_0000 RAM addresses.
@tmpl exe_package(img, entry_pt) {
    @text "OAEX"                // 4-byte file magic
    @u32 img::start             // RAM load address (0x2001_0000)
    @u32 entry_pt               // entry point address (game::entry)
    @u32 img::size              // payload byte length
    @crc32 body                 // IEEE CRC-32 back-patched over `body`
    @fill 12, 0                 // reserved header padding
    body @displace img          // emit `img` bytes here (file offset 32)
}

// Instantiate the header + payload at file offset 0 and write it to disk.
exe_file @at 0 {
    @inst exe_package(ram_image, game::entry)
}

@output "demo.exe" exe_file
```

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
- `python/` — Reference Python implementation (`mw_core.py`, `mw_plus.py`), headless `RV32IMC` test runner (`rv32_sim.py`), `gas`-backed ISA vector generator, and `.mwtest` test driver
- `oasis32/` — Native Oasis32 implementation (written in Midway once bootstrapped), design notes (`oasis32/README.md`), and Oasis32 helpfiles (`oasis32/helpfiles/`)
- `TASKS.md` — In-flight implementation roadmap and task tracking

## Running Tests

```sh
python python/mw_test.py
python python/mw_test.py --self-test
```
