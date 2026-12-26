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

*(Completed milestones pruned: `STAGE1_CORE`, `STAGE2_PLUS`, and `STAGE2_5_OASIS32_PORT` are complete. Oasis32 repo reorganization and `gas`/`ld` retirement are now tracked in `Oasis32/TASKS.md` under `REORGANIZE_REPO_AROUND_MIDWAY`.)*

---

## FILE_MANAGEMENT: Self-Describing Modules, Path Resolution & Parallel Build Trees

Prerequisite for `OASIS32_NATIVE_MIDWAY`: make `.mw` programs self-describing build units with zero `-I` scaffolding and identical source/build layout on host and Oasis32.

### Tasks
- [ ] **`.mw` / `.mwi` module split & static `@output` (`helpfiles/`, `errors.txt`, `python/`, `tests/`):**
  - **File-role distinction (case-sensitive extensions):**
    - Entry points must end in `.mw` (including lowered `.core.mw`), cannot be `@import`ed, and must declare `>= 1` `@output` (`[E416]`).
    - Importable modules must end in `.mwi` (explicit extension in `@import "foo.mwi"`), cannot be passed as the CLI entry point, and are prohibited from containing `@output` (`[E415]`).
    - Wrong extension on entry or `@import` is `[E311]`.
    - Make `@output` strictly static (file top-level only, forbidden inside `@if` and `@tmpl` `[E501]`, matching `@import`) so the entire file I/O graph is statically discoverable without constant evaluation.
- [ ] **Strict `@import` & `@incbin` path resolution & library search path (`MIDWAY_PATH`):**
  - Paths starting with `./` or `../` resolve **relative to the containing file's directory first**, and if not found (and inside a `SOURCEROOT` tree with the normalized path staying within `<src_root>`), fall back to the containing file's corresponding directory under `<src_root>/build/` (allowing `./` and `../` references to generated `.mwi` or binary artifacts without cluttering the source tree). Never searches library paths.
  - Paths starting with `/` resolve as **absolute paths** (never searching library paths).
  - Bare paths (no leading `./`, `../`, or `/`, e.g. `"oafs.mwi"`, `"bios/bios.mwi"`, `"dos/default.font"`) resolve **strictly via the library search path** (never checking the containing file's directory).
  - On Oasis32 (`mwa`/`mwc`), built-in default search path is `/lib`, then `/dos/lib`. On host (`mw_core.py`/`mw_plus.py`), read `MIDWAY_PATH` env var (OS path-list separator) with optional `-I` prepended for overrides.
- [ ] **Parallel build tree via `SOURCEROOT` sentinel (default `--out-dir`):**
  - When `--out-dir` is not explicitly passed, walk upward from `dirname(entry.mw)` looking for a `SOURCEROOT` sentinel file.
  - If found at `<src_root>`, resolve relative `@output` paths against `<src_root>/build/<rel_dir>` (creating directories as needed); otherwise default to `dirname(entry.mw)`.
  - Explicit `--out-dir` always overrides. In two-stage `mw_plus`/`mwc`, resolve `SOURCEROOT` from the original `entry.mw` before invoking Stage B (`mw_core`/`mwa`).
- [ ] **Migrate tests & downstream repos:** Update `midway/tests/*.mwtest` fixtures, `Oasis32` (tracked in `Oasis32/TASKS.md` under `REORGANIZE_REPO_AROUND_MIDWAY`), and `itty/oasis32`.

---

## BUILD_GRAPH_PROCESSING: Self-Describing Pull-Based Build System (`p` & `.p`)

Build on `FILE_MANAGEMENT` to eliminate separate build specifications
(`CMakeLists.txt`, `Makefile`, etc.) in favor of self-describing, flagless
processable files orchestrated by a generic pull-based driver (`process`,
invoked as `p` on Oasis32).

### Architecture & Invariants
- **Flagless, self-describing build units:** Every processable file (`.mw`,
  `.p`, future compilers/transformers) is invoked simply as `<tool> <file>`
  with zero build-system flags; build variants/flavors are distinct top-level
  entry points rather than flag permutations. Ambient context comes from
  `SOURCEROOT`, parallel `build/` trees, and standard library search paths.
- **Extension-to-tool registry & uniform protocol:** A registry maps file
  extensions to their processing tool. Every registered tool supports:
  - **Process:** `<tool> <file>` — runs the build/transformation.
  - **Inspect (`--depfile` or similar):** statically reports three path sets
    without doing build work:
    - **Precursors (`PRE`):** ordered list of other *processable files* that
      must be processed before this file runs.
    - **Inputs (`IN`):** files the tool will read when it runs (used for
      staleness checks).
    - **Outputs (`OUT`):** files the tool will produce (resolved into
      `<SOURCEROOT>/build/<rel_dir>`).
  - **Tolerance for not-yet-generated inputs:** During `--depfile`, if a file
    declares precursors and an `@import`/`@incbin` target does not yet exist,
    still emit `PRE` (marking `IN` incomplete/unresolved) rather than
    hard-failing, so `p` can run precursors first and re-query afterward.
- **Midway `@pre` directive:** Add an ordered, strictly static top-level
  `@pre "<path>"` directive (forbidden inside `@if`/`@tmpl`, matching
  `@import` and `@output`) declaring precursors to process before the `.mw`
  file. Uses the same dual-root path resolution as `@import`/`@incbin` (source
  dir relative to the containing file first, falling back to the corresponding
  directory under `<SOURCEROOT>/build/`).
- **`.p` declarative wrapper files:** Lightweight shell scripts with enough
  metadata to participate in the same `PRE`/`IN`/`OUT` protocol (parsed
  directly in-process by `p`, avoiding extra spawns):
  - `PRE:` ordered precursor(s) (dual-root lookup).
  - `IN $var:` input(s) (dual-root lookup, bound to `$var`).
  - `OUT $var:` output(s) (resolved into the parallel `build/` dir,
    auto-creating parent directories, and bound to `$var` so `CMD:` stays
    location-independent).
  - `CMD:` command(s) to run once precursors have completed.
  - **Generated tools:** Codegen binaries built from `.mw` are wrapped by a
    `.p` file (`PRE: codegen.mw`, `IN $gen: codegen`, `OUT $out: gen.mwi`,
    `CMD: ...`) rather than requiring arbitrary executables to implement
    `--depfile`.
  - **Phony / aggregator targets:** A `.p` file with zero `OUT:` entries runs
    `CMD:` unconditionally (if present) or acts as a pure dependency-grouping
    target (if `CMD:` is omitted).
- **Generic driver (`p`) with phased elaboration:** Even when each individual
  file's metadata is statically discoverable, the full graph may be dynamic
  (e.g., a precursor generating an `.mwi` with transitive `@import`s, or
  generating another precursor). `p` elaborates lazily in two phases per node:
  1. Inspect node -> if unvisited precursors exist, process them in order
     before finalizing the node's full `IN` set.
  2. Re-inspect after precursors complete -> check `all(exists(OUT))` and
     `min(mtime(OUT)) > max(mtime(IN))` -> run `<tool> <file>` if stale.
  - **Rebuild semantics:** Precursors trigger downstream rebuilds indirectly
    via updated `IN` file timestamps (avoiding unnecessary cascades when
    outputs are unchanged).
  - **Graph safety:** Track `visited` (deduplicating diamonds) and an `active`
    stack (detecting cycles cleanly).
- **Oasis32 single-residency execution via `/tmp/cmdqueue` front-insertion:**
  - Extend DOS `/tmp/cmdqueue` to support **front-insertion (prepend)** of a
    command block ahead of pending queued commands (a continuation stack /
    trampoline on disk), plus **abort-on-error** (any non-zero exit flushes
    `/tmp/cmdqueue` immediately).
  - Benefits both `mwc -> mwa` chaining (keeping `mwa` immediately after `mwc`
    inside multi-step queues) and `p`'s recursive continuations (e.g.,
    prepending `<tool> --depfile target -o /tmp/p_deps` +
    `p --resume target /tmp/p_deps`, and `p --sub P1` + `p --sub P2` +
    `p --sub target`).
  - Top-level `p <target>` resets `/tmp/p_state` (`visited`/`active`);
    `--sub`/`--resume` invocations read/update it so aborted builds never
    poison subsequent runs.

