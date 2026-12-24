# Midway In-Flight Task Tracking

This document tracks ongoing and upcoming implementation tasks, bugs, and
cleanups for `midway` (the shared specification, conformance tests, Python
reference implementation, and native Oasis32 implementation).

Our guiding priorities for the Oasis32 target are Reliability/Testability
first, RAM code size a close second, runtime speed third, and code reuse a
distant fourth.

**Completed-item hygiene:** Keep `[x]` items only while actively working on
related subsystems or when they provide useful ramp-up context for upcoming
tasks. Prune them once they stop adding orientation value.

*(For the repository overview and spec links, see `README.md`; for the
authoritative specification, see `helpfiles/`; for non-normative architecture
and design rationale, see `docs/Architecture.md` and
`docs/DesignRationale.md`.)*

### Conventions
- **80-column pure 7-bit ASCII text docs:** All `.txt` files under
  `helpfiles/`, `oasis32/helpfiles/`, `tests/README.txt`, and `errors.txt`
  must be pure 7-bit ASCII, hard-wrapped to `<= 80` columns (78 preferred for
  prose), for direct on-system hosting under Oasis32 DOS.
- **Normative error codes, non-normative wording:** Conformance tests assert
  `(error_code, line_number)` rather than English message prose. Shared
  message text lives in `errors.txt` (installed at `/lib/midway/errors.txt`
  on Oasis32 and loaded only on error).
- **Normative Lowerability Invariant:** Every valid Midway Plus program must
  type-check and lower to valid Midway Core (`.core.mw`) without running any
  layout passes. Both Python and Oasis32 implementations use the two-stage
  pipeline (`Plus -> .core.mw -> Core -> binary`).
- **Standard workflow:** Align on spec in `helpfiles/` -> data-driven
  conformance tests in `tests/*.mwtest` -> Python reference implementation in
  `python/` -> Oasis32 native implementation in `oasis32/` + hardware
  verification.
- **Spec hardening during bring-up:** Treat `helpfiles/` as living until
  Stage 3 self-hosting is complete — actively surface spec gaps, ambiguities,
  contradictions, or ergonomic friction encountered while implementing or
  porting real Oasis32 targets, and fold agreed refinements back into
  `helpfiles/` and `tests/*.mwtest` rather than silently working around them.

---

## BUGS: Known & Latent Bugs

*(None currently.)*

---

## STAGE1_CORE: Midway Core (Spec, Conformance Tests, Python Reference & Vertical Slice)

Deliver a complete, conformant **Midway Core** assembler in Python verified
against a portable `.mwtest` compliance suite (with `gas`-baked ISA vectors)
and validated on a small vertical slice of real Oasis32 targets.

### Tasks
- [x] **Port spec into 80-column ASCII `helpfiles/`:** Flesh out
  `helpfiles/midway-core.txt`, `helpfiles/midway-plus.txt`, and the full
  `E101–E812` normative code list in `helpfiles/midway-errors.txt` from
  `Oasis32/docs/future/MidwaySpec.md` v0.4 so `midway/helpfiles/` is the
  single authoritative specification.
  - Allow either fixed 2-instruction `lui` + `addi` or monotonic shrinking
    for forward/non-layout-time `li` in the spec (starting with fixed width
    in Stage 1 bring-up, with monotonic shrinking planned before DOS 64 KB
    optimization).
  - Create `midway/docs/` for non-normative implementation notes and planning
    supplements, starting with the Reference Compilation Strategy appendix
    (`midway/docs/Architecture.md`), toward fully migrating
    `Oasis32/docs/future/Midway*.md` into `midway/`.
- [x] **Data-driven `.mwtest` harness & `gas` ISA oracle (`python/mw_test.py`, `python/gen_isa_vectors.py`, `tests/`):**
  - Implement `python/mw_test.py` (mirroring `itty/python/itty_test.py`:
    `--cmd` / `MIDWAY_CMD`, temp-dir execution, multi-file virtual inputs,
    `EXPECT_HEX` blocks with `//` comments and rich offset + word/XOR diff
    + comment-line reporting on failure, and `EXPECT_ERR <E###> <line> [<file>]`
    parsing `<file>:<line>: error [E###]: <msg>`), plus a self-test verifying
    the harness itself before `mw_core.py` exists.
  - Write host-only `python/gen_isa_vectors.py` auto-discovering
    `riscv32-pico-elf-as` / `riscv32-unknown-elf-as` (matching
    `Oasis32/cmake/riscv32_toolchain.cmake` hints) to bake `tests/isa.mwtest`
    (all `RV32IMAC_Zifencei` instructions, standard M-mode CSRs, Hazard3
    `Xh3irq` CSRs `meiea..meicontext`, boundary immediates, scrambled `c.*`
    encodings, and pseudos).
  - Author portable Midway Core conformance suites: `tests/scopes.mwtest`,
    `tests/layout.mwtest`, `tests/templates.mwtest`, `tests/modules.mwtest`,
    and `tests/core_errors.mwtest` (covering `E1xx–E6xx`).
  - *(Defer `midway/oasis32/CMakeLists.txt` until Oasis32 build targets exist,
    matching `itty`.)*
- [x] **Python Midway Core implementation (`python/`):**
  - Lexer (CP437, `@` directives, literals, `_` separators, escapes, `@line`).
  - Stratum-1 static indexer (`@import` with cyclic deduplication, `@use`,
    pure `@const` with 64-bit arithmetic/comparisons/ternary, `@tmpl`).
  - Stratum-2 elaborator (`@if`/`@elif`/`@else`, recursive `@inst` with
    tail-call reuse and depth/step limits, `--emit-expanded` dump).
  - Layout & sizing engine (`namespace`/`anchored`/`pending`, `resolved`/
    `unresolved`, `@at` ranges, `@place`, path-offset `@displace`, `@align`,
    `@fill`, `@crc32` reservation).
  - `RV32IMAC_Zifencei` encoder, `@norvc` guardrail, `@output` emission,
    `@crc32` back-patching, and `errors.txt` diagnostic formatting.
  - Pass 100% of Midway Core `.mwtest` suites.
- [x] **Oasis32 vertical-slice validation:**
  - **Repo & coexistence conventions (settled):**
    - Layered sibling-repo DAG (no circular build dependency): `midway/python/`
      is a standalone host build tool (zero Oasis32 deps); `Oasis32` locates
      `../midway` via an optional `MIDWAY_DIR` CMake cache variable and owns
      Oasis32's public Midway ABI/packaging modules under
      `Oasis32/include/midway/` (`oaex.mw`, `oa32.mw`, `bios.mw`, `dos.mw`).
    - Coexisting `.mw` implementations live alongside `.S` files in the same
      component directory (retiring `gas`/`ld` later just deletes `.S`/`.h`).
    - Add CMake helper(s) in `Oasis32/cmake/` invoking `mw_core.py` directly
      to `.oasis32-exe`/`.oasis32-boot` and wiring `send_<target>` OAXF
      targets; use a `_mw` suffix during coexistence (e.g.
      `echo_mw-oasis32-exe` / `send_echo_mw-oasis32-exe`) so `gas`/`ld` and
      Midway targets build and deploy independently (auto-visible in
      `oasis_term` under `[Oasis32]`).
  - Author reusable Oasis32 Core modules in `Oasis32/include/midway/`
    (`oaex.mw`, `oa32.mw`, `bios.mw`, `dos.mw`) and port 2–3 real targets
    (one tiny DOS exe such as `echo`/`cat`, one pure library + unit test such
    as `lib/rand`, and one `.oasis32-boot` target) wired through CMake,
    verifying binaries on real Oasis32 hardware.
