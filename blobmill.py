#!/usr/bin/env python3
"""blobmill — turn a permissively-licensed binary-blob upstream into a GitHub
repository of per-function decompiled C source, in one invocation.

Given an upstream such as ``espressif/esp-phy-lib``, blobmill forks it on
GitHub (keeping the upstream's ``master`` intact as a real mirror), creates a
parentless **orphan ``decompiled`` branch** carrying the pipeline scaffold, sets
that branch as the fork's default, and lets **GitHub Actions** generate the
per-function ``.c`` on it (one commit per upstream blob change, authored on the
upstream commit's date, committed by ``blobmaster``). The "forked from …"
banner is the provenance and non-affiliation signal; the ``-decompiled`` suffix
marks the derivative.

Standard library only — no third-party packages.

Driver modes
------------
local   (default) a throwaway PRE-CHECK: decompile a temp clone of the upstream
        with the Pi's local Ghidra, run the no-churn idempotency check (a second
        identical pass must rewrite zero ``.c``), report, then delete everything.
        No fork, no push, no GitHub touch — pure validation.
actions production: fork the upstream (``master`` preserved) → create the orphan
        ``decompiled`` branch with the scaffold only → set it default → enable
        Actions → dispatch ``process.yml``. GitHub's runner then decompiles and
        commits the ``.c`` on ``decompiled``; ``master`` is never written.
patch-workflow
        surgical: re-render ONLY the Actions workflow file(s) from the current
        template and lay them down as one ordinary additive commit on an
        existing fork's ``decompiled`` branch (e.g. to roll out a template
        change like the daily cron) — never forks, never resets, never rewrites
        any ``.c`` or writes ``master``. Aborts if the render would touch
        anything outside ``.github/workflows/``.

``--dry-run`` runs preflight and template rendering only: it forks nothing,
runs no Ghidra, and pushes nothing.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

# SPDX identifiers permitted past the license gate without --license-override.
LICENSE_ALLOWLIST = (
    "Apache-2.0",
    "MIT",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "ISC",
    "0BSD",
    "Unlicense",
    "CC0-1.0",
)

# Hardcoded committer identity for every generated-repo commit. The author and
# author-date are stamped from each upstream commit; only the committer is
# fixed.
COMMITTER_NAME = "blobmaster"
COMMITTER_EMAIL = "blobmaster.crux120@passmail.net"

# Message for the single orphan seed commit that resets a fork's content to the
# rendered scaffold. The decompile history (one commit per upstream blob change,
# authored on the upstream date) is layered on top of this base by the driver.
SEED_COMMIT_MESSAGE = "blobmill: reset fork to decompiled-source scaffold"

# Message for the additive ``--driver patch-workflow`` commit that re-renders
# only the GitHub Actions workflow file(s) on an existing fork's decompiled
# branch (e.g. to add the daily cron) without rewriting any decompiled ``.c``.
WORKFLOW_PATCH_MESSAGE = "blobmill: patch workflow (add daily cron)"

# Default glob (relative to the upstream root) selecting blob archives: every
# .a in any top-level subdirectory.
DEFAULT_BLOB_GLOB = "*/*.a"

# Default name of the orphan branch that carries the decompiled source. The
# fork's ``master`` is left as the upstream mirror; this parentless branch holds
# the scaffold + per-function ``.c`` and becomes the fork's default branch.
DEFAULT_BRANCH = "decompiled"

# Ghidra processor spec for RISC-V 32-bit little-endian ELF objects — the only
# ESP architecture with a bundled Ghidra processor. Xtensa (and anything else
# without a stock Ghidra processor) detects to None and is routed to M-ALT.
RISCV_PROCESSOR = "RISCV:LE:32:default"

# Where ``--dry-run`` renders the scaffold for inspection. A fixed, predictable
# location (cleared per target on each run) so an operator can diff the output;
# nothing here is ever pushed.
DRY_RUN_DIR = "/tmp/blobmill_dryrun"

# Repo-root-relative directory in the generated fork that holds the decompiled
# tree (``<OUTPUT_DIR>/<archive-stem>/<member>/<function>.c``). A single fixed
# root since the default glob can span several archives.
OUTPUT_DIR_NAME = "decompiled"

# Templates folder shipped alongside this module.
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

# Scaffold rendered into every fork, regardless of driver:
#   (source filename, destination path relative to repo root, verbatim?)
# Non-verbatim files carry a ``.template`` suffix that is stripped on output and
# undergo ``@@TOKEN@@`` substitution; verbatim files are copied byte-for-byte.
SCAFFOLD_FILES = (
    ("README.md.template", "README.md", False),
    ("NOTICE.template", "NOTICE", False),
    ("process.py.template", "scripts/process.py", False),
    ("LICENSE", "LICENSE", True),
    ("gitignore", ".gitignore", True),
    ("DecompileDump.py", "scripts/DecompileDump.py", True),
)

# Additional scaffold shipped only for ``--driver actions``.
ACTIONS_FILES = (
    ("process.yml.template", ".github/workflows/process.yml", False),
)

# The workflow that the actions driver dispatches (and that GitHub's runner
# executes to generate the .c). Matches the ACTIONS_FILES destination basename.
WORKFLOW_FILE = "process.yml"

# Matches any residual ``@@TOKEN@@`` left after substitution (a render bug).
_TOKEN_RE = re.compile(r"@@[A-Z_]+@@")

# Human-readable license names keyed by SPDX id, used to render upstream-license
# prose in the generated artifacts (header, NOTICE, README). Covers the
# permissive allowlist; an unmapped id falls back to the SPDX id itself so the
# tool stays vendor-agnostic for any upstream that clears the gate.
SPDX_LICENSE_NAMES = {
    "Apache-2.0": "Apache License 2.0",
    "MIT": "MIT License",
    "BSD-2-Clause": "BSD 2-Clause License",
    "BSD-3-Clause": "BSD 3-Clause License",
    "ISC": "ISC License",
    "0BSD": "BSD Zero Clause License",
    "Unlicense": "The Unlicense",
    "CC0-1.0": "Creative Commons Zero v1.0 Universal",
}


def license_display_name(spdx_id):
    """Map an SPDX id to a human-readable license name (vendor-agnostic).

    Falls back to the SPDX id, then to a generic phrase, so prose never bakes in
    a specific vendor's license when the upstream uses something else.
    """
    if spdx_id and spdx_id in SPDX_LICENSE_NAMES:
        return SPDX_LICENSE_NAMES[spdx_id]
    return spdx_id or "an unspecified license"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def parse_args(argv=None):
    """Parse command-line arguments into a namespace.

    Mirrors the "Inputs" contract: a required ``--upstream-repo`` plus the
    blob glob, output name, driver, and the optional license/reset/dry-run
    switches.
    """
    parser = argparse.ArgumentParser(
        prog="blobmill",
        description=(
            "Fork a permissively-licensed binary-blob upstream and reset the "
            "fork to per-function decompiled C source."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--upstream-repo",
        required=True,
        metavar="OWNER/REPO",
        help="upstream GitHub repository, e.g. espressif/esp-phy-lib",
    )
    parser.add_argument(
        "--blob-glob",
        default=DEFAULT_BLOB_GLOB,
        metavar="GLOB",
        help="glob (relative to the upstream root) selecting blob archives "
             "(default: %(default)s)",
    )
    parser.add_argument(
        "--output-name",
        default=None,
        metavar="NAME",
        help="fork / repo name (default: <upstream-basename>-decompiled)",
    )
    parser.add_argument(
        "--driver",
        choices=("local", "actions", "patch-workflow"),
        default="local",
        help="where decompilation runs: local (throwaway pre-check), actions "
             "(fork + dispatch), or patch-workflow (re-render only the "
             "workflow file onto an existing fork's branch as one additive "
             "commit, no .c rewrite) (default: %(default)s)",
    )
    parser.add_argument(
        "--description",
        default=None,
        metavar="TEXT",
        help="optional repository description set on the fork",
    )
    parser.add_argument(
        "--ghidra-processor",
        default=None,
        metavar="SPEC",
        help="force a Ghidra processor (e.g. RISCV:LE:32:default) instead of "
             "auto-detecting per blob from its ELF header",
    )
    parser.add_argument(
        "--license-override",
        action="store_true",
        help="proceed even if the upstream license is not on the permissive "
             "allowlist",
    )
    parser.add_argument(
        "--reset",
        action="store_true",
        help="if the fork already exists, re-orphan-reset its content "
             "(never deletes the repository)",
    )
    parser.add_argument(
        "--branch",
        default=DEFAULT_BRANCH,
        metavar="NAME",
        help="orphan branch carrying the decompiled source; becomes the "
             "fork's default branch. master is left as the upstream mirror "
             "(default: %(default)s)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preflight and render templates only; fork/decompile/push "
             "nothing",
    )
    return parser.parse_args(argv)


def default_output_name(upstream_repo):
    """Return the default fork name ``<basename>-decompiled`` for an upstream.

    e.g. ``espressif/esp-phy-lib`` -> ``esp-phy-lib-decompiled``.
    """
    basename = upstream_repo.rstrip("/").split("/")[-1]
    return "{}-decompiled".format(basename)


# --------------------------------------------------------------------------- #
# Preflight / license gate
# --------------------------------------------------------------------------- #

class PreflightError(Exception):
    """Raised when a preflight check fails; ``main`` reports it and exits
    non-zero without performing any mutating action."""


def check_upstream_license(upstream_repo):
    """Return the upstream's SPDX license id via the GitHub API.

    Queries ``gh api repos/<owner/repo> --jq .license.spdx_id``. Returns the
    SPDX string (possibly ``"NOASSERTION"`` or empty when GitHub cannot
    determine one). Raises ``PreflightError`` on a failed API call (e.g. ``gh``
    not authenticated or the upstream inaccessible).
    """
    cmd = ["gh", "api", "repos/{}".format(upstream_repo),
           "--jq", ".license.spdx_id"]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        raise PreflightError(
            "could not run `gh` (is the GitHub CLI installed?): {}".format(exc))
    if result.returncode != 0:
        raise PreflightError(
            "`gh api repos/{}` failed (rc={}): {}".format(
                upstream_repo, result.returncode, result.stderr.strip()))
    return result.stdout.strip()


def fetch_upstream_license_text(upstream_repo):
    """Return the upstream's actual license text, or ``None`` if unavailable.

    Queries ``gh api repos/<owner/repo>/license --jq .content`` (base64) and
    decodes it, so the generated repo ships the upstream's own license rather
    than an assumed one. Returns ``None`` (rather than raising) on any failure
    so the caller can fall back to the bundled text; the SPDX gate has already
    run by this point, so a missing license *file* is not fatal.
    """
    import base64

    cmd = ["gh", "api", "repos/{}/license".format(upstream_repo),
           "--jq", ".content"]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    b64 = result.stdout.strip()
    if not b64:
        return None
    try:
        return base64.b64decode(b64).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return None


def evaluate_license(spdx_id, override=False):
    """Decide whether an upstream SPDX license clears the permissive gate.

    Pure decision function (no I/O). Returns ``(ok, message)``:

    * a license on :data:`LICENSE_ALLOWLIST` always passes (``ok=True``);
    * anything else (including ``"NOASSERTION"`` or empty) is refused unless
      ``override`` is set, in which case it passes but the message flags it.

    The message is suitable for logging on pass and for the refusal text on
    failure.
    """
    shown = spdx_id if spdx_id else "<none>"
    if spdx_id in LICENSE_ALLOWLIST:
        return True, "license {} is on the permissive allowlist".format(spdx_id)
    if override:
        return True, ("license {} is NOT on the permissive allowlist, but "
                      "--license-override was given; proceeding".format(shown))
    return False, ("upstream license {} is not on the permissive allowlist "
                   "({}); refusing without --license-override".format(
                       shown, ", ".join(LICENSE_ALLOWLIST)))


def preflight(args, output_name):
    """Validate everything before any mutating action.

    Checks, in order: the license gate (SPDX on the allowlist, or
    ``--license-override``); ``gh`` is authenticated and the upstream is
    accessible (both exercised by the license query); the blob glob matches at
    least one archive; per-blob arch detection finds at least one blob with a
    bundled Ghidra processor. If zero decompilable blobs are found, the target
    is routed to M-ALT (reported, not forked) without running Ghidra.

    Raises :class:`PreflightError` on any failed check. Returns a structure
    describing the discovered blob set and per-blob processor decisions.
    """
    # --- License gate ----------------------------------------------------- #
    spdx_id = check_upstream_license(args.upstream_repo)
    ok, message = evaluate_license(spdx_id, args.license_override)
    if not ok:
        raise PreflightError(message)
    print("preflight: {}".format(message))

    # --- Blob discovery + per-blob arch detection ------------------------- #
    # Shallow-clone the upstream and inspect every archive matched by the glob.
    # No mutation happens here; the clone is a throwaway in a temp directory.
    work = tempfile.mkdtemp(prefix="blobmill-upstream-")
    clone_dir = os.path.join(work, "upstream")
    try:
        clone_upstream(args.upstream_repo, clone_dir)
        blobs = discover_blobs(clone_dir, args.blob_glob,
                               override=args.ghidra_processor)
    finally:
        _rmtree(work)

    if not blobs:
        raise PreflightError(
            "no blob archives matched glob {!r} under {}".format(
                args.blob_glob, args.upstream_repo))

    decompilable = [b for b in blobs if b["decompilable"]]
    for blob in blobs:
        print("preflight: blob {} -> {}".format(
            blob["path"], blob["processor"] or "no bundled processor (skip)"))

    if not decompilable:
        # M-ALT short-circuit: every matched blob is an architecture with no
        # bundled Ghidra processor (e.g. all-Xtensa). Report and do not fork.
        raise PreflightError(
            "no decompilable blobs: all {} matched archive(s) target an "
            "architecture with no bundled Ghidra processor (route to M-ALT)"
            .format(len(blobs)))

    print("preflight: {} of {} blob(s) decompilable; fork target {}".format(
        len(decompilable), len(blobs), output_name))
    # Fetch the upstream's own license text so the generated repo ships it
    # verbatim (vendor-agnostic) rather than an assumed Apache-2.0 file. Failure
    # is non-fatal: render_templates falls back to the bundled text.
    license_text = fetch_upstream_license_text(args.upstream_repo)
    if license_text is None:
        print("preflight: could not fetch upstream license text; will fall "
              "back to the bundled LICENSE")

    return {
        "spdx_id": spdx_id,
        "license_text": license_text,
        "output_name": output_name,
        "blobs": blobs,
        "decompilable": decompilable,
    }


def _rmtree(path):
    """Recursively remove a directory tree, ignoring errors (stdlib-only).

    A small wrapper over :func:`shutil.rmtree` kept local so the import stays
    near its single use.
    """
    import shutil
    shutil.rmtree(path, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Processor detection
# --------------------------------------------------------------------------- #

_MACHINE_RE = re.compile(r"^\s*Machine:\s*(.+?)\s*$")


def _elf_machine(elf_path):
    """Return the ELF header ``Machine:`` string for ``elf_path`` (or None).

    Reads ``readelf -h``. Returns None if the file is not an ELF object or
    ``readelf`` cannot parse it.
    """
    cmd = ["readelf", "-h", elf_path]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        raise PreflightError(
            "could not run `readelf` (is binutils installed?): {}".format(exc))
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        match = _MACHINE_RE.match(line)
        if match:
            return match.group(1)
    return None


def detect_processor(elf_path, override=None):
    """Return the Ghidra processor spec for one ELF object, or None.

    Reads the ELF header (``readelf -h``). A RISC-V machine maps to
    :data:`RISCV_PROCESSOR`. Architectures with no bundled Ghidra processor
    (e.g. Tensilica Xtensa) return ``None`` and are skipped. A non-empty
    ``override`` short-circuits detection and is returned verbatim.
    """
    if override:
        return override
    machine = _elf_machine(elf_path)
    if machine and "RISC-V" in machine:
        return RISCV_PROCESSOR
    return None


def detect_blob_processor(blob_path, override=None):
    """Return the Ghidra processor spec for a ``.a`` archive blob, or None.

    Extracts a single representative object member (``.o`` or ``.obj`` — ESP
    archives built through the IDF use ``*.c.obj`` naming) into a temporary
    directory and runs :func:`detect_processor` on it (every member of an ESP
    blob shares one architecture). A non-empty ``override`` short-circuits
    extraction. Returns None for an archive with no ELF object members.
    """
    if override:
        return override
    try:
        listing = subprocess.run(["ar", "t", blob_path], stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        raise PreflightError(
            "could not run `ar` (is binutils installed?): {}".format(exc))
    if listing.returncode != 0:
        return None
    member = None
    for name in listing.stdout.splitlines():
        if name.strip().endswith((".o", ".obj")):
            member = name.strip()
            break
    if member is None:
        return None
    tmp = tempfile.mkdtemp(prefix="blobmill-arch-")
    try:
        # `ar x` writes the member into the current working directory.
        extract = subprocess.run(["ar", "x", blob_path, member],
                                 cwd=tmp, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, universal_newlines=True)
        if extract.returncode != 0:
            return None
        return detect_processor(os.path.join(tmp, os.path.basename(member)))
    finally:
        # Clean up the extracted member and temp dir.
        for entry in os.listdir(tmp):
            try:
                os.remove(os.path.join(tmp, entry))
            except OSError:
                pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass


def discover_blobs(upstream_dir, blob_glob, override=None):
    """Discover blob archives under ``upstream_dir`` and detect each one's arch.

    Expands ``blob_glob`` (relative to ``upstream_dir``) and, for each matched
    archive, runs :func:`detect_blob_processor`. Returns a list of dicts sorted
    by relative path::

        {"path": "<rel>", "processor": "RISCV:LE:32:default" | None,
         "decompilable": bool}

    ``decompilable`` is True iff a bundled Ghidra processor was found. An
    ``override`` forces every matched blob's processor (and decompilable=True).
    """
    root = Path(upstream_dir)
    blobs = []
    for match in sorted(root.glob(blob_glob)):
        if not match.is_file():
            continue
        processor = detect_blob_processor(str(match), override=override)
        blobs.append({
            "path": str(match.relative_to(root)),
            "processor": processor,
            "decompilable": processor is not None,
        })
    return blobs


def clone_upstream(upstream_repo, dest_dir):
    """Shallow-clone the upstream's default branch into ``dest_dir``.

    Used by :func:`preflight` to inspect blob archives before any mutation.
    Raises :class:`PreflightError` on clone failure.
    """
    url = "https://github.com/{}.git".format(upstream_repo)
    cmd = ["git", "clone", "--quiet", "--depth", "1", url, dest_dir]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        raise PreflightError("could not run `git`: {}".format(exc))
    if result.returncode != 0:
        raise PreflightError(
            "failed to clone upstream {} (rc={}): {}".format(
                upstream_repo, result.returncode, result.stderr.strip()))


# --------------------------------------------------------------------------- #
# Rendering
# --------------------------------------------------------------------------- #

def template_tokens(args, output_name, spdx_id=None):
    """Build the ``@@TOKEN@@`` -> value map for one target (pure, no I/O).

    ``@@COPYRIGHT_HOLDER@@`` is derived from the upstream owner (title-cased);
    ``@@OUTPUT_DIR@@`` is the fixed :data:`OUTPUT_DIR_NAME` root. The remaining
    tokens come straight from the upstream repo and the chosen output name.

    ``spdx_id`` (the upstream license detected in preflight) is threaded into
    ``@@UPSTREAM_SPDX@@`` / ``@@UPSTREAM_LICENSE_NAME@@`` so the rendered
    artifacts reflect the upstream's actual license rather than assuming one.
    """
    repo = args.upstream_repo.rstrip("/")
    owner, _, basename = repo.partition("/")
    if not basename:
        basename = owner
    holder = owner.replace("-", " ").replace("_", " ").title()
    return {
        "@@OUTPUT_NAME@@": output_name,
        "@@UPSTREAM_REPO@@": repo,
        "@@UPSTREAM_NAME@@": basename,
        "@@UPSTREAM_URL@@": "https://github.com/{}.git".format(repo),
        "@@COPYRIGHT_HOLDER@@": holder,
        "@@TARGET_GLOB@@": args.blob_glob,
        "@@OUTPUT_DIR@@": OUTPUT_DIR_NAME,
        "@@BRANCH@@": args.branch,
        "@@UPSTREAM_SPDX@@": spdx_id or "",
        "@@UPSTREAM_LICENSE_NAME@@": license_display_name(spdx_id),
    }


def render_templates(args, output_name, dest_dir, spdx_id=None,
                     license_text=None):
    """Render the ``templates/`` material into ``dest_dir``.

    Performs ``@@TOKEN@@`` substitution on every ``*.template`` file (stripping
    the suffix), copies verbatim files (``DecompileDump.py``,
    ``gitignore`` -> ``.gitignore``), and omits the GitHub Actions workflow
    unless ``--driver actions`` is selected. Returns the list of destination
    paths (relative to ``dest_dir``) that were written.

    ``spdx_id`` flows into the substitution tokens so the generated prose names
    the upstream's real license. ``license_text`` (the upstream's actual license
    fetched at deploy time) is written as the shipped ``LICENSE`` instead of the
    bundled Apache-2.0 text; if it is ``None`` the bundled text is used as a
    fallback, with a warning when the upstream is not Apache-2.0.

    Raises :class:`PreflightError` if any rendered file still contains an
    ``@@TOKEN@@`` (a missing-token bug), so a broken scaffold never reaches a
    fork.
    """
    import shutil

    dest = Path(dest_dir)
    tokens = template_tokens(args, output_name, spdx_id)
    files = list(SCAFFOLD_FILES)
    if args.driver == "actions":
        files += list(ACTIONS_FILES)

    written = []
    for src_name, rel_dest, verbatim in files:
        src = TEMPLATES_DIR / src_name
        out = dest / rel_dest
        out.parent.mkdir(parents=True, exist_ok=True)
        if rel_dest == "LICENSE":
            # Ship the upstream's own license text. The bundled templates/LICENSE
            # is Apache-2.0 only and would be wrong for a non-Apache upstream.
            if license_text is not None:
                out.write_text(license_text, encoding="utf-8")
            else:
                if spdx_id and spdx_id != "Apache-2.0":
                    print("blobmill: WARNING — could not fetch upstream license "
                          "text; shipping bundled Apache-2.0 LICENSE as a "
                          "fallback, which is WRONG for {} (spdx {}). Verify the "
                          "shipped LICENSE.".format(output_name, spdx_id),
                          file=sys.stderr)
                shutil.copyfile(str(src), str(out))
            written.append(rel_dest)
            continue
        if verbatim:
            shutil.copyfile(str(src), str(out))
        else:
            text = src.read_text(encoding="utf-8")
            for token, value in tokens.items():
                text = text.replace(token, value)
            leftover = sorted(set(_TOKEN_RE.findall(text)))
            if leftover:
                raise PreflightError(
                    "unsubstituted token(s) {} while rendering {}".format(
                        leftover, src_name))
            out.write_text(text, encoding="utf-8")
        # Pipeline scripts must stay executable in the fork.
        if rel_dest.startswith("scripts/") and rel_dest.endswith(".py"):
            os.chmod(str(out), 0o755)
        written.append(rel_dest)
    return written


# --------------------------------------------------------------------------- #
# Fork + reset + run
# --------------------------------------------------------------------------- #

def _run_git_gh(cmd, cwd=None, env=None, check=True):
    """Run a ``git``/``gh`` subprocess, capturing output.

    Returns the :class:`subprocess.CompletedProcess`. Raises
    :class:`PreflightError` if the binary is missing or (when ``check``) the
    command exits non-zero. Kept distinct from the read-only preflight helpers
    because these calls are on the mutating path.
    """
    try:
        result = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
    except OSError as exc:
        raise PreflightError("could not run `{}`: {}".format(cmd[0], exc))
    if check and result.returncode != 0:
        raise PreflightError("command failed (rc={}): {}\n{}".format(
            result.returncode, " ".join(cmd), result.stderr.strip()))
    return result


def _gh_current_user():
    """Return the authenticated GitHub login (the owner of any fork we make)."""
    login = _run_git_gh(["gh", "api", "user", "--jq", ".login"]).stdout.strip()
    if not login:
        raise PreflightError("could not determine the authenticated GitHub user")
    return login


def _repo_exists(repo):
    """True if the GitHub repo ``<owner>/<name>`` is accessible to ``gh``."""
    result = _run_git_gh(["gh", "repo", "view", repo, "--json", "name"],
                         check=False)
    return result.returncode == 0


def _default_branch(repo):
    """Return ``repo``'s default branch name (``main`` if gh reports none)."""
    branch = _run_git_gh(["gh", "api", "repos/{}".format(repo),
                          "--jq", ".default_branch"]).stdout.strip()
    return branch or "main"