### Open Questions to Settle Before Implementation
- Exact `--depfile` output format (structured `PRE`/`IN`/`OUT` manifest vs.
  compatibility with Make/Ninja `.d` files).
- Host vs. Oasis32 portability strategy for `.p` `CMD:` lines (Oasis32-native,
  portable command subset, or platform-specific `.p` variants).
- OasisFS `mtime` granularity (`>` vs. `>=` / restat behavior when two fast
  steps finish within the same timestamp tick).
- Interaction with standalone `mwc`/`mwa` built-in dirty checking (tracked in
  `POLISH`).

### Tasks
- [ ] **Spec `@pre` & `--depfile` protocol (`helpfiles/`, `errors.txt`, `tests/`):**
  - Specify `@pre` syntax, static-only rules, dual-root resolution, and
    `--depfile` manifest format (including unresolved-input tolerance when
    precursors are present).
- [ ] **Implement `@pre` & `--depfile` in Midway (`python/`, `oasis32/`):**
  - Support `@pre` and structured `--depfile` in `mw_plus`/`mw_core` and
    native `mwc`/`mwa`.
- [ ] **Extend Oasis32 DOS `/tmp/cmdqueue`:**
  - Add front-insertion (prepend block) and abort-on-non-zero-exit queue
    flushing in Oasis32 DOS.
- [ ] **Spec & implement `.p` format, tool registry, and `process` (`p`) driver:**
  - Implement host (`process.py`) and native Oasis32 (`p`) drivers with
    extension registry, `.p` parser, phased precursor elaboration,
    `/tmp/p_state` cycle/diamond tracking, and continuation scheduling.

---

## OASIS32_NATIVE_MIDWAY: Native Oasis32 Compiler & Self-Hosting (`oasis32/`)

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

- [ ] **Built-in dirty checking & `-f` / `--force` (`mw_core`, `mw_plus`, `mwa`, `mwc`):**
  - Default behavior: fast syntactic pre-scan of `entry.mw` and transitive `@import`s (skipping `@fn`/`@asm_fn` bodies) to collect all inputs (`entry`, `@import`, literal `@incbin`) and `@output`s, with conservative fallback to full build on non-literal or missing `@incbin`.
  - If all `@output` files exist and `min(mtime(outputs)) > max(mtime(inputs))`, print `<entry>: Nothing to do` and exit `0`.
  - Add `-f` / `--force` to bypass dirty checking; `--emit-core` and `--emit-expanded` implicitly bypass dirty checking; if `--depfile` is missing/stale, fall through to rebuild.
  - Keep `--depfile` as standard Make/Ninja `.d` format for now (defer any `--print-deps` dry-run format until `build.py`).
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

---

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