- [x] **Midway Core `@incbin` directive (Spec, Conformance Tests & Python):**
  - Spec out path-only `@incbin "<path>"` in `helpfiles/midway-core.txt`
    (layout scopes only, allowed in `@if`/`@tmpl`, path resolution matching
    `@import` relative-first then `-I` search dirs, unaffected by `@line`,
    unresolved `@at ?` scopes skip opening the file, resolved virtual scopes
    advance `pc` without emitting bytes) and add dedicated `[E612]` in
    `helpfiles/midway-errors.txt` and `errors.txt`.
  - Add `.mwtest` conformance tests covering normal inclusion, 0-byte files,
    search paths, alignment/sizing, virtual/unresolved scopes, `@crc32` +
    `@displace`, `@tmpl` string arg, and `[E202]`/`[E612]` error cases.
  - Implement `@incbin` in `python/midway_core/` and verify 100% of suites pass.
- [x] **Midway Core visual bitmap syntax (Spec, Conformance Tests & Python):**
  - Spec out `@bits "<pattern>"` (LSB-left within each byte, Oasis32 native)
    and `@bits_msb "<pattern>"` (MSB-left within each byte), both emitting
    bytes left-to-right, strictly `.` (0) and `#` (1) with space `' '` as the
    only ignored visual separator, positive multiple of 8 bits, layout scopes
    only (`@if`/`@tmpl` allowed), and dedicated `[E613]` in
    `helpfiles/midway-core.txt`, `helpfiles/midway-errors.txt`, and
    `errors.txt`.
  - Add `.mwtest` conformance tests (`tests/bits.mwtest`) covering 8/16/24-bit
    rows, space separators, LSB vs MSB bit order, `@tmpl`/`@if`, virtual/
    unresolved scopes, `@crc32`/`@displace`, and `[E613]`/`[E202]`/`[E505]`.
  - Implement in `python/midway_core/` and verify 100% of suites pass.
- [x] **Build plumbing (`--depfile`, `oasis32_add_midway_bios`, `oasis32_bios_norelax`):**
  - Add `--depfile <out.d>` to `mw_core.py` (recording transitive `@import`
    and `@incbin` inputs in Ninja/Make depfile format) with tests.
  - Wire `--depfile` into `Oasis32/cmake/midway.cmake` for all Midway targets
    and add `oasis32_add_midway_bios` (assembling raw Flash `.bin` and
    converting to `.uf2` via `picotool uf2 convert -t bin -o 0x10000000`,
    coexisting as `bios_mw`).
  - Add a temporary dedicated CMake target (`oasis32_bios_norelax`) building
    the `gas`/`ld` BIOS with `-march=rv32ima_zifencei -Wl,--no-relax` without
    modifying `oasis32_bios`.
- [x] **Oasis32 BIOS bit-identical Core port (Validation Interregnum):**
  - Port `Oasis32/internal/bios/` to Midway Core `.mw` modules (Flash XIP at
    `0x1000_0000`, virtual USB DPRAM / Scratchpad Banks 8/9 scopes, `@norvc`
    vectored `mtvec`, `Xh3irq` CSRs `meiea`/`meinext`, Core 1 HSTX scanline
    compositor, visual-bitmap CP437 font, and `@incbin` boot background).
  - Statically verified **bit-for-bit identity** across all 60,808 bytes
    against `oasis32_bios_norelax` (`bios_mw.bin` is 24 B smaller due to 6
    GAS cross-section branch relaxations; expanding those 6 sites gives 0
    byte diffs).
  - Flashed `bios_mw.uf2` to real Oasis32 hardware and verified full boot,
    DVI/HSTX video, keyboard/mouse, serial OAXF, SD write, and `hardware_demo`.
- [x] **Midway Core `@assert` directive (Spec, Conformance Tests & Python):**
  - Spec out compile-time `@assert <expr>[, "<msg>"]` (replacing `ld`'s
    `ASSERT(...)`) in `helpfiles/midway-core.txt`, `helpfiles/midway-errors.txt`,
    and `errors.txt` with dedicated `[E614]` (`Compile-time assertion failed
    (@assert)`):
    - Syntax: `@assert <expr>` or `@assert <expr>, "<msg>"` (message accepts a
      string literal or string-bound `@tmpl` parameter; appended as non-normative
      detail on failure). Emits 0 bytes, introduces no symbols.
    - Placement: any scope (namespace/top-level, anchored, pending), plus inside
      `@if`/`@elif`/`@else` and `@tmpl`.
    - Expression tier & timing: Final expression (Tier 3), evaluated after Pass C1
      (layout) and before Pass C2 (`@output` emission); `0` = fail, non-zero =
      pass. Inside layout scopes, `@pc` captures the site's `pc` during Pass C1
      (invalid in namespaces).
    - Scope resolution: untaken `@if` branches and unplaced `@at ?` scopes are
      skipped; resolved virtual scopes and imported namespaces are evaluated;
      inside a `@displace`d scope, `@assert` evaluates once in logical space.
  - Add `.mwtest` conformance tests (`tests/assert.mwtest`) covering passing/
    failing assertions, optional messages, `@pc` and forward scope-size bounds,
    `@if`/`@tmpl`, virtual/unresolved/`@displace`d scopes, and `[E614]`/eval errors.
  - Implement in `python/midway_core/` and replace the no-op `@fill (...)*0`
    boot-window guard in `Oasis32/internal/bios/src/bios_mw.mw` with
    `@assert`.

---

## STAGE2_PLUS: Midway Plus (Types, `@fn`, Lowering to Core & Compact Codegen)

Deliver a complete, conformant **Midway Plus** front-end in Python that lowers
`.mw` to `.core.mw` (with `@line` tags and `--emit-core`) and generates
compact `RV32IMAC` code suitable for Oasis32 DOS's 64 KB resident budget.

### Tasks
- [x] **Headless `RV32IMAC` test runner & `.mwtest` execution directives (`python/rv32_sim.py`, `python/mw_test.py`, `tests/README.txt`):**
  - Extend `.mwtest` format and `mw_test.py` with `@RUN <outfile> <load_addr> [<entry_addr>]`,
    `@EXPECT_RET <i32_or_u32>`, and optional `@EXPECT_OUT` (combinable with
    `@EXPECT_HEX`).
  - Implement minimal pure-Python `RV32IMC` (+ `fence`/`fence.i` no-ops) CPU
    runner (`python/rv32_sim.py`, **zero `ecall` / Oasis32 hardware/BIOS/DOS
    emulation**):
    - Flat 64 KB zero-initialized RAM `[load_addr, load_addr + 0x10000)`
      (auto-expanded if image > 32 KB), top 4 KB (`load_addr + 0xF000`)
      reserved as output capture buffer `{ len: u32, data: [u8; 4092] }`,
      `sp` initialized just below it, `ra = 0xFFFF_FFF0` return sentinel.
    - Strict ABI & safety traps: 16-byte `sp` alignment on `jal`/`jalr` calls
      (`rd == ra`), `sp == initial_sp` and `s0–s11`/`gp`/`tp` callee-saved
      sentinels on return, unaligned/OOB memory & fetch traps, unknown opcodes,
      and instruction step limit (`1_000_000`).
  - Add thorough self-tests assembling real `RV32IMC` binaries via `mw_core.py`
    (verifying RV32I/M/C semantics, div-by-zero / `INT32_MIN / -1`, output
    capture buffer, and every ABI/memory trap).
