MIDWAY CONFORMANCE TEST FORMAT (.mwtest)
========================================

Portable data-driven test format shared by the Python reference
implementation and the native Oasis32 test runner.

FILE STRUCTURE
--------------
Each .mwtest file contains one or more @TEST blocks separated by blank
lines. Lines starting with '#' outside a FILE/EXPECT body are comments.

  @TEST <short_name>
  @LEVEL core | plus
  @FILE <relative_path>
  ... source lines ...
  @FILE <another_path>
  ... optional additional imported modules ...
  @FILE_HEX <relative_path>
  DE AD BE EF  // optional binary asset file (raw bytes)
  @EXPECT_HEX <outfile>
  4F 41 45 58  // "OAEX" magic
  01 00 00 00  // version = 1
  @RUN <outfile> <load_addr> [<entry_addr>]
  @EXPECT_RET <i32_or_u32>
  @EXPECT_OUT
  ... optional expected stdout text (from ecall 0x0110 / 0x81) ...
  @EXPECT_ERR <E###> <line> [<file>]
  @END

RULES
-----
  - Every @TEST has one or more @FILE sections (the first @FILE is the
    entry file passed to the assembler/compiler). Optional @FILE_HEX sections
    create raw binary files (using the same hex + '//' comment syntax as
    @EXPECT_HEX; empty body creates a 0-byte file) for testing @incbin.
  - Positive tests have one or more @EXPECT_HEX <outfile> sections.
    Whitespace and '//' line comments inside @EXPECT_HEX are stripped
    before byte comparison. On mismatch, the runner reports the first
    differing byte offset, expected vs. actual word + XOR diff, and the
    comment line covering that offset.
  - Execution tests use @RUN <outfile> <load_addr> [<entry_addr>] (entry
    defaults to load_addr; load_addr is a decimal or 0x hex address, with
    0x2006_0000 recommended for Stage 3 Oasis32 TPA portability) together
    with @EXPECT_RET <val> and/or @EXPECT_OUT. The minimal headless runner
    provides 64 KB zero-initialized flat RAM at [load_addr, load_addr+64K),
    16-byte-aligned sp at RAM top, callee-saved sentinel checks, unaligned/
    OOB traps, and two output ecalls matching Oasis32 ABI: a7=0x0110
    (DOS_CONSOLE_PUTS, a0=cstr -> 0) and a7=0x81 (TEXT_PUTC, a0=byte -> 0).
  - Negative tests have @EXPECT_ERR <E###> <line> (plus optional <file>
    for multi-file tests), asserting the normative error code and logical
    line number (honoring @line).
  - All .mwtest files are pure 7-bit ASCII (or CP437 inside explicit string
    tests) and require zero external tools (such as gas/ld) at test time.
