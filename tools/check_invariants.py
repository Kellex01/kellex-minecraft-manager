"""Pre-ship checks for Kellex Server Manager.

    python tools/check_invariants.py

Verifies the things that are easy to break and expensive to notice late:

1. core.py is unchanged. It is frozen at the hash below across every v1.0.0
   build and the live install. New code belongs in core_v10.py,
   features_v10.py, browser_gui.py, or a new module.
2. Every Python module compiles.
3. The <script> block in _app.html parses (needs node; skipped if absent).

Exit code 0 = all good, 1 = something failed.
"""

import hashlib
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# core.py as frozen since v1.0.0. The code is identical across all eleven
# v1.0.0 builds. An example name in two comments was changed for the public
# release, so older builds have a different hash.
#
# Note: COMPAT_CHECK_SPEC.md claims this file is byte-identical to the legacy
# 9.20.1 build. It is not — 9.20.1's core.py is 281,325 bytes with a different
# hash. The files diverged when v1.0.0 branched. This hash is the real one.
#
# If this check fails right after a clone or a branch switch, suspect line
# endings before suspecting an edit: see .gitattributes.
FROZEN = {
    "core.py": ("6266557d0552c506", 293841),
}

GREEN, RED, DIM, RESET = "\033[32m", "\033[31m", "\033[2m", "\033[0m"


def _ok(msg):
    print(f"  {GREEN}PASS{RESET}  {msg}")


def _fail(msg, detail=""):
    print(f"  {RED}FAIL{RESET}  {msg}")
    if detail:
        print(f"        {DIM}{detail}{RESET}")


def check_frozen_files():
    print("\nFrozen files")
    all_ok = True
    for name, (want_prefix, want_size) in FROZEN.items():
        path = os.path.join(ROOT, name)
        if not os.path.exists(path):
            _fail(f"{name} is missing")
            all_ok = False
            continue
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            raw = f.read()
        got = hashlib.sha256(raw).hexdigest()
        if got.startswith(want_prefix) and size == want_size:
            _ok(f"{name} unchanged ({size:,} bytes, {got[:16]})")
            continue

        detail = (f"expected {want_prefix}… / {want_size:,} bytes, "
                  f"got {got[:16]}… / {size:,} bytes")
        # The overwhelmingly likely cause is EOL conversion, not a real edit.
        if b"\r\n" in raw:
            normalised = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
            if normalised.startswith(want_prefix):
                detail += ("\n        line endings were converted to CRLF — "
                           "check .gitattributes and `git config core.autocrlf`")
        _fail(f"{name} HAS BEEN MODIFIED", detail)
        all_ok = False
    return all_ok


def check_line_endings():
    """Every tracked text file must use LF.

    Not cosmetic. .gitattributes sets `* -text` so git stores bytes verbatim,
    which keeps core.py's frozen hash safe across checkouts — but it also
    means an accidental CRLF conversion shows up as a whole-file diff and
    would silently change core.py's hash if it ever reached that file.

    The usual culprit is rewriting a file with Python's text-mode open() on
    Windows, which translates LF to CRLF on write. Use binary mode, or pass
    newline="\n", when rewriting a file in place.
    """
    print("\nLine endings")
    offenders = []
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs
                   if d not in (".git", "__pycache__", "node_modules")]
        for name in files:
            if not name.endswith((".py", ".html", ".md", ".txt", ".json")):
                continue
            path = os.path.join(folder, name)
            try:
                with open(path, "rb") as f:
                    if b"\r\n" in f.read():
                        offenders.append(os.path.relpath(path, ROOT))
            except OSError:
                continue

    if offenders:
        _fail(f"{len(offenders)} file(s) use CRLF line endings",
              ", ".join(sorted(offenders)[:8])
              + ("  …" if len(offenders) > 8 else ""))
        return False
    _ok("all tracked text files use LF")
    return True


def check_python_compiles():
    print("\nPython syntax")
    all_ok = True
    names = sorted(n for n in os.listdir(ROOT) if n.endswith(".py"))
    for name in names:
        try:
            py_compile.compile(os.path.join(ROOT, name), doraise=True,
                               cfile=os.path.join(tempfile.gettempdir(),
                                                  name + "c"))
        except py_compile.PyCompileError as exc:
            _fail(f"{name} does not compile", str(exc).strip().splitlines()[-1])
            all_ok = False
    if all_ok:
        _ok(f"all {len(names)} modules compile")
    return all_ok


def check_app_html_script():
    print("\n_app.html script block")
    path = os.path.join(ROOT, "_app.html")
    if not os.path.exists(path):
        _fail("_app.html is missing")
        return False

    node = shutil.which("node")
    if not node:
        print(f"  {DIM}SKIP  node not installed — cannot syntax-check the "
              f"script block{RESET}")
        return True

    with open(path, "r", encoding="utf-8", errors="replace") as f:
        html = f.read()

    blocks = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>",
                        html, re.DOTALL | re.IGNORECASE)
    if not blocks:
        _fail("no inline <script> block found in _app.html")
        return False

    tmp = tempfile.mkdtemp()
    try:
        all_ok = True
        for i, body in enumerate(blocks):
            js = os.path.join(tmp, f"block{i}.js")
            with open(js, "w", encoding="utf-8") as f:
                f.write(body)
            result = subprocess.run([node, "--check", js],
                                    capture_output=True, text=True)
            if result.returncode != 0:
                _fail(f"script block {i + 1} has a syntax error",
                      (result.stderr or "").strip().splitlines()[0]
                      if result.stderr else "")
                all_ok = False
        if all_ok:
            _ok(f"{len(blocks)} inline script block(s) parse")
        return all_ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    print("Kellex Server Manager — invariant checks")
    print(f"{DIM}{ROOT}{RESET}")
    results = [
        check_frozen_files(),
        check_line_endings(),
        check_python_compiles(),
        check_app_html_script(),
    ]
    print()
    if all(results):
        print(f"{GREEN}All checks passed.{RESET}\n")
        return 0
    print(f"{RED}Some checks failed.{RESET}\n")
    return 1


if __name__ == "__main__":
    sys.exit(main())