- [x] **Midway Plus conformance suites (`tests/`):**
  - Author `tests/types.mwtest`, `tests/structs.mwtest`, `tests/fn.mwtest`,
    and `tests/plus_errors.mwtest` (covering `E7xx–E8xx`, `@sizeof`/`@alignof`
    tier rules, ILP32 calling convention, and RV32 narrow-width arithmetic),
    using canonical Oasis32 upper-TPA load address `0x2006_0000` for portable
    execution tests so Stage 3 can run them natively on hardware.
- [x] **Python Midway Plus outer front-end (`python/mw_plus.py`, `python/midway_plus/`):**
  - Lex/parse Midway Plus outer extensions (`@type`, `@struct`, `@static`,
    typed `@const`, `@sizeof`/`@alignof`, `@asm_fn`, and `@fn` signatures),
    multi-file `@import`, Stratum-1/2 `@if`/`@inst` elaboration (including
    `@type`/`@struct` inside `@if`/`@tmpl`), type-level `@sizeof`/`@alignof`
    (enforcing `[E711]` in `@if`), natural C `@struct` layout + cycle/field
    checks (`E701–E706`, `E712`), and single-file `.core.mw` lowering with
    `@line` tags and `--emit-core` chaining to `mw_core` (zero layout passes).
  - Verify 100% of Midway Core tests (119/119) + `tests/types.mwtest` +
    outer `tests/structs.mwtest` & `tests/plus_errors.mwtest` cases.
- [x] **Python Midway Plus inner `@fn` front-end & `-O0` codegen (`python/midway_plus/`):**
  - Implement inner `@fn` lexer/parser, full type-checker (`E701–E713`,
    `E801–E812`, definite return, narrow-width & pointer rules), and
    dead-simple `-O0` static-frame codegen (no mid-function `sp` movement,
    tail pools for `static`s and NUL-terminated string literals) lowering
    `@fn` to readable Midway Core.
  - Verify 100% of Midway Plus conformance tests (all 60 Plus + 119 Core) in
    the headless `RV32IMC` runner (plus spot-checks on real Oasis32 hardware).
- [x] **Compact codegen (`--opt size`) — Register allocation, folding & differential oracle (`python/midway_plus/`):**
  - **Permanent `--opt basic` differential oracle:** Keep `--opt basic` intact
    alongside `--opt size` (default); run every `@LEVEL plus` test in
    `mw_test.py` under **both** `basic` and `size` and assert identical
    execution results.
  - Register-pinned non-address-taken scalar locals (`a0–a7`/`t3–t6` zero-frame
    leaf `@fn`s; `s0–s11` non-leaf `@fn`s prioritizing `s0–s1`, `sp`-relative
    stack without `fp`) + `t0–t6` expression register stack.
  - Immediate ALU (`addi`/`andi`/`ori`/`xori`/`slli`/`srli`/`srai`), struct/
    array offset (`off(reg)`), compare-branch (`beq`/`bne`/`blt`/`bge`), and
    in-place register compound-assignment folding.
- [x] **Compact codegen (`--opt size`) — RV32C compression, peephole & size polishing (`python/midway_plus/`):**
  - Direct `RV32C` (`c.*`) emission from `@fn` codegen (honoring enclosing
    `@norvc { ... }`).
  - 2-instruction peephole pass (redundant `mv`, `j L; L:`, store-then-load,
    redundant narrow masks after `lbu`/`lb`/`lhu`/`lh`).
  - Per-scope shared save/restore prologue stubs (`-msave-restore` style) and
    string deduplication (updating `helpfiles/midway-plus.txt` to document
    string literals as immutable and deduplicable).

---

## STAGE2_5_OASIS32_PORT: Oasis32 System Port & Real-World Validation

Road-test Midway Plus across the real Oasis32 codebase (BIOS, libraries,
`test_suite`, 64 KB resident DOS, DOS tools, and `itty`) before writing the
native Oasis32 compiler in Stage 3. This validates language ergonomics,
`--opt size` vs. `--opt basic` code density against DOS's 64 KB RAM budget,
and real hardware behavior before freezing the spec for self-hosting.

**Dual-target testing discipline (Host `rv32_sim` + Hardware `test_suite`):**
- Pure memory/logic modules and their unit tests live in hardware-free `@at ?`
  `.mw` modules that are `@place`d into **both** a host `rv32_sim` harness
  (enforcing 16-byte `sp`, callee-saved sentinels, unaligned/OOB traps, and
  `--opt size` vs. `--opt basic` equivalence) **and** the deployed
  `disks/test_suite` hardware boot image.
- **Design first, test to verify:** Treat host execution as a fast regression
  and ABI gate, never as a substitute for upfront design or root-cause
  analysis. On any failure, inspect the root cause (e.g. `--emit-core` /
  invariants) before editing; real hardware `test_suite` remains the final
  sign-off gate.

### Tasks
- [x] **Coexistence & target naming conventions (before bulk porting):**
  - Standardize on `mw_` prefix for all coexisting Midway CMake targets
    (`mw_bios`, `mw_hello_world-oasis32-boot`, `mw_cls-oasis32-exe`,
    `mw_test_suite-oasis32-boot`, `mw_dos-oasis32-boot`, etc., grouping
    cleanly in CMake and `oasis_term` alongside `send_mw_*`), renaming
    existing `_mw` targets (`bios_mw`, `hello_world_mw`, `cls_mw`). Keep
    `.mw` sources co-located beside legacy `.S` files so retirement is clean
    deletion.
  - Switch `Oasis32/cmake/midway.cmake` from `mw_core.py` to `mw_plus.py`
    (with optional `OASIS32_MIDWAY_OPT` cache variable, default `size`).
  - Expose partial captured stdout on `rv32_sim.SimTrap` so mid-suite traps
    still display diagnostic `[PASS]` lines emitted up to the fault.
  - Port `lib/test_harness` to Midway (`@at ?` shared harness + `test_sink_bios`
    for hardware + `test_sink_host` for `rv32_sim` diagnostic logging and
    clean non-zero fail return) and scaffold `mw_test_suite-oasis32-boot` +
    `Oasis32/tools/run_mw_tests.py` (wired to CMake `mw_host_tests`),
    validated end-to-end with `internal/bios/src/sd_csd.mw` + `sd_csd_test.mw`
    under both `--opt size` and `--opt basic`.
- [x] **Modernize Oasis32 BIOS (`internal/bios/`) — Phase A (structure & `sd_csd` `@fn`):**
  - Remove the temporary `oasis32_bios_norelax` target (and `NO_RELAX` option
    in `Oasis32/cmake/oasis32.cmake`) now that bit-comparison is complete.
  - Colocate each module's `rodata` with its `code` (dropping the artificial
    separate `rodata { ... }` block in `bios_mw.mw`), wrap routines in
    per-function `{ ... }` scopes, and reference virtual `ram::dpram::*` /
    `ram::scratch9::*` labels directly instead of raw `BIOS_*_ADDR` constants.
  - Convert `internal/bios/src/sd_csd.mw` to Midway Plus `@fn` and verify on
    host (`mw_host_tests` under `--opt size` and `--opt basic`) and hardware
    (`mw_bios.uf2` + `mw_test_suite-oasis32-boot`).