def _create_fork(upstream_repo, output_name, login, polls=10, poll_delay=3):
    """Create the fork via ``gh``, renamed and default-branch-only.

    ``gh repo fork`` returns before the new repo is fully materialized, so we
    poll ``gh repo view`` until the fork is visible. Returns the fork's full
    name ``<login>/<output_name>``. Raises :class:`PreflightError` if the fork
    never appears.
    """
    _run_git_gh(["gh", "repo", "fork", upstream_repo, "--fork-name",
                 output_name, "--default-branch-only"])
    fork = "{}/{}".format(login, output_name)
    for _ in range(polls):
        if _repo_exists(fork):
            return fork
        time.sleep(poll_delay)
    raise PreflightError(
        "fork {} did not become visible after creation".format(fork))


def _commit_env():
    """Environment that forces the ``blobmaster`` identity for the seed commit.

    Both author and committer are set so the orphan seed commit is attributable
    to ``blobmaster`` without requiring any ambient ``git config`` user.
    """
    env = dict(os.environ)
    env.update({
        "GIT_AUTHOR_NAME": COMMITTER_NAME,
        "GIT_AUTHOR_EMAIL": COMMITTER_EMAIL,
        "GIT_COMMITTER_NAME": COMMITTER_NAME,
        "GIT_COMMITTER_EMAIL": COMMITTER_EMAIL,
    })
    return env


