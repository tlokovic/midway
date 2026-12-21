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
  - Negative tests have @EXPECT_ERR <E###> <line> (plus optional <file>
    for multi-file tests), asserting the normative error code and logical
    line number (honoring @line).
  - All .mwtest files are pure 7-bit ASCII (or CP437 inside explicit string
    tests) and require zero external tools (such as gas/ld) at test time.