- [x] **Modernize Oasis32 BIOS (`internal/bios/`) — Phase B (`bios_syscalls.mw` & `@fn` migration):**
  - Add reusable `include/midway/bios_syscalls.mw` exporting typed `@asm_fn`
    wrappers around BIOS `ecall` services (for BIOS high-level modules, DOS,
    and user programs).
  - Migrate high-level BIOS modules (`text`, `oaxf_rx`, `main`, `bootloader`,
    `input`, `sd`) to Midway Plus `@fn` while keeping multi-return ABI
    handlers, `boot`, `abi_dispatch`, and Core 1 `video` hot loops in
    Core/`@asm_fn`.
  - Verify full BIOS boot, video, keyboard/mouse, serial OAXF, and SD on
    real Oasis32 hardware.
- [x] **Side-quest: `@offsetof` / `offsetof` builtin & BIOS struct-offset polish:**
  - Spec `@offsetof(Type, field[.sub ...])` (outer assembly) and
    `offsetof(Type, field[.sub ...])` (inside `@fn`) in
    `midway/helpfiles/midway-plus.txt` as a type-level constant alongside
    `@sizeof` / `@alignof` (struct field chains only in v1, resolving `@type`
    aliases; same `[E711]` rule in `@if`; `[E701]` unknown type, `[E706]`
    unknown field, `[E710]` non-struct base or intermediate field; broaden
    `E710`/`E711` wording in `errors.txt` and `helpfiles/midway-errors.txt`).
  - Add data-driven conformance tests in `midway/tests/structs.mwtest` and
    `midway/tests/plus_errors.mwtest` (including nested structs, `@type`
    aliases, `@fn` `offsetof(...)`, and assembly `lw rd, @offsetof(T, f)(rs1)`
    usage).
  - Implement in `midway/python/midway_plus/` and confirm 100% conformance pass.
  - Polish Oasis32 BIOS & public headers to remove redundant `*_OFF_*`
    constants and use `@offsetof(...)` directly at call sites (keeping
    `devices.mw` pure Core): `input.mw` (`HID_OFF_*` -> `HidState`),
    `bios.mw`/`uart0.mw` (`SERIAL_STATS_OFF_*` -> `SerialStats`),
    `devices.mw`/`video.mw` (`VIDEO_CTRL_FLAGS_OFF`, `SPRITE_OAM_OFF_*`,
    `SPRITE_PAT_*_OFF`, and evaluating a `Core1State` `@struct` for
    `CMD_*_OFF`), verifying `mw_bios` build & host tests (and hardware sign-off).
- [x] **Port Oasis32 libraries — Wave 1: Utility & Format libs (`rand`, `strings`, `path`, `font`, `pack`, `draw`):**
  - Use Midway-idiomatic flat `lib/<name>/<name>.mw` + `<name>_test.mw`
    layout (constants, `@struct`s, and `@at ?` code together; generous
    comments carried over from `.h`/`.S`).
  - Upgrade `lib/rand/rand.mw` to Midway Plus (`@struct RandState`,
    `@offsetof`, `@fn`/`@asm_fn`) and wire `rand_test.mw` into
    `tools/run_mw_tests.py` and `disks/test_suite/mw_test_suite.mw`.
  - Port `strings`, `path`, `font`, `pack`, and `draw` + their Tier-1 unit
    tests, verifying all 7 host suites (`sd_csd` + 6 Wave 1 suites) under
    both `--opt size` and `--opt basic` and building `mw_test_suite`.
- [x] **Port Oasis32 libraries — Wave 2: Text Buffer lib (`lib/textbuf`):**
  - Port `gapbuf`, `opring`, and `textbuf` + their 3 Tier-1 unit test suites
    (`gapbuf_test`, `opring_test`, `tbuf_test`) to Midway Plus, wired into
    `tools/run_mw_tests.py` and `disks/test_suite/mw_test_suite.mw`.
- [x] **Port Oasis32 libraries — Wave 3: Storage, Glob & Serial libs (`oafs`, `glob`, `oaxf`):**
  - Port `lib/oafs`, `lib/glob`, and `lib/oaxf` + Tier-1 (`oafs_unit_test`,
    `glob_test`) and Tier-2 (`oafs_sd_test`, `glob_sd_test`) suites, wired
    into `tools/run_mw_tests.py` (Tier-1) and `mw_test_suite.mw` (Tier-1/2).
- [x] **Port Oasis32 libraries — Wave 4: DOS Support lib (`lib/dos`) & unit tests:**
  - Port `dos_util`, `dos_argv_pack`, `dos_cmdq`, `dos_img_hdr`, and built-in
    `tool_*` (`dos_tools_basic.mw` + `dos_tools_mut.mw`) + `dos_util_test`
    and `dos_tools_test` (26/26 host Tier-1 runs + all Tier-1/2/3 suites green
    on hardware; demo/app-specific Tier-1 tests in `disks/test_suite/main.S`
    deferred until those apps are ported).
- [x] **Port Oasis32 DOS kernel (`disks/dos/`) to Midway:**
  - Target & packaging: add `KERNEL_ONLY` option to `oasis32_add_midway_boot`
    in `cmake/midway.cmake` and wire `oasis32_add_install_bundle(TARGET mw_dos ...)`
    in `disks/dos/CMakeLists.txt` so `mw_dos.oasis32-boot` is a full drop-in
    bundled image (resident kernel + LBA 128 OAFS install volume with
    `/dos/bin/*`, `banner.txt`, `helpfiles/*.txt`) coexisting alongside legacy
    `.S` sources.
  - File layout: flat in `disks/dos/` (`mw_dos.mw` top-level entry + 64 KB
    layout + `@output`, `dos_defs.mw`, `console.mw`, `prompt.mw`, `ui.mw`,
    `disk.mw`, `cmd.mw`, `launch.mw`, `syscall.mw`); carry over generous
    comments from `.S`/`.h` originals.
  - Scope split: split `lib/dos/dos_util.mw` into a resident-safe `core`
    scope (`dos_validate_img_header`, `dos_cmdq_pop_line`,
    `dos_cmdq_split_semi`, `dos_argv_pack`, `dos_util_err_str`) and a `code`
    scope for cold-tool helpers (updating `dos_util_test.mw` and
    `mw_test_suite.mw` to `@place` both), so resident DOS avoids pulling dead
    cold-tool code into the 64 KB window (and similarly split `lib/oafs/oafs.mw`
    into `code` + `extra`).
  - Ready-to-import Midway Plus libraries under `lib/`: `strings/strings.mw`,
    `path/path.mw`, `oafs/oafs.mw` (`@place oafs::bss` + `@place oafs::code`),
    `dos/dos_util.mw` (`@place dos_util::core`), plus public headers in
    `include/midway/` (`bios.mw`, `bios_syscalls.mw`, `devices.mw`, `dos.mw`,
    `keycodes.mw`, `oa32.mw`, `oaex.mw`).
  - Architecture: Core / `@asm_fn` for `_start`/BSS zero, `dos_ecall_handler`
    dispatch, `dos_exe_invoke` (`s0`–`s11` save + `sp` swap), and the VRAM
    boot-image trampoline (`@at dev::VIDEO_SPRITE_PAT_BASE` + `@displace` in
    `app` with `@assert tramp::end <= DOS_TRAMP_SECTOR_BUF`); Midway Plus
    `@fn` for `console`, `prompt`, `ui`, `disk`, `cmd`, `launch` pre-flight/
    post-exit, and `syscall` handlers.
  - Verified on hardware (`mw_dos.oasis32-boot`), 26/26 host Tier-1 runs green;
    under `--opt size`, `app` = 40,388 B + `ram_bss` = 20,740 B = 61,128 B /
    65,536 B (+4,408 B stack headroom >= 4,096 B).