def _push_remote_url(fork):
    """Return the git remote URL used to push the orphan branch to ``fork``.

    The seed tree carries ``.github/workflows/process.yml``. GitHub refuses to
    let an **OAuth token** create or update a workflow file unless that token
    carries the ``workflow`` scope — the scope ``gh`` requests by default does
    *not* include it, so an HTTPS push of the scaffold is rejected with
    ``refusing to allow an OAuth App to create or update workflow ... without
    workflow scope``. An **SSH** key push is not subject to that restriction.

    So push over SSH (``git@github.com:<fork>.git``) — the canonical way to
    publish workflow files without widening the token's scopes. Falls back to
    HTTPS only if no usable SSH key is configured (in which case the caller's
    token must hold the ``workflow`` scope).
    """
    if _ssh_to_github_works():
        return "git@github.com:{}.git".format(fork)
    return "https://github.com/{}.git".format(fork)


def _ssh_to_github_works():
    """True if ``ssh -T git@github.com`` authenticates (a usable SSH key)."""
    result = _run_git_gh(
        ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new",
         "-T", "git@github.com"], check=False)
    # GitHub always exits 1 for `ssh -T` (no shell), so detect success by the
    # greeting it prints on a good key rather than the return code.
    return "successfully authenticated" in (result.stderr + result.stdout)


