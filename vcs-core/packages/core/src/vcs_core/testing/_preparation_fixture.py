"""Reviewed local runtime image builder for preparation tests, never registration.

The caller owns the temporary tree. This is deliberately not a production image
manifest, store, lease issuer, dependency resolver, or hostile-source capture API.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import sys
from pathlib import Path


def local_preparation_profile() -> str:
    """Select a test launch profile explicitly; availability is a separate check."""
    from vcs_core._preparation_records import LINUX_PREPARATION_PROFILE, PREPARATION_PROFILE

    return LINUX_PREPARATION_PROFILE if sys.platform == "linux" else PREPARATION_PROFILE


def local_preparation_available() -> bool:
    """Identify a supported native fixture platform and whether the host permits a jail launch.

    On macOS the fixture copies the running interpreter, so it needs a relocatable prefix layout
    (``lib/libpython3.12.dylib`` beside the standard library), as Conda and python-build-standalone
    builds have and framework builds do not.
    """
    from vcs_core.runtime_api import native_jail_available

    current_platform = sys.platform
    if current_platform == "linux":
        from vcs_core._preparation_linux import available

        return sys.version_info[:3] == (3, 12, 13) and available()
    return (
        sys.platform == "darwin"
        and platform.machine() == "arm64"
        and sys.version_info[:2] == (3, 12)
        and (Path(sys.base_prefix) / "lib/libpython3.12.dylib").is_file()
        and Path("/usr/bin/sandbox-exec").is_file()
        and native_jail_available()
    )


def build_preparation_fixture(root: Path, files: dict[str, str]) -> None:
    """Copy the reviewed interpreter/stdlib/dylibs and test-owned source before lease issuance."""
    if not local_preparation_available():
        raise RuntimeError("native preparation fixture requires a qualified preparation host")
    base = Path(sys.base_prefix).resolve()
    binary = root / "runtime/bin/python3.12"
    binary.parent.mkdir(parents=True)
    shutil.copyfile(Path(sys.executable).resolve(), binary)
    stdlib = root / "runtime/lib/python3.12"
    shutil.copytree(
        base / "lib/python3.12",
        stdlib,
        symlinks=True,
        ignore=shutil.ignore_patterns("site-packages", "__pycache__", "*.pyc"),
    )
    for source in () if sys.platform == "linux" else (base / "lib").glob("*.dylib"):
        resolved = source.resolve(strict=True)
        if not resolved.is_relative_to(base) or not resolved.is_file():
            raise ValueError("fixture library left the reviewed runtime prefix")
        shutil.copyfile(resolved, root / "runtime/lib" / source.name)
    if sys.platform == "linux":
        # Trusted installed test runtime only; production closure capture belongs to the dialect.
        for source in (Path(sys.executable).resolve(), *(base / "lib/python3.12/lib-dynload").glob("*.so")):
            output = subprocess.check_output(["/usr/bin/ldd", str(source)], text=True, timeout=10)
            if "not found" in output:
                raise ValueError("fixture has an unresolved ELF dependency")
            for line in output.splitlines():
                words = line.split()
                if not words:
                    continue
                target = words[2] if len(words) > 2 and words[1] == "=>" else words[0]
                if not target.startswith("/"):
                    continue
                library = Path(target)
                resolved = library.resolve(strict=True)
                if not any(resolved.is_relative_to(path) for path in (base, Path("/usr/lib"))):
                    raise ValueError("fixture library left its reviewed roots")
                shutil.copyfile(resolved, root / "runtime/lib" / library.name)
        (root / "runtime/certificates/empty").mkdir(parents=True)
        shutil.copyfile("/etc/ssl/certs/ca-certificates.crt", root / "runtime/certificates/ca-certificates.crt")
    (root / "task").mkdir()
    for name, content in files.items():
        destination = root / "task" / name
        if destination.parent != root / "task":
            raise ValueError("fixture supports immediate task files only")
        destination.write_text(content, encoding="utf-8")
    for path in (root, *root.rglob("*")):
        if path.is_symlink():
            raise ValueError("fixture image contains an unreviewed link")
        path.chmod(0o755 if path.is_dir() else 0o444)
    binary.chmod(0o555)
    if sys.platform == "linux":
        (root / "runtime/lib/ld-linux-aarch64.so.1").chmod(0o555)