- [x] **Side-quest: Exclude `__`-prefixed names from wildcard `@use <scope>::*` in Midway Core:**
  - Rule (RAM-friendly for native Oasis32 `mwa`): `@use <scope_path>::*`
    excludes double-underscore internal names (`__*`), while explicit
    `@use <scope_path>::__name` remains allowed. Eliminates `[E308]`
    collisions on compiler-generated `__mw_str_*` / `__mw_save_s*` /
    `__mw_restore_s*` labels across multiple `@at ?` scopes (and across
    modules) with zero extra sub-scopes or symbol-table overhead in `mwa`.
  - Document in `midway/helpfiles/midway-core.txt` (§3.4 `@use`).
  - Add Core (`tests/scopes.mwtest`) and Plus (`tests/fn.mwtest`) conformance
    tests covering conflicting `__*` names and multi-scope `--opt size`
    string pools with wildcard `@use`.
  - Implement in `midway/python/midway_core/assembler.py` (`_apply_use`) and
    confirm 100% conformance pass.
  - Simplify the explicit `@use` lists in `Oasis32/lib/dos/dos_util.mw` and
    `Oasis32/lib/oafs/oafs.mw` back to `@use core::*; @use code::*` /
    `@use extra::*; @use code::*` and re-verify `mw_host_tests` + `mw_dos_bundle`.
- [x] **Port DOS tools — Wave 1: `dos_syscalls.mw`, `memmap` docs, `mw_dos` bundle & 11 simple/wrapper tools:**
  - Document the canonical unified `memmap` layout pattern in
    `Oasis32/docs/helpfiles/memmap.txt` and `midway/docs/GasToMidway.md`.
  - Add `Oasis32/include/midway/dos_syscalls.mw` (typed `@asm_fn` wrappers
    for `dos::*` syscalls, mirroring `bios_syscalls.mw`).
  - Upgrade `disks/dos/install/cls/cls.mw` to Midway Plus + unified `memmap`.
  - Port the 8 thin `dos_util_run_tool` wrappers (`cat`, `cp`, `ls`, `mkdir`,
    `mv`, `rm`, `rmdir`, `touch`) plus `df` and `serialstat`, keeping `.mw`
    ports adjacent to `.S` in `disks/dos/install/<tool>/` and using the
    simple unified `memmap` (`app`, optional `bss`, `stack`, `@assert`
    headroom; no forced `lib/stack`).
  - Give `mw_dos` its own `_MW_DOS_INSTALL_FILES` / `_MW_DOS_INSTALL_DEPENDS`
    bundle list in `disks/dos/CMakeLists.txt` (omitting `page`, starting with
    Wave 1 `mw_*` tools + remaining legacy `.S` tools, replacing one by one
    as later waves land).
- [x] **Port DOS tools — Wave 2: File, archive, font & transfer utilities (`help`, `font`, `pack`, `unpack`, `dl`, `ul`):**
  - Port `help`, `font`, `pack`, `unpack`, `dl`, and `ul` to Midway Plus
    using strictly public BIOS/DOS ABIs and unified `memmap`, and switch
    `mw_dos` bundle entries to `mw_*`.
- [x] **Port DOS tools — Wave 3: `er` (+ `er_parse` Tier-1 tests) & `serialterm`:**
  - Port `er` (`er.mw`, `er_parse.mw`, `er_parse_test.mw` wired into
    `run_mw_tests.py` & `mw_test_suite.mw`) and `serialterm` (`serialterm.mw`),
    and switch `mw_dos` bundle entries to `mw_*`.
  - *(Note: `page` is retired and intentionally not ported — `ed` supersedes
    it; before `gas`/`ld` retirement, optionally review `page_layout.S` to
    decide whether its word-wrap routine is worth salvaging or leaving in
    git history.)*
- [x] **Port DOS tools — Wave 4: Full-screen editors (`ed` + 3 Tier-1 test suites, `fontedit`):**
  - Port `ed` (`ed.mw`, `ed_view.mw`, `ed_ui.mw`, `ed_state.mw` +
    `ed_view_test.mw`, `ed_ui_test.mw`, `ed_state_test.mw` wired into
    `run_mw_tests.py` & `mw_test_suite.mw`) and `fontedit` (`fontedit.mw`
    using `@incbin "sample_text.txt"`), completing the 100% Midway `mw_dos`
    install bundle.
- [x] **Cleanup: Retire redundant `*_OFF_*` / `*_SIZE` constants & struct-comment noise (bit-identical):**
  - Audit Midway modules across Oasis32 for `*_OFF_*` and `*_SIZE` constants
    that duplicate `@struct` layouts, replacing call sites with `@offsetof` /
    `offsetof` and `@sizeof` / `sizeof`.
  - Keep `*_OFF_*` / `*_SIZE` constants only where genuinely important (e.g.,
    wire/file-format boundaries or non-struct regions) and call out any kept
    constants explicitly to the user.
  - Clean up redundant struct field comments: remove byte-offset annotations
    except where important, and avoid documenting fixed concrete values (e.g.,
    `version: u8, // 1`) unless that exact value is mandated (otherwise
    describe the format/meaning).
  - Verify 100% bit-identical output across all rebuilt Midway binaries
    (`mw_bios`, `mw_dos`, `mw_test_suite`, all `mw_*` DOS tools) and all
    host Tier-1 tests.
- [x] **Port `itty` (`itty/oasis32/`) — Wave 1: `itty_core` + host Tier-1 unit tests (straight-across Midway Core port):**
  - **Conventions for all 4 `itty` waves:**
    - Straight-across raw assembly port to Midway Core (using Midway's layout
      directives; no rewrite to `@fn` or `@asm_fn`). Goal is solely to get
      `itty` off `gas`/`ld`, not to modernize it.
    - **Coexistence:** Keep all existing `.S`/`.h` files and `gas`/`ld` CMake
      targets intact in `itty/oasis32/` (they will be moved to a `legacy/`
      folder later for temporary cross-referencing). Place `.mw` ports
      adjacent to `.S` files and add parallel `mw_*` CMake targets in
      `itty/oasis32/CMakeLists.txt` (including `Oasis32/cmake/midway.cmake`).
    - **OAFS/glob ABI bridge (`itty_abi_shim.mw`):** Legacy `itty` `.S` code
      calls the old `gas` multi-register-return signatures (`a1..a3` returns)
      of `oafs_dir_open`, `oafs_dir_read`, `oafs_file_stat`, `oafs_file_tell`,
      `oafs_file_seek`, and `glob_next`, whereas Oasis32's Midway libraries
      (`lib/oafs/oafs.mw`, `lib/glob/glob_walk.mw`) take nullable out-pointer
      structs (`*OafsInfo`, `*u32`, `*GlobMatchInfo`). Provide a small raw-asm
      shim module translating those ~6 calls so `itty` assembly ports straight
      across with minimal register churn.
  - **Wave 1 deliverables:**
    - Port the 4 `core/include/` headers (`itty_{bc,comp,val,vm}.h` -> `.mw`)
      and all 11 `core/src/itty_*.S` modules (`gc`, `map`, `arith`, `lex`,
      `comp_tbl`, `parse`, `compile`, `vm`, `imod`, `stdlib`, `err`; ~11.8K
      lines) straight-across to Midway Core `.mw` (keeping all 11 modules as
      independent `@at ?` `code` scopes exporting only their `.global` symbols
      for selective `@place` in `mw_ittyc` vs. `mw_itty_vm_stub`, and placing
      `_itty_next_obj_id` as `@u32 1` directly inside `itty_gc::code`).
    - Port the 5 pure-RAM unit test suites (`ittytest/itty_{arith,gc,lex,compile,vm}_test.S`
      -> `.mw`, preserving `itty_vm_test.mw`'s reuse of `comp_test_out` /
      `comp_test_scratch` from `itty_compile_test.mw`) and add
      `itty/oasis32/tools/run_mw_tests.py` to run them on host via
      `midway/python/rv32_sim.py` (`--opt size` and `--opt basic`, using
      `test_harness.mw` + host sink) to verify `itty_core` before hardware.