def _orphan_reset_push(scaffold_dir, remote_url, branch, retries=3,
                       retry_delay=5):
    """Force-push ``scaffold_dir`` as a single root commit onto ``branch``.

    Initializes a throwaway git repo in ``scaffold_dir``, commits everything as
    one parent-less commit authored/committed by ``blobmaster``, and
    force-pushes it to ``remote_url``'s ``branch`` — discarding whatever the
    branch held. This replaces the branch tip only; it never deletes the remote
    repository. The transient fork / ``commit_refs`` race is retried up to
    ``retries`` times.
    """
    env = _commit_env()

    def git(*a, **kw):
        return _run_git_gh(["git", "-C", scaffold_dir] + list(a), env=env, **kw)

    # A fresh `git init` leaves an unborn branch, so the first commit is a root
    # commit with no parents — exactly the orphan reset we want.
    git("init", "--quiet")
    git("add", "-A")
    git("commit", "--quiet", "-m", SEED_COMMIT_MESSAGE)

    refspec = "HEAD:refs/heads/{}".format(branch)
    last_err = ""
    for attempt in range(retries):
        result = git("push", "--force", remote_url, refspec, check=False)
        if result.returncode == 0:
            return
        last_err = result.stderr.strip()
        if attempt < retries - 1:
            time.sleep(retry_delay)
    raise PreflightError(
        "force-push to {} ({}) failed after {} attempt(s): {}".format(
            remote_url, branch, retries, last_err))


