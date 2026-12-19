"""Select the host glibc closure and CA bundle into an assembled Linux runtime.

The interpreter and packages already sit in the image; only libraries they resolve outside it
come from the host, and only from its system library root. Files are copied byte for byte, so
the Linux preparation jail keeps reading only its image.

Resolution runs ``ldd`` and reads host files; it happens outside the advisory host I/O guard.
Copying the resolved bytes is callback-free leaf I/O and happens inside it.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SYSTEM = Path("/usr/lib")
_CERTIFICATE_ROOT = Path("/etc/ssl/certs")
_CERTIFICATE = _CERTIFICATE_ROOT / "ca-certificates.crt"
_ELF = b"\x7fELF"


@dataclass(frozen=True)
class LinuxSystemSelection:
    """Resolved host libraries by image name, and the CA bundle, each with the digest read at resolution."""

    libraries: tuple[tuple[str, Path, str], ...]
    certificate: Path
    certificate_sha256: str


def _trusted_file(source: Path, roots: tuple[Path, ...]) -> Path:
    """Permit installed file links inside named roots; reject directory links.

    Debian's /lib spelling is the one explicit system-root alias. Link targets
    cannot contain dot path components, and every hop remains in a reviewed root.
    """
    seen: set[Path] = set()
    while True:
        if source.parts[:2] == ("/", "lib"):
            if Path("/lib").resolve() != Path("/usr/lib"):
                raise ValueError("unsupported Linux system-library root alias")
            source = Path("/usr/lib").joinpath(*source.parts[2:])
        root = next((root for root in roots if source.is_relative_to(root)), None)
        if root is None or source in seen:
            raise ValueError("Linux runtime dependency left its reviewed roots or cycled")
        seen.add(source)
        current = root
        for part in source.relative_to(root).parts[:-1]:
            current = current.parent if part == ".." else current / part
            if not current.is_relative_to(root):
                raise ValueError("Linux runtime dependency left its reviewed roots")
            if current.is_symlink():
                raise ValueError("Linux runtime contains an unreviewed directory link")
            if not current.is_dir():
                raise ValueError("Linux runtime dependency must traverse an existing directory")
        source = current / source.name
        if not source.is_symlink():
            if not source.is_file():
                raise ValueError("Linux runtime dependency must be a regular file")
            return source
        target = os.readlink(source)  # noqa: PTH115 - validate raw spelling before pathlib normalization
        if any(part in {"", ".", ".."} for part in target.removeprefix("/").split("/")):
            raise ValueError("Linux runtime link has an unsupported target spelling")
        path = Path(target)
        source = path if path.is_absolute() else source.parent / path


def _elf_files(destination: Path) -> list[Path]:
    found = []
    for path in sorted(destination.rglob("*")):
        if path.is_file() and not path.is_symlink():
            with path.open("rb") as stream:
                if stream.read(4) == _ELF:
                    found.append(path)
    return found


def resolve_linux_system_files(destination: Path) -> LinuxSystemSelection:
    """Resolve the host libraries the image's ELF files need outside it, plus the CA bundle.

    Reads only. Call it outside the host I/O guard: it runs ``ldd`` as a subprocess.
    """
    root = destination.resolve(strict=True)
    libraries: dict[str, tuple[Path, str]] = {}
    for source in _elf_files(destination):
        # Trusted inputs only: the pinned interpreter layer and installed wheels already
        # selected into this image. Never run ldd on a submitted task image.
        result = subprocess.run(
            ["/usr/bin/ldd", str(source)],
            capture_output=True,
            text=True,
            check=True,
            env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            timeout=10,
        )
        if "not found" in result.stdout:
            raise ValueError(f"Linux runtime has an unresolved ELF dependency in {source.relative_to(destination)}")
        for line in result.stdout.splitlines():
            parts = line.split()
            if not parts:
                continue
            library_path = parts[2] if len(parts) > 2 and parts[1] == "=>" else parts[0]
            if not library_path.startswith("/"):
                continue
            original = Path(library_path)
            if original.resolve().is_relative_to(root):
                continue
            resolved = _trusted_file(original, (_SYSTEM,))
            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
            previous = libraries.get(original.name)
            if previous is not None and previous[1] != digest:
                raise ValueError("Linux runtime contains conflicting ELF dependency names")
            libraries[original.name] = (resolved, digest)
    certificate = _trusted_file(_CERTIFICATE, (_CERTIFICATE_ROOT,))
    return LinuxSystemSelection(
        libraries=tuple((name, path, digest) for name, (path, digest) in sorted(libraries.items())),
        certificate=certificate,
        certificate_sha256=hashlib.sha256(certificate.read_bytes()).hexdigest(),
    )


def copy_linux_system_files(destination: Path, selection: LinuxSystemSelection) -> None:
    """Copy a resolved selection into the image; bytes that changed since resolution refuse."""
    recorded: dict[str, dict[str, str]] = {}
    for name, resolved, digest in selection.libraries:
        data = resolved.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Linux runtime dependency {name} changed after it was resolved")
        try:
            with (destination / "runtime/lib" / name).open("xb") as stream:
                stream.write(data)
        except FileExistsError as exc:
            raise ValueError(f"Linux runtime dependency {name} collides with a file already in the image") from exc
        recorded[name] = {"source": "system/" + str(resolved.relative_to(_SYSTEM)), "sha256": digest}
    certificates = destination / "runtime/certificates"
    (certificates / "empty").mkdir(parents=True)
    data = selection.certificate.read_bytes()
    if hashlib.sha256(data).hexdigest() != selection.certificate_sha256:
        raise ValueError("Linux CA bundle changed after it was resolved")
    # Write the bytes just verified; reopening the source could copy a later host update.
    with (certificates / "ca-certificates.crt").open("xb") as stream:
        stream.write(data)
    evidence = {
        "schema": "shepherd.linux_runtime_selection.v1",
        "libraries": recorded,
        "certificate_sha256": selection.certificate_sha256,
    }
    (destination / "runtime/selection.json").write_text(json.dumps(evidence, sort_keys=True, separators=(",", ":")))