- [x] **Port `itty` (`itty/oasis32/`) — Wave 2: `mw_itty_vm_stub` & `mw_ittyc`:**
  - Add `itty_abi_shim.mw` (`oafs_shim`, `path_shim`, `glob_shim` scopes) for
    the OAFS, `path_next_component`, and `glob_next` multi-return bridge.
  - Port `vm_stub/itty_vm_stub.S` -> `itty_vm_stub.mw` and `ittyc/ittyc.S` ->
    `ittyc.mw` using the canonical unified `memmap` layout (`dos::memmap::tpa`
    + `@inst oaex::exe_file(...)`).
  - Wire `mw_itty_vm_stub-oasis32-exe` and `mw_ittyc-oasis32-exe` into
    `itty/oasis32/CMakeLists.txt` and verify clean builds.
- [x] **Port `itty` (`itty/oasis32/`) — Wave 3: PIC `.imod` native modules (all 8 + `test_imod`):**
  - Add a Midway `.imod` build helper (`itty_add_midway_imod`) in
    `itty/oasis32/cmake/imod.cmake` and `--raw` verification mode in
    `cmake/verify_imod.py` (assembling `@at 0` Midway Core/Plus modules to
    `mw_<name>.imod` and verifying valid `"IMOD"` header, 16-byte alignment,
    and entry offsets).
  - Port all 8 `bindings/itty_mod_{time,dos,misc,input,video,draw,rand,file}.S`
    (linking `lib/oafs`, `lib/path`, `lib/strings`, `lib/draw`, `lib/rand`
    + `itty_abi_shim.mw` where needed; legacy monolithic `bindings/itty_ext.S`
    is unused/superseded by `.imod` and intentionally skipped) and
    `ittytest/test_imod.S` -> `.mw`.
- [x] **Port `itty` (`itty/oasis32/`) — Wave 4: `mw_ittytest` & `mw_itty_installer` + hardware sign-off:**
  - Port `ittytest/{ittytest,test_sink_dos,itty_imod_test,itty_conformance}.S`
    -> `.mw` (embedding `mw_test_imod.imod` via `@incbin`).
  - Wire `mw_ittytest-oasis32-exe`, `mw_itty_installer-oasis32-exe` (packing
    `mw_ittyc`, `mw_itty_vm_stub`, `mw_ittytest`, all 8 `mw_*.imod`, tests,
    and helpfiles with `mw_unpack.oasis32-exe`), and `send_mw_itty_installer-oasis32-exe`
    in `itty/oasis32/CMakeLists.txt`.
  - Confirm 100% compliance against `itty/itty_tests.txt` and all `.ittytest`
    suites on real Oasis32 hardware.