def _locate_ghidra():
    """Return the Ghidra install root, verifying ``analyzeHeadless`` is present.

    The local driver decompiles with the Pi's existing Ghidra. ``GHIDRA_HOME``
    must point at the install root — the same variable the rendered
    ``scripts/process.py`` consumes. Raises :class:`PreflightError` if it is
    unset or does not look like a Ghidra install.
    """
    home = os.environ.get("GHIDRA_HOME", "").strip()
    if not home:
        raise PreflightError(
            "GHIDRA_HOME must be set for --driver local (the Ghidra install "
            "root containing support/analyzeHeadless)")
    if not (Path(home) / "support" / "analyzeHeadless").is_file():
        raise PreflightError(
            "GHIDRA_HOME={} has no support/analyzeHeadless — not a Ghidra "
            "install".format(home))
    return home


def run_local(args, output_name, info):
    """Throwaway local PRE-CHECK: decompile via the Pi's Ghidra, no-churn, dispose.

    Validates that a target decompiles cleanly *and stably* before any GitHub
    resource is created. Renders the scaffold into a transient working repo,
    points its ``origin`` at a sibling **local bare repo** (so the pipeline's own
    commit+push runs end-to-end without leaving the Pi), then runs the real
    bundled ``scripts/process.py`` synchronously through the Pi's Ghidra:

      * **pass 1** decompiles the oldest upstream commit touching the glob and
        commits the per-function ``.c`` to the orphan ``@@BRANCH@@`` branch;
      * the **no-churn check** rewinds the local bare ``origin`` back to the
        empty scaffold seed and runs ``process.py`` a *second* time over the
        *same* commit. A correct, deterministic pipeline reproduces byte-identical
        output, so the two passes' decompiled trees must hash equal. If they
        differ, Ghidra is non-deterministic or a header is leaking into the body
        → FAIL, do not deploy this target.

    No fork, no push to GitHub, no GitHub touch whatsoever. The working dir
    (scaffold, bare repo, and the temp upstream clone ``process.py`` makes) is
    always deleted. Returns a process exit code.
    """
    ghidra_home = _locate_ghidra()
    decompilable = info["decompilable"]
    if not decompilable:
        # preflight already routes all-skip (e.g. all-Xtensa) targets to M-ALT;
        # guard so run_local is never the thing that runs Ghidra on nothing.
        print("blobmill: no decompilable (RISC-V) blobs; nothing to pre-check")
        return 0

    work = tempfile.mkdtemp(prefix="blobmill-local-")
    repo = os.path.join(work, "repo")
    bare = os.path.join(work, "origin.git")
    upstream_dir = os.path.join(work, "upstream")
    try:
        os.makedirs(repo)
        render_templates(args, output_name, repo, info["spdx_id"],
                         info.get("license_text"))
        # Track an empty processed/ in the seed. process.py resets to
        # origin/<branch> on start (sync_to_remote); without processed/ in that
        # tree the reset would wipe the dir mid-run. An empty processed/ is part
        # of the deployed scaffold anyway.
        processed_keep = os.path.join(repo, "processed", ".gitkeep")
        os.makedirs(os.path.dirname(processed_keep), exist_ok=True)
        open(processed_keep, "w").close()

        env = _commit_env()

        def g(*a, **kw):
            return _run_git_gh(["git", "-C", repo] + list(a), env=env, **kw)

        # Local-only git: a sibling bare repo stands in for the GitHub fork so
        # process.py's commit+push runs for real without any network/GitHub.
        _run_git_gh(["git", "init", "--quiet", "--bare", bare])
        g("init", "--quiet")
        # Orphan branch: a fresh `git init` is on an unborn branch, so the seed
        # is a parentless root commit — the same shape as the deployed branch.
        g("checkout", "--quiet", "-b", args.branch)
        g("add", "-A")
        g("commit", "--quiet", "-m", SEED_COMMIT_MESSAGE)
        seed = g("rev-parse", "HEAD").stdout.strip()
        g("remote", "add", "origin", bare)
        g("push", "--quiet", "origin", "HEAD:{}".format(args.branch))

        penv = dict(os.environ)
        penv["GHIDRA_HOME"] = ghidra_home
        penv["UPSTREAM_DIR"] = upstream_dir
        # One commit per pass keeps the pre-check bounded and makes the no-churn
        # comparison a clean "same input twice".
        penv["MAX_COMMITS_PER_RUN"] = "1"
        if args.ghidra_processor:
            penv["GHIDRA_PROCESSOR"] = args.ghidra_processor
        process_py = os.path.join(repo, "scripts", "process.py")

        def run_pass(label):
            print("blobmill: local pre-check {} (Ghidra at {})".format(
                label, ghidra_home))
            rc = subprocess.run([sys.executable, process_py], cwd=repo,
                                env=penv).returncode
            # Drain-pending (a bounded partial batch with backlog remaining)
            # is now a SUCCESS: process.py exits 0 and records the remaining
            # count in CATCHUP.md / the step summary. So a single pass over a
            # multi-commit target (MAX_COMMITS_PER_RUN=1) exits 0 normally.
            # Non-zero is therefore reserved for GENUINE faults -- rc 1 (0 .c
            # despite RISC-V), rc 2 (config), or an unexpected exception.
            if rc != 0:
                raise PreflightError(
                    "local pre-check {} failed (process.py rc={})".format(
                        label, rc))

        # --- pass 1: decompile the oldest commit touching the glob ------------
        run_pass("pass 1")
        out_root = Path(repo) / OUTPUT_DIR_NAME
        c_files = sorted(out_root.rglob("*.c")) if out_root.is_dir() else []
        if not c_files:
            raise PreflightError(
                "local pre-check produced 0 .c despite {} decompilable blob(s) "
                "— treat as a fault, not a deploy".format(len(decompilable)))
        tree1 = g("rev-parse", "HEAD:{}".format(OUTPUT_DIR_NAME)).stdout.strip()
        print("blobmill: pass 1 produced {} .c file(s)".format(len(c_files)))

        # --- no-churn: rewind origin to the seed and re-decompile the same ----
        # process.py resets to origin/<branch> on start, so rewinding the bare
        # ref to the empty seed makes pass 2 re-process the same commit from a
        # clean tree rather than skipping it as already-done.
        _run_git_gh(["git", "-C", bare, "update-ref",
                     "refs/heads/{}".format(args.branch), seed])
        run_pass("pass 2 (no-churn)")
        tree2 = g("rev-parse", "HEAD:{}".format(OUTPUT_DIR_NAME)).stdout.strip()

        if tree1 != tree2:
            diff = g("diff", "--name-only", tree1, tree2,
                     check=False).stdout.strip()
            raise PreflightError(
                "no-churn check FAILED: the second identical pass rewrote .c "
                "(unstable pipeline — non-deterministic Ghidra or a header "
                "leaking into the body). Do not deploy this target. Changed:\n"
                "{}".format(diff))

        print("blobmill: no-churn check PASSED (second pass rewrote 0 .c; "
              "decompiled tree {} stable)".format(tree1[:12]))
        print("blobmill: local pre-check OK for {} — {} .c file(s), {} of {} "
              "blob(s) decompilable. Forked nothing, pushed nothing to GitHub; "
              "temp disposed.".format(
                  output_name, len(c_files), len(decompilable),
                  len(info["blobs"])))
        return 0
    finally:
        _rmtree(work)


