# Template substitution plan

This folder holds the source material the orchestrator renders into a
freshly-forked `<basename>-decompiled` repository. Files fall into three
classes:

1. **Verbatim** — copied byte-for-byte, never parameterized, never edited.
2. **Parameterized** — rendered by replacing `@@NAME@@` tokens (literal
   `@@`-delimited, never `{{ }}`) with per-target values.
3. **Reference only** — kept for porting; not shipped into the fork as-is.

Token replacement is a plain string replace (`str.replace`), applied to a
working copy of each `*.template` file. Tokens that do not appear in a given
file are simply ignored for that file.

## Files

| file | class | notes |
|------|-------|-------|
| `DecompileDump.py` | verbatim | Ghidra Jython 2.7 postScript. Copy unchanged into the fork's `scripts/`. Never modify or port. |
| `LICENSE` | verbatim fallback | bundled Apache-2.0 full text. At deploy time the orchestrator OVERRIDES this with the upstream's own license text (fetched via `gh api repos/<upstream>/license`); the bundled copy is only a fallback when the fetch fails (warns for non-Apache upstreams). |
| `gitignore` | verbatim | becomes the fork's `.gitignore`. |
| `process.sh.reference` | reference only | the existing single-target bash pipeline; the source ported into `process.py.template`. NOT shipped. |
| `process.py.template` | parameterized | the ported Py3 decompile pipeline. Becomes `scripts/process.py`. |
| `process.yml.template` | parameterized | `actions` driver only (optional/caveated). Becomes `.github/workflows/process.yml`. |
| `README.md.template` | parameterized | generated-repo readme. Becomes `README.md`. |
| `NOTICE.template` | parameterized | derivative-work attribution naming the upstream's license. Becomes `NOTICE`. |

Naming convention: every file the orchestrator renders carries a `.template`
suffix that is stripped on output (`process.py.template` → `scripts/process.py`).
Verbatim files have no suffix and are copied as-is (`gitignore` → `.gitignore`
is the one rename). `process.sh.reference` is the porting source and ships
nowhere.

## Tokens

| token | meaning | example (esp-phy-lib) |
|-------|---------|------------------------|
| `@@OUTPUT_NAME@@` | fork / repo name | `esp-phy-lib-decompiled` |
| `@@UPSTREAM_REPO@@` | `owner/name` of the upstream | `espressif/esp-phy-lib` |
| `@@UPSTREAM_NAME@@` | upstream basename | `esp-phy-lib` |
| `@@UPSTREAM_URL@@` | upstream clone URL | `https://github.com/espressif/esp-phy-lib.git` |
| `@@COPYRIGHT_HOLDER@@` | upstream copyright holder (for headers/NOTICE) | `Espressif Systems` |
| `@@TARGET_GLOB@@` | glob (relative to upstream root) selecting blob archives | `esp32c3/*.a` |
| `@@OUTPUT_DIR@@` | tree root for the decompiled `.c` | `esp32c3/libphy` |
| `@@BRANCH@@` | orphan branch carrying the decompiled source (becomes the fork's default; `master` stays the upstream mirror) | `decompiled` |
| `@@UPSTREAM_SPDX@@` | upstream SPDX id detected in preflight | `Apache-2.0` |
| `@@UPSTREAM_LICENSE_NAME@@` | human-readable upstream license (for header/NOTICE/README prose); vendor-agnostic, falls back to the SPDX id | `Apache License 2.0` |

## Computed at runtime by `process.py` (NOT `@@`-tokens)

These vary per blob / per commit and are resolved by the pipeline itself,
not by template substitution:

- **blob discovery** — `process.py` globs `@@TARGET_GLOB@@` against the
  upstream checkout; there may be several `.a` files, not one fixed
  `TARGET_FILE`.
- **per-blob output subdir** — derived from each archive's path
  (`<dir>/<stem>/<member>/<function>.c`), generalizing the reference's
  single `OUTPUT_DIR`.
- **Ghidra processor** — detected per blob via `readelf -h` (RISC-V →
  `RISCV:LE:32:default`; Xtensa → skipped, no bundled module),
  overridable with `--ghidra-processor`. NOT a template token.
- **committer identity** — hardcoded in `process.py` to
  `blobmaster` / `blobmaster.crux120@passmail.net`; commit author/date
  stamped from each upstream commit's date. (The reference bash leaves
  committer config to the workflow; the port must set it itself.)
- **per-commit metadata** — sha, date, subject — read from upstream git.

## `process.yml` specifics (actions driver)

- `GHIDRA_VERSION` / `GHIDRA_BUILD_DATE` stay pinned (currently `11.3.2` /
  `20250415`).
- committer step must be changed from `auto-decompile` to the hardcoded
  `blobmaster` identity (see above).
- the workflow triggers on `workflow_dispatch` only — no `schedule:`/`cron`.
  Scheduled workflows are disabled-by-default on forks (and auto-disable
  after 60 days idle), so cron is not a working keep-current mechanism;
  draining/updates happen via repeated manual dispatch. This file ships
  only when `--driver actions` is selected.
- invocation changes from `./scripts/process.sh` to the ported
  `python3 scripts/process.py`.
