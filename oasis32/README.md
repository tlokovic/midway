# Midway on Oasis32

Native bare-metal `RV32IMAC` implementation of Midway targeting Oasis32 DOS
(392 KB TPA, `OAFS` streaming I/O).

## Architecture
- **Two-stage pipeline (`mwc` -> `.core.mw` -> `mwa`):**
  - `mwa` (Midway Core assembler, ~25–45 KB): streams `.mw` / `.core.mw`
    from `OAFS` via `lib/bufio` (single shared `oafs_disk` per writable
    volume) and emits `@output` binaries.
  - `mwc` (Midway Plus front-end, ~55–70 KB): type-checks and lowers `.mw`
    into `/tmp/<name>.core.mw` (with `@line` tags) and chains to `mwa` via
    `/tmp/cmdqueue`, giving each stage the full 392 KB TPA.
- **Sidecar error text (`/lib/midway/errors.txt`):** Copy of `../errors.txt`,
  scanned only on error so message strings consume zero resident TPA RAM.
- **Bootstrapping:** Written in Midway itself, cross-compiled on the host
  using `../python/`, verified against `../tests/*.mwtest` on hardware, and
  self-hosted on Oasis32.