def _branch_exists(repo, branch):
    """True if ``branch`` already exists on the GitHub repo ``repo``."""
    result = _run_git_gh(
        ["gh", "api", "repos/{}/branches/{}".format(repo, branch)],
        check=False)
    return result.returncode == 0


def _set_default_branch(repo, branch):
    """Point ``repo``'s default branch at ``branch``.

    Only changes which branch GitHub serves by default; ``master`` is left in
    place as the upstream mirror.
    """
    _run_git_gh(["gh", "repo", "edit", repo, "--default-branch", branch])


def _enable_actions(repo):
    """Enable GitHub Actions on ``repo`` (forks ship with Actions disabled).

    A freshly created fork has Actions turned off, so a ``workflow_dispatch``
    would be rejected. This is the only thing that lets the runner ever
    generate the ``.c``.
    """
    _run_git_gh(["gh", "api", "--method", "PUT",
                 "repos/{}/actions/permissions".format(repo),
                 "-F", "enabled=true", "-f", "allowed_actions=all"])


def _dispatch_workflow(repo, branch, workflow=WORKFLOW_FILE, retries=10,
                       retry_delay=6):
    """Trigger ``workflow`` on ``branch`` via ``workflow_dispatch``.

    GitHub takes a moment to register a workflow newly pushed onto the orphan
    branch, so an immediate dispatch can transiently 404 — retried up to
    ``retries`` times.
    """
    last_err = ""
    for attempt in range(retries):
        result = _run_git_gh(["gh", "workflow", "run", workflow,
                              "--repo", repo, "--ref", branch], check=False)
        if result.returncode == 0:
            return
        last_err = result.stderr.strip()
        if attempt < retries - 1:
            time.sleep(retry_delay)
    raise PreflightError(
        "could not dispatch {} on {} ({}) after {} attempt(s): {}".format(
            workflow, repo, branch, retries, last_err))


