"""Build a self-contained, relocatable netllm runtime directory.

Used by the Linux .deb/.rpm and the Windows zip. Run with any Python 3.11+:

    python packaging/build_portable.py <dest> [--python 3.12]

Produces::

    <dest>/python/          standalone CPython (python-build-standalone via uv)
                            with netllm and its locked dependencies installed
                            into its own site-packages

Launch it with ``<dest>/python/bin/python3 -I -m netllm_cli`` (Linux) or
``<dest>\\python\\python.exe -I -m netllm_cli`` (Windows).

Why not a venv: the packages used to ship the output of ``uv sync`` pointed at
a staging directory. A venv is not relocatable. Every console script carries
the absolute builder path in its shebang or launcher stub
(``/home/runner/work/.../stage/.../bin/python``,
``D:\\a\\...\\stage\\netllm\\Scripts\\python.exe``), and ``pyvenv.cfg`` names
the base interpreter by its builder path (``C:\\hostedtoolcache\\...``). So the
installed ``netllm`` failed on every machine except the CI runner that built
it. A standalone CPython is relocatable by construction, and ``python -m``
needs no generated launcher at all. It also removes the dependency on the
target having exactly the build machine's Python minor version, which the
venv's ``lib/python3.12/site-packages`` layout silently required.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYTHON = "3.12"

# Trimmed from the bundled stdlib: never imported by netllm, and together they
# are a large share of an install_only CPython.
_STDLIB_PRUNE = ("test", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3")


def _run(cmd: list[str], **kwargs: object) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kwargs)  # type: ignore[call-overload]


def _is_link(path: Path) -> bool:
    # Windows junctions are not symlinks to is_symlink() before 3.12.
    is_junction = getattr(path, "is_junction", lambda: False)
    return path.is_symlink() or bool(is_junction())


def _python_exe(runtime: Path) -> Path:
    if sys.platform == "win32":
        return runtime / "python.exe"
    return runtime / "bin" / "python3"


def install_standalone_python(dest: Path, version: str) -> Path:
    """Install a uv-managed standalone CPython and move it to ``dest``."""
    with tempfile.TemporaryDirectory(prefix="netllm-py-") as tmp:
        env = dict(os.environ)
        # Never reuse an interpreter from the builder's own uv cache dir: the
        # install must be a fresh tree we are allowed to move.
        env["UV_PYTHON_INSTALL_DIR"] = tmp
        _run(
            [
                "uv",
                "python",
                "install",
                version,
                "--install-dir",
                tmp,
                "--no-bin",
                "--no-registry",
            ],
            env=env,
        )
        # uv also drops a minor-version alias (cpython-3.12-...) that is a
        # symlink/junction to the real patch-version directory; skip it.
        candidates = sorted(
            p
            for p in Path(tmp).iterdir()
            if p.name.startswith("cpython-") and p.is_dir() and not _is_link(p)
        )
        if len(candidates) != 1:
            raise SystemExit(
                f"expected one cpython-* install in {tmp}, got {candidates}"
            )
        if dest.exists():
            shutil.rmtree(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(candidates[0]), str(dest))

    exe = _python_exe(dest)
    if not exe.is_file():
        raise SystemExit(f"standalone python missing at {exe}")
    return exe


def prune_stdlib(runtime: Path) -> None:
    if sys.platform == "win32":
        libs = [runtime / "Lib"]
        extras = [runtime / "tcl", runtime / "include"]
    else:
        libs = sorted((runtime / "lib").glob("python3.*"))
        # Tcl/Tk exist only for tkinter (pruned below); headers only for
        # compiling extensions, which a packaged runtime never does.
        extras = [
            runtime / "include",
            *(runtime / "lib").glob("tcl*"),
            *(runtime / "lib").glob("tk*"),
        ]
        extras += [
            *(runtime / "lib").glob("libtcl*"),
            *(runtime / "lib").glob("libtk*"),
        ]
    for path in extras:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    for lib in libs:
        for name in _STDLIB_PRUNE:
            shutil.rmtree(lib / name, ignore_errors=True)


def install_netllm(python_exe: Path) -> None:
    """Install the workspace packages at exactly the pins in uv.lock."""
    with tempfile.TemporaryDirectory(prefix="netllm-req-") as tmp:
        req = Path(tmp) / "requirements.txt"
        _run(
            [
                "uv",
                "export",
                "--frozen",
                "--no-dev",
                "--no-editable",
                "--no-hashes",
                "--output-file",
                str(req),
            ],
            cwd=ROOT,
        )
        # --no-deps: the export is the complete locked closure, so nothing may
        # be resolved afresh at package time. Relative workspace paths
        # (./packages/...) resolve against cwd, hence cwd=ROOT.
        _run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(python_exe),
                "--break-system-packages",
                "--no-deps",
                "--compile-bytecode",
                "-r",
                str(req),
            ],
            cwd=ROOT,
        )


def _launcher_dir(runtime: Path) -> Path:
    return runtime / ("Scripts" if sys.platform == "win32" else "bin")


def _listing(directory: Path) -> set[str]:
    return {p.name for p in directory.iterdir()} if directory.is_dir() else set()


def remove_generated_launchers(runtime: Path, before: set[str]) -> None:
    """Delete every console script the package install added.

    Each one (netllm, uvicorn, httpx, ...) embeds the builder's interpreter
    path in its shebang or launcher stub -- the exact artefact that broke the
    old packages. Nothing calls them: netllm launches with ``-m``.
    """
    bindir = _launcher_dir(runtime)
    for name in sorted(_listing(bindir) - before):
        path = bindir / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def smoke(python_exe: Path) -> None:
    out = subprocess.run(
        [str(python_exe), "-I", "-m", "netllm_cli", "--version"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    print(out.strip())
    if "netllm" not in out:
        raise SystemExit(f"unexpected --version output: {out!r}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "dest", type=Path, help="runtime root (python/ is created inside)"
    )
    parser.add_argument("--python", default=DEFAULT_PYTHON)
    args = parser.parse_args()

    runtime = args.dest.resolve() / "python"
    exe = install_standalone_python(runtime, args.python)
    prune_stdlib(runtime)
    launchers_before = _listing(_launcher_dir(runtime))
    install_netllm(exe)
    remove_generated_launchers(runtime, launchers_before)
    smoke(exe)
    print(f"Built portable runtime at {runtime}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