- [ ] **Port remaining non-DOS boot images (`Oasis32/disks/`):**
  - Port the remaining 5 standalone boot images (`churn_vram`, `video_disable`,
    `hardware_demo`, `paint_demo`, and `drawrand`) plus `mw_paint` (DOS
    executable sharing `paint_core.mw` with `mw_paint_demo`) to Midway Plus
    `@fn`s by default (with `@asm_fn` for `churn_vram`'s tight VRAM flood loop)
    and coexisting `mw_*` targets in their `CMakeLists.txt` files using
    strictly public BIOS/DOS/lib ABIs (`bios.mw`, `bios_syscalls.mw`,
    `devices.mw`, `keycodes.mw`, `oa32.mw`, `oaex.mw`, `lib/`).
  - Add `text_get_cursor_pos(out_col: *u32, out_row: *u32)` to
    `include/midway/bios_syscalls.mw` for `hardware_demo`.
  - (`golfpaint` and its 3 pure-logic modules + Tier-1 tests are already
    ported and wired into `tools/run_mw_tests.py` and `mw_test_suite.mw`.)
  - Verify all migrated images build cleanly and run on real Oasis32 hardware.
- [ ] **Retire `gas`/`ld` toolchain (once soaked; independent of Stage 3):**
  - After BIOS, DOS, tools, `test_suite`, and `itty` have soaked on hardware,
    remove legacy `.S`/`.ld.S` sources and `gas`/`ld` CMake build plumbing.
  - Evaluate merging `bios.mw` + `bios_syscalls.mw` and `dos.mw` +
    `dos_syscalls.mw` (so clients import a single public ABI module per layer
    with opt-in `@at ?` syscall wrappers).

---

## STAGE3_OASIS32: Native Oasis32 Compiler & Self-Hosting (`oasis32/`)

Write the native Oasis32 Midway Core assembler (`mwa`) and Midway Plus
front-end (`mwc`) in Midway itself, cross-compile via Python Midway, deploy
with `/lib/midway/errors.txt`, pass the shared `.mwtest` suites on hardware,
and self-host on Oasis32.

### Tasks
- [ ] **Native Midway Core (`mwa`) & `.mwtest` runner on Oasis32:**
  - Streaming OAFS multi-pass implementation using `lib/bufio` (single shared
    `oafs_disk` per writable volume) within the 392 KB TPA.
  - Package `/lib/midway/errors.txt` and `oasis32/helpfiles/midway-oasis32.txt`.
  - Add `midway/oasis32/CMakeLists.txt` (mirroring `itty/oasis32/`) and
    extend `Oasis32/tools/cmake_targets.py` (`discover_repos()`) so
    `oasis_term` auto-discovers `[midway]` targets.
  - Run all Midway Core `.mwtest` suites natively on Oasis32 hardware.
- [ ] **Native Midway Plus (`mwc`) & self-hosting bootstrap:**
  - Implement `mwc` lowering `.mw` -> `/tmp/<name>.core.mw` and chaining to
    `mwa` via `/tmp/cmdqueue` so each stage gets the full 392 KB TPA.
  - Verify Midway Plus `.mwtest` suites and self-host (`mwc` compiling itself
    on Oasis32 with bit-for-bit identical output).

---

## POLISH: Tooling, Build Ergonomics & Spec Follow-Ups

Items surfaced while road-testing Midway Core on real Oasis32 targets:

- [ ] **Layout map & size report (`--map` / `--size`):** Emit scope addresses,
  byte sizes, and RAM slack summary from `mw_core.py` (bringing build-report
  parity with `gas`/`ld`'s `.map` and `.size.txt`).
- [ ] **Monotonic shrinking, RVC compression & `--opt size` codegen tightening (reclaiming 64 KB DOS headroom):**
  - Pass C1 monotonic shrinking for forward `li` across Python and Oasis32;
    evaluate opt-in RVC auto-compression for hand-written Core assembly
    (beyond `@fn` codegen's direct `c.*` emission).
  - Direct call-argument lowering in `--opt size` `@fn` codegen: load simple
    local/constant/register arguments directly into `a0`–`a7` instead of
    spilling every multi-argument call to `sp` via `c.swsp` and immediately
    reloading via `c.lwsp`.
  - Eliminate redundant expression-stack/branch register shuffles (`c.mv t1, t0;
    c.mv t0, t3; op t0, t0, t1` -> `op t0, t3, t0`; `c.mv t0, t3; bne t0, t1`
    -> `bne t3, t1`) and emit `c.li rd, -1` for `0xFFFF_FFFF`.
  - Evaluate whole-program (cross-scope) static string literal deduplication
    beyond the existing per-scope `str_pool` dedup under `--opt size`.
- [ ] **Spec ergonomics follow-ups (evaluate during Stage 2):**
  - Decide whether RV32 mnemonics and CSR names (`sub`, `sh`, `or`, `mtvec`,
    etc.) need to be globally reserved in outer declaration positions, or
    only registers (registers must stay reserved so `@tmpl` register
    arguments remain unambiguous).
  - Decide whether a NUL-terminated Core string directive (e.g. `@cstr`) is
    worth adding, or if Midway Plus's auto-NUL `@fn` strings suffice.
  - Support array literal initializers (`[1, 2, 3]`) for inner `@fn` `static`
    (and optionally stack `let`) declarations, matching outer `@static`.
  - Support by-value struct assignment (`a = b`, lowering to word/byte copy)
    and evaluate by-value struct passing/returning.
  - Evaluate unifying `@sizeof`/`sizeof` & `@offsetof`/`offsetof` sigils and
    smoothing narrow-integer shift/bit-mask ergonomics (e.g. untyped `1 << n`
    inference).
- [ ] **Midway-idiomatic Oasis32 repository layout (after `gas`/`ld` retirement):**
  - Reorganize Oasis32 around subsystem `public/` vs. `private/` boundaries
    (enforced strictly by `-I`, with `/lib/` on Oasis32 packaged from
    `bios/public/`, `dos/public/`, and `lib/` excluding `*_test.mw`):
    - `bios/public/` — BIOS client modules (merging `bios_syscalls.mw` opt-in
      `@at ?` wrappers into `bios.mw`, plus `devices.mw`, `keycodes.mw`, `oa32.mw`),
    - `bios/private/` — BIOS implementation organized by subject matter
      (`bios.mw` top-level Flash layout + absorbed `bios_flash.mw`, `ram.mw`
      whole-chip `scratch8`/`scratch9`/`dpram` map with typed driver `@static`s,
      `hw/`, `core/` with `clocks.mw` dissolving `bios_config.mw`, `drivers/`,
      `boot/`),
    - `dos/public/` — DOS client modules (`dos.mw` absorbing `dos_syscalls.mw`,
      `oaex.mw`, `dos_util.mw`),
    - `dos/private/` — resident DOS kernel implementation (`mw_dos.mw`,
      `dos_defs.mw`, `console.mw`, `prompt.mw`, `ui.mw`, `disk.mw`,
      `launch.mw`, `cmd.mw`, `syscall.mw`),
    - `dos/tools/` — `/dos/bin/*` utilities packaged in the DOS install bundle,
    - `lib/<name>/` — general libraries (one flat subdir per library, no
      `public/`/`private/` split inside `lib/<name>/`, entry `<name>.mw`),
    - `boot_images/<name>/` — non-DOS boot images (`hardware_demo`, `test_suite`, etc.),
    - `apps/<name>/` — standalone DOS executables not packaged with DOS,
    - `docs/helpfiles/` — centralized helpfiles (for GitHub browsing & `audit_helpfiles.py`).
  - Keep unit tests (`*_test.mw`) immediately adjacent to the source files
    they test (excluded from `/lib/` packaging).

## EXPLICIT_HEAP_STACK: Explicit Heap and Stack Control

Opt-in memory-management primitives that let Midway Plus programs stay 100%
bare-metal by default (zero runtime cost) or explicitly enable bounds-checked
stacks and ergonomic, type-safe heap / arena allocation.

### Settled Design
- **Explicit stack bounds library (`lib/stack/stack.mw`):**
  - `stack::set_bounds(start, end)` records the half-open stack memory region
    `[start, end)` (e.g., `stack::set_bounds(memmap::stack::start,
    memmap::stack::end)`) without moving `sp`, requires 4-byte aligned
    `start < end`, validates `start + 4 <= sp <= end` immediately (empty
    stack has `sp == end`), and writes a 4-byte canary word at `*start` so
    even transient overflows that returned before checking are caught.
  - `stack::soft_check() -> u32` (`@asm_fn` reading live `sp`) is a fast
    non-fatal check returning `0` when OK (or unregistered) and a non-zero
    status code on overflow (`sp < start + 4`), clobbered canary (`*start !=
    CANARY`), or underflow (`sp > end`)—used directly by Tier-1 unit tests.
  - `stack::check()` calls `soft_check()` and fails fatally on non-zero
    status: traps (`ebreak`) in BIOS/DOS, or invokes a fatal-exit handler
    returning cleanly to DOS in a DOS executable (via an optional fault
    callback defaulting to `ebreak`).
  - Zero compiler changes required; callers can invoke `stack::check()` at
    convenient checkpoints (deep recursion, main loops), and `heap::alloc` /
    `heap::free` call `stack::check()` automatically as a best-effort guard.
  - Optional future compiler flag `--stack-check` (auto-inserting bounds checks
    in `@fn` prologues) deferred to the end of the task list.
- **One-way implicit `*T -> *void` coercion (Midway Plus):**
  - Applies in all value-expecting contexts (function args, `let`/`=`
    assignment, `return`, `@static`/struct field initializers—naturally
    including array-to-`*T` decay) and in `==` / `!=` comparisons between `*T`
    and `*void` (both operand orders).
  - Continues to forbid implicit `*void -> *T`, implicit `fn(...) -> *void`
    (function pointers still require explicit `bitcast`), and `<, <=, >, >=`
    between mismatched pointer types. Eliminates any need for a `heapfree`
    keyword.
- **Explicit `<scope_path>::new` syntactic sugar (Midway Plus):**
  - Reserve `new` as an inner `@fn` keyword only (zero Midway Core impact);
    require an explicit scope/module qualifier (no bare `new(...)`, zero `@use`
    interaction).
  - Reject `T = void` (`[E712]`) and array types `T = [U; N]` (callers write
    `<scope_path>::new(U, N)`).
  - `<scope_path>::new(T)` -> `bitcast(*T, <scope_path>::alloc(sizeof(T)))`
    (returns `*T`).
  - `<scope_path>::new(T, count)` ->
    `bitcast(*T, <scope_path>::alloc(count * sizeof(T)))` (`count: u32`,
    supports both compile-time and runtime counts; returns `*T`).
  - Type-checks `<scope_path>::alloc` normally as `fn(u32) -> *void`—works
    identically for `heap::new(Node)`, `arena::new(Token, n)`, or any
    module/scope exposing `alloc(u32) -> *void`, with zero Midway Core changes.
- **Opt-in `lib/heap/heap.mw` library (Oasis32):**
  - `heap::init(start, end)`, `heap::alloc(bytes) -> *void` (4-byte aligned;
    `alloc(0)` returns `null`; fatal on OOM by default with a soft/testable
    `try_alloc` or OOM callback for tests), `heap::free(ptr: *void)` (null-safe;
    fatal trap/callback on corrupt or double-free). Imports `stack.mw` directly
    so `alloc`/`free` call `stack::check()` automatically.
  - v1 algorithm: **K&R-style address-ordered singly-linked free list** with
    first-fit splitting and immediate bidirectional coalescing. 4-byte
    allocated header (`size | ALLOC_BIT`), 8-byte minimum block (`next` stored
    in free payload), bounds/alignment/`ALLOC_BIT` validation on `free(ptr)` to
    guard against double-free or corrupt pointers. Pure `@at ?` library, 100%
    Tier-1 testable on `rv32_sim` (split, exact-fit, coalesce left/right/both,
    OOM, null/double-free).
- **Optional `@align <N>` decoration on scope declarations (Midway Core):**
  - Start-only alignment on scope headers: floating-start scopes (`name @at ?
    @align <N>`, `name @align <N>`, `name @at ..<end> @align <N>`) advance/pad
    `pc` to the next multiple of `<N>` before binding `scope::start` (default
    remains `@align 1` everywhere); explicit-start scopes (`@at <start>[..<end>]
    @align <N>`) assert `(start % N) == 0` (`[E407]` on violation).
  - Aggregate regions that need a word-multiple total size (e.g., `app` or
    word-zeroed `bss`) place an explicit trailing `@align 4` inside that scope.
- **Canonical unified `memmap` layout pattern (virtual memory-map diagram):**
  - Public `memmap` scopes live inline in `bios.mw` and `dos.mw` and expose
    *only* the memory callers are allowed to use:
    - `bios::memmap` (`user_ram @at 0x2000_0000..0x2007_2000`, `vram @at
      0x2007_2000..0x2008_0000` with typed `@static` framebuffer/text/OAM).
    - `dos::memmap` (`tpa @at 0x2001_0000..bios::memmap::user_ram::end`,
      hiding resident `dos_ram` from DOS executables).
  - BIOS and DOS use the same pattern privately (`internal_memmap` in
    `bios_ram.mw` for `flash`/`scratch8`/`scratch9`/`dpram`, avoiding `[E308]`
    with `@use bios::*; @use ram::*`; resident 64 KB `memmap` in `mw_dos.mw`
    and `tpa_scratch` in `dos_defs.mw`).
  - Style conventions settled during BIOS/DOS rollout: prefer scope properties
    (`dos::memmap::tpa::start`/`::end`/`::size`) over legacy `*_BASE`/`*_END`
    constants (`EXE_RAM_*` retired); avoid repeating hardcoded addresses in
    comments above `@at` scopes and use `@assert`s to document and enforce
    derived sizes and alignment invariants (e.g., `size == 392 * 1024`,
    `(end & 15) == 0`).
  - Downstream programs lay out their entire RAM window in a single
    `memmap @at dos::memmap::tpa::start..dos::memmap::tpa::end` scope
    sequencing `app { ... }`, `bss @align 4 { ... }`,
    `heap @at ..(dos::memmap::tpa::end - STACK_BUDGET) @align 4 {}`, and
    `stack @at ..dos::memmap::tpa::end {}`.
  - The output file displaces only `memmap::app` (`@inst oaex::exe_file(memmap::app, main::entry)`),
    so the emitted payload and virtual RAM regions come from one single source of
    truth, with compile-time `[E404]` / `@assert memmap::heap::size >= MIN_HEAP`
    overflow checks.
  - Startup binds `stk::set_bounds(memmap::stack::start, memmap::stack::end)`
    (safely pinning the stack window regardless of `argv` size at `tpa::end`)
    and `heap::init(memmap::heap::start, memmap::heap::end)`.
- **Non-goal:** `stacknew` / `alloca` dropped (fixed-size stack objects already
  work via `let x: T;`; runtime-sized `alloca` would require frame-pointer mode
  and isn't worth the complexity).

### Tasks
- [x] **Midway Plus implicit `*T -> *void` coercion & `<scope>::new(T [, count])`:**
  - Spec in `midway/helpfiles/midway-plus.txt` (one-way `*T -> *void` in value
    contexts + `==`/`!=`, inner `@fn` reserved keyword `new`, and explicit
    `<scope>::new` lowering rules).
  - Add conformance tests in `midway/tests/` (single object, runtime count,
    multiple allocators in one file, type errors on missing/mismatched `alloc`
    and `void`/array `T`, implicit `*T -> *void` in args/assign/return/`==`/`!=`
    and rejected `*void -> *T` and `fn_ptr -> *void`).
  - Implement in `midway/python/midway_plus/`.
- [x] **Midway Core optional `@align <N>` decoration on scope declarations:**
  - Spec in `midway/helpfiles/midway-core.txt` (`@at ? @align <N>` / anchored
    scope alignment semantics and `@place` behavior).
  - Add conformance tests in `midway/tests/`.
  - Implement in `midway/python/midway_core/`.
- [x] **Oasis32 `lib/stack/stack.mw` & Tier-1 unit tests (`stack_test.mw`):**
  - Implement `stack::set_bounds(start, end)` (half-open `[start, end)` with
    `*start` canary), `stack::soft_check() -> u32` (overflow, underflow,
    canary clobber; 0 when unregistered), fatal `stack::check()` (BIOS/DOS trap
    vs. DOS-exe clean fatal exit), and `stack::used()`/`stack::avail()` +
    host/hardware Tier-1 tests.
- [x] **Oasis32 `lib/heap/heap.mw` & Tier-1 unit tests (`heap_test.mw`):**
  - Implement K&R address-ordered coalescing free-list allocator calling
    `stack::check()` as a best-effort guard in `alloc`/`free`, fatal default
    on OOM/corrupt-free + soft/testable variants + host/hardware Tier-1 tests.
- [x] **Standardize BIOS & DOS on public/internal `memmap` scopes (bit-for-bit verified):**
  - Wrap public `user_ram`/`vram` inside `bios::memmap` in `include/midway/bios.mw`
    and add `dos::memmap::tpa` (derived from `bios::memmap::user_ram::end`) in
    `include/midway/dos.mw`.
  - Wrap BIOS private `flash`/`scratch8`/`scratch9`/`dpram` inside
    `internal_memmap` in `internal/bios/include/bios_ram.mw` (anchoring
    `scratch8` at `bios::memmap::vram::end`).
  - Convert resident DOS (`disks/dos/mw_dos.mw` + `dos_defs.mw` `tpa_scratch`)
    and all existing Oasis32 callers to the new `memmap` paths and verify
    100% SHA-256 bit-for-bit identical output binaries (`mw_bios.bin`,
    `mw_dos_kernel`, `mw_dos`, `mw_test_suite`, `mw_cls`, `mw_hello_world`)
    plus 30/30 host Tier-1 runs.
- [ ] **Adopt unified `memmap` layout in representative Oasis32 programs:**
  - Convert representative DOS executables / boot images (`cls.mw`,
    `hello_world.mw`, `mw_test_suite.mw`) to the unified `memmap` pattern
    (`memmap::app`, `memmap::bss`, `memmap::heap`, `memmap::stack` with
    trailing `@align 4` inside `app`/`bss` where needed, `@assert`s for
    headroom/sizes, and `stk::set_bounds`/`heap::init` where applicable).
  - Verify all builds + `run_mw_tests.py` + hardware `mw_test_suite`.
- [ ] **(Optional / Future) Compiler `--stack-check` prologue bounds checking:**
  - Automatically emit `stack::check()` (or inline `sp` bounds check) in `@fn`
    prologues when `--stack-check` is enabled.