def deploy_actions(args, output_name, info):
    """Production ``--driver actions`` deploy (fork → orphan branch → dispatch).

    The whole mutating GitHub path, and the only place blobmill writes to
    GitHub. master is **never** written:

      1. Fork the upstream renamed to ``output_name`` (``--default-branch-only``
         so master is the sole mirrored branch). Idempotent: an existing fork
         is reused, never re-forked.
      2. Seed the orphan ``args.branch`` with the rendered scaffold only — a
         single parentless commit (``_orphan_reset_push``). The branch is seeded
         when absent; an existing branch is only re-seeded with ``--reset`` so a
         re-run never clobbers the ``.c`` GitHub already generated.
      3. Set that branch as the fork's default (master stays the mirror).
      4. Enable Actions on the fork (forks ship with it disabled).
      5. Dispatch ``process.yml`` on the branch — GitHub's runner then
         decompiles and commits the per-function ``.c`` there.

    Returns a process exit code. Raises :class:`PreflightError` on any failure;
    every step touches only the fork's orphan branch / settings.
    """
    login = _gh_current_user()
    fork = "{}/{}".format(login, output_name)

    # --- 1. fork (master preserved) ------------------------------------------
    if _repo_exists(fork):
        print("blobmill: reusing existing fork {}".format(fork))
    else:
        fork = _create_fork(args.upstream_repo, output_name, login)
        print("blobmill: forked {} -> {}".format(args.upstream_repo, fork))

    if args.description:
        _run_git_gh(["gh", "repo", "edit", fork,
                     "--description", args.description])

    # --- 2. enable Actions BEFORE pushing the workflow -----------------------
    # Forks ship with Actions disabled. GitHub only registers a workflow file
    # (so it becomes dispatchable) when a push lands on a branch *while Actions
    # is enabled* — a push made while Actions is off is never retroactively
    # indexed. So enable first, then the seed push below registers process.yml.
    _enable_actions(fork)

    # --- 3. orphan decompiled branch (scaffold only, parentless) -------------
    branch = args.branch
    remote_url = _push_remote_url(fork)
    if _branch_exists(fork, branch) and not args.reset:
        print("blobmill: branch '{}' already exists on {}; leaving its content "
              "intact (pass --reset to re-seed)".format(branch, fork))
    else:
        work = tempfile.mkdtemp(prefix="blobmill-actions-")
        try:
            scaffold = os.path.join(work, "scaffold")
            os.makedirs(scaffold)
            render_templates(args, output_name, scaffold, info["spdx_id"],
                             info.get("license_text"))
            # process.py resets to origin/<branch> on start; an empty processed/
            # must be present in the seed tree or that reset wipes it mid-run.
            keep = os.path.join(scaffold, "processed", ".gitkeep")
            os.makedirs(os.path.dirname(keep), exist_ok=True)
            open(keep, "w").close()
            _orphan_reset_push(scaffold, remote_url, branch)
        finally:
            _rmtree(work)
        print("blobmill: seeded orphan branch '{}' on {} (single parentless "
              "scaffold commit)".format(branch, fork))

    # --- 4/5. default branch -> dispatch (Actions already enabled above) -----
    _set_default_branch(fork, branch)
    _dispatch_workflow(fork, branch)

    print("blobmill: deployed {} — master preserved as the upstream mirror; "
          "orphan '{}' is now the default branch; Actions enabled and {} "
          "dispatched. GitHub's runner now generates the .c "
          "(watch: gh run watch --repo {}).".format(
              fork, branch, WORKFLOW_FILE, fork))
    return 0


def _render_workflow_files(args, output_name, dest_dir, spdx_id=None):
    """Re-render just the GitHub Actions workflow file(s) into ``dest_dir``.

    Substitutes ``@@TOKEN@@`` in every :data:`ACTIONS_FILES` template and writes
    it to its destination under ``dest_dir`` (an existing checkout). Unlike
    :func:`render_templates` this touches *only* the workflow file(s) — never
    the README/NOTICE/LICENSE/scripts — so it is safe to run against a populated
    ``decompiled`` checkout. Returns the list of written destination paths.
    """
    dest = Path(dest_dir)
    tokens = template_tokens(args, output_name, spdx_id)
    written = []
    for src_name, rel_dest, _verbatim in ACTIONS_FILES:
        src = TEMPLATES_DIR / src_name
        out = dest / rel_dest
        out.parent.mkdir(parents=True, exist_ok=True)
        text = src.read_text(encoding="utf-8")
        for token, value in tokens.items():
            text = text.replace(token, value)
        leftover = sorted(set(_TOKEN_RE.findall(text)))
        if leftover:
            raise PreflightError(
                "unsubstituted token(s) {} while rendering {}".format(
                    leftover, src_name))
        out.write_text(text, encoding="utf-8")
        written.append(rel_dest)
    return written


# Path prefix that ``--driver patch-workflow`` is allowed to change. Anything
# outside it (a .c, processed/, CATCHUP.md, LICENSE, NOTICE, README.md, the
# scripts/) means the render leaked — abort rather than rewrite history.
_WORKFLOW_PATH_PREFIX = ".github/workflows/"


