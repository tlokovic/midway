# midway

Midway (`.mw`) is a **"medium-level language"** — a whole-program
`RV32IMAC_Zifencei` assembler and embedded systems language designed for
bare-metal targets (specifically [Oasis32](https://github.com/tlokovic/Oasis32))
while remaining clean enough for independent implementations.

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

Below is a complete, self-contained bare-metal executable (no linker script, no
header generator, no external build glue):

```text
// Import another .mw module as a hermetic namespace (cyclic imports allowed)
bios @import "bios.mw"
@use bios::SYS_TEXT_PUTS

// Static types and natural-C-aligned structs (with compile-time defaults)
@type PutcFn = fn(u8) -> i32

@struct Sprite {
    x: u16 = 0,
    y: u16 = 0,
    flags: u8 = 1,
}

// Virtual memory map: omitted from @output, so it emits 0 bytes to disk
// while giving typed @fn code direct, checked access to hardware VRAM.
vram @at 0x2007_2000..0x2008_0000 {
    @static framebuf: [u8; 38400]
    @static text_buf: [u8; 4800]
}

// A pending (@at ?) scope: unplaced @at ? code is automatically omitted.
// Mix raw typed assembly (@asm_fn), structured functions (@fn), visual
// bitmaps (@bits), and external binary assets (@incbin) in the same program.
game @at ? {
    @static player: Sprite = Sprite { x: 160, y: 120, .. }

    // Raw RV32 assembly with a Midway Plus type signature (zero prologue/epilogue)
    @asm_fn puts(s: *u8) -> i32 {
        li a7, SYS_TEXT_PUTS
        ecall
        ret
    }

    // Structured function: static types, locals, automated stack/register ABI,
    // and zero '@' sigils inside the body.
    @fn draw_banner(s: *Sprite) -> i32 {
        puts("Hello from Midway!\n");
        let col: u32 = zext(u32, s.x) >> 3;
        vram::text_buf[col] = '!';
        return 0;
    }

    @fn entry() -> i32 {
        return draw_banner(&player);
    }

    // Visual 1-bpp bitmap (LSB-left) and raw binary asset inclusion
    @align 4
    cursor_icon:
        @bits "#......."
        @bits "##......"
        @bits "###....."
        @bits "####...."
    splash_art:
        @incbin "assets/splash.bin"
}

// Concrete RAM layout: @place resolves the pending `game` scope at 0x2001_0000
ram_image @at 0x2001_0000 {
    @place game
}
@assert ram_image::size <= 65536, "program exceeds 64 KB budget"

// Express binary file formats directly in-language with @tmpl, @crc32, and
// @displace (emits `ram_image` bytes at file offset 32 while keeping all
// internal code/data linked at their logical 0x2001_0000 RAM addresses).
@tmpl exe_package(img, entry_pt) {
    @text "OAEX"                // 4-byte magic
    @u32 img::start             // load address (0x2001_0000)
    @u32 entry_pt               // entry point  (game::entry)
    @u32 img::size              // payload byte length
    @crc32 body                 // IEEE CRC-32 back-patched over `body`
    @fill 12, 0                 // reserved header padding
    body @displace img          // stage `img` bytes here (body::start == 32)
}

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