def patch_workflow(args, output_name, info):
    """Re-render only the workflow file onto an existing fork's branch.

    A surgical, additive alternative to ``--driver actions --reset``: instead of
    re-seeding the orphan branch (and forcing a full re-decompile), it re-renders
    just ``.github/workflows/process.yml`` from the current template and lays it
    down as one ordinary commit on the existing ``decompiled`` branch. Used to
    roll a template change (e.g. adding the daily cron) onto forks that already
    hold generated ``.c`` without disturbing them.

    Strict guarantees:

      * The fork **must already exist** with the target branch; this mode never
        forks, never creates the branch, never resets.
      * Only file(s) under ``.github/workflows/`` may change. If the render
        would touch anything else (a ``.c``, ``processed/``, ``CATCHUP.md``,
        ``LICENSE``, ``NOTICE``, ``README.md``, ``scripts/``), it aborts without
        committing.
      * The push is an ordinary (non-force) commit on the branch — never a
        force-push, never a write to ``master``/``main``.

    Returns a process exit code. A no-op (workflow already current) is success.
    """
    login = _gh_current_user()
    fork = "{}/{}".format(login, output_name)
    branch = args.branch

    if not _repo_exists(fork):
        raise PreflightError(
            "patch-workflow requires an existing fork; {} not found (use "
            "--driver actions to create it)".format(fork))
    if not _branch_exists(fork, branch):
        raise PreflightError(
            "patch-workflow requires branch '{}' on {}; not found (use "
            "--driver actions to seed it)".format(branch, fork))

    remote_url = _push_remote_url(fork)
    env = _commit_env()
    work = tempfile.mkdtemp(prefix="blobmill-patch-")
    try:
        clone = os.path.join(work, "fork")

        def git(*a, **kw):
            return _run_git_gh(["git", "-C", clone] + list(a), env=env, **kw)

        # Shallow checkout of just the branch tip — enough to diff/commit the
        # workflow without the full decompile history.
        _run_git_gh(["git", "clone", "--quiet", "--depth", "1", "--branch",
                     branch, remote_url, clone], env=env)

        _render_workflow_files(args, output_name, clone, info["spdx_id"])

        # What did the render actually change? Guard: workflow files only.
        status = git("status", "--porcelain").stdout
        changed = [line[3:].strip() for line in status.splitlines() if line]
        outside = [p for p in changed if not p.startswith(_WORKFLOW_PATH_PREFIX)]
        if outside:
            raise PreflightError(
                "patch-workflow would modify non-workflow file(s) {}; aborting "
                "without committing".format(sorted(outside)))
        if not changed:
            print("blobmill: patch-workflow no-op — workflow already current on "
                  "{} ({}); nothing committed".format(fork, branch))
            return 0

        # Stage ONLY the workflow tree, commit as blobmaster, ordinary push.
        git("add", _WORKFLOW_PATH_PREFIX)
        git("commit", "--quiet", "-m", WORKFLOW_PATCH_MESSAGE)
        refspec = "HEAD:refs/heads/{}".format(branch)
        last_err = ""
        for attempt in range(3):
            result = git("push", remote_url, refspec, check=False)
            if result.returncode == 0:
                break
            last_err = result.stderr.strip()
            if attempt < 2:
                time.sleep(5)
        else:
            raise PreflightError(
                "patch-workflow push to {} ({}) failed after 3 attempt(s): "
                "{}".format(fork, branch, last_err))
    finally:
        _rmtree(work)

    print("blobmill: patched workflow on {} ({}) — {} as one additive commit "
          "by blobmaster; no .c rewritten, master untouched. The next run uses "
          "the updated workflow.".format(fork, branch, ", ".join(changed)))
    return 0


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def main(argv=None):
    """Orchestrate preflight -> render -> fork-and-reset -> drive.

    Honors ``--driver`` (local vs actions) and ``--dry-run`` (preflight +
    render only). Returns a process exit code.
    """
    args = parse_args(argv)
    output_name = args.output_name or default_output_name(args.upstream_repo)

    # Preflight (license gate, upstream accessible, blob discovery + per-blob
    # arch) runs for every mode; it performs no mutation. A failed check is a
    # clean non-zero exit before anything is forked, rendered, or pushed.
    try:
        info = preflight(args, output_name)
    except PreflightError as exc:
        print("blobmill: preflight failed: {}".format(exc), file=sys.stderr)
        return 2

    if args.dry_run:
        return _run_dry(args, output_name, info)

    # --- Driver dispatch -------------------------------------------------- #
    # local  = throwaway pre-check: decompile to temp + no-churn, then dispose;
    #          no fork, no push, no GitHub touch (run_local owns its own temp).
    # actions = production: fork + orphan decompiled branch + dispatch (GitHub
    #          generates the .c). Each path manages its own working dirs.
    try:
        if args.driver == "actions":
            return deploy_actions(args, output_name, info)
        if args.driver == "patch-workflow":
            return patch_workflow(args, output_name, info)
        return run_local(args, output_name, info)
    except PreflightError as exc:
        print("blobmill: {}".format(exc), file=sys.stderr)
        return 2


def _run_dry(args, output_name, info):
    """Render the scaffold and report the plan without any mutating action.

    Renders into :data:`DRY_RUN_DIR`/<output_name> (cleared first) so the
    operator can inspect the exact files that would be pushed. Forks nothing,
    runs no Ghidra, pushes nothing. Returns 0 on success, 2 on a render error.
    """
    dest = os.path.join(DRY_RUN_DIR, output_name)
    _rmtree(dest)
    os.makedirs(dest)
    try:
        written = render_templates(args, output_name, dest, info["spdx_id"],
                                   info.get("license_text"))
    except PreflightError as exc:
        print("blobmill: render failed: {}".format(exc), file=sys.stderr)
        return 2

    print()
    print("dry-run summary for {} (driver: {})".format(
        args.upstream_repo, args.driver))
    print("  license:     {}".format(info["spdx_id"] or "<none>"))
    print("  fork target: {} (would NOT be created)".format(output_name))
    print("  blobs:       {} matched, {} decompilable".format(
        len(info["blobs"]), len(info["decompilable"])))
    for blob in info["blobs"]:
        mark = blob["processor"] or "skip (no bundled processor)"
        print("    - {}: {}".format(blob["path"], mark))
    print("  scaffold:    {} file(s) rendered to {}".format(len(written), dest))
    for rel in written:
        print("    - {}".format(rel))
    print("dry-run: forked nothing, ran no Ghidra, pushed nothing.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
