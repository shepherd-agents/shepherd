"""macOS Seatbelt containment backend — the native syscall-deny tier (no container).

`SeatbeltContainmentBackend` is the macOS member of the `ContainmentBackend` family
(`_containment.py`): `/usr/bin/sandbox-exec` with a `may=`-lowered SBPL profile. Moved
move-not-build from the skeleton staging (skeleton/src/skeleton/containment.py); the
lowering is verbatim from spikes/sandbox-jail/macos_may_lowering.py (15/15).

Internal runtime surface — not part of the frozen consumer SPI.
"""

from __future__ import annotations

import os
import sys
import tempfile
import uuid
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from vcs_core._containment import JailNotEstablished

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Sequence

_DEV = '(allow file-write* (subpath "/dev"))'  # /dev/null etc. — not the workspace


def _sbpl_string(value: str) -> str:
    """Escape a path for a double-quoted SBPL string literal.

    SBPL string literals are double-quoted with C-style escapes; backslash and double-quote
    are the characters that can terminate or derail the literal, so escape those (backslash
    first). Security-shaped code must not depend on raw interpolation — a workspace path
    containing a double-quote would otherwise malform the profile.
    """
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _profile_path(value: str) -> str:
    path = os.path.realpath(value)
    if any(ord(char) < 32 or ord(char) == 127 for char in value + path):
        raise JailNotEstablished("control characters are not supported in Seatbelt paths")
    return path


def _read_boundary(value: str) -> Path:
    from vcs_core._posix_primitives import canonical_directory

    if not Path(value).is_absolute():
        raise JailNotEstablished("Seatbelt requires an absolute denied read root")
    try:
        return canonical_directory(Path(_profile_path(value)))
    except OSError as exc:
        raise JailNotEstablished("cannot verify the existing Seatbelt read boundary") from exc


def lower_to_seatbelt(
    writable_roots: Sequence[str],
    *,
    allow_network: bool,
    canonicalize: bool = True,
    denied_read_roots: Sequence[str] = (),
) -> str:
    """`may=` -> Seatbelt SBPL, deny-closed over an arbitrary set of writable roots.

    The profile denies all file-writes, then re-allows writes beneath each canonicalized
    writable root (plus /dev). Zero roots = ReadOnly (no managed writable root at all); one
    root == realpath(WORKDIR) = the whole-workspace Permissive floor; a proper subset of the
    workspace = per-binding grants (``ReadWrite backend/`` beside ``ReadOnly docs/``).
    Anything outside every root is refused at the syscall — the deny-closed guarantee the
    per-binding soundness argument rests on.

    THE config-coupling seam: each writable root MUST be a realpath (Seatbelt does not resolve
    subpath symlinks, so an un-canonicalized root wrongly denies in-root writes via
    /var->/private/var). `canonicalize=False` exists only to demonstrate that gotcha in tests.
    Validated end-to-end in spikes/sandbox-jail/macos_may_lowering.py (15/15).
    """
    roots = [_profile_path(str(root)) if canonicalize else str(root) for root in writable_roots]
    denied = tuple(_read_boundary(str(root)) for root in denied_read_roots)
    for home in denied:
        if any(Path(root).is_relative_to(home) or home.is_relative_to(root) for root in roots):
            raise JailNotEstablished("a writable root overlaps private workspace storage")
    lines = ["(version 1)", "(allow default)", "(deny file-write*)"]
    if not allow_network:
        # No outbound network (no exfiltration). `allow default` above otherwise permits it.
        lines.append("(deny network-outbound)")
    lines.extend(f'(allow file-write* (subpath "{_sbpl_string(root)}"))' for root in roots)
    lines.append(_DEV)
    lines.extend(f'(deny file-read* (subpath "{_sbpl_string(str(root))}"))' for root in denied)
    return "\n".join(lines) + "\n"


class SeatbeltContainmentBackend:
    """macOS Seatbelt jail (`sandbox-exec`). Native syscall-deny, no container."""

    name = "seatbelt"
    enforcement_tier = "native-syscall-deny"

    def available(self) -> tuple[bool, str]:
        if sys.platform != "darwin":
            return (False, "Seatbelt is macOS-only")
        if not Path("/usr/bin/sandbox-exec").exists():  # type: ignore[unreachable]  # darwin-only; unreachable under the linux mypy pin
            return (False, "/usr/bin/sandbox-exec not found")
        return (True, "sandbox-exec present")

    def profile_for(
        self, writable_roots: Sequence[str], *, allow_network: bool, denied_read_roots: Sequence[str] = ()
    ) -> str:
        return lower_to_seatbelt(writable_roots, allow_network=allow_network, denied_read_roots=denied_read_roots)

    def _prove_read_denial(self, profile: str, working_root: Path, target: Path) -> None:
        # The child must positively observe EPERM. A missing file, a malformed
        # profile, a launch failure or an inaccessible interpreter proves nothing.
        script = (
            "import errno,os,sys\n"
            "try: os.stat(sys.argv[1])\n"
            "except OSError as exc:\n"
            " if exc.errno == errno.EPERM: print('EPERM')\n"
        )
        try:
            original = target.stat()
            result = self.launch(
                profile,
                working_root,
                [sys.executable, "-I", "-B", "-S", "-c", script, str(target)],
                env={"PATH": "/usr/bin:/bin", "LANG": "C"},
            )
            unchanged = os.path.samestat(original, target.stat())
        except OSError as exc:
            raise JailNotEstablished("Seatbelt read probe could not verify its target") from exc
        if not unchanged or result.returncode != 0 or result.stdout.strip() != "EPERM":
            raise JailNotEstablished("Seatbelt did not confirm EPERM for private workspace storage")

    def probe_host_read_guard(self, home: Path) -> None:
        """Check the host before setup without ever provisioning the private home."""
        with tempfile.TemporaryDirectory(prefix="vcscore-read-probe-") as temporary:
            scratch = Path(temporary)
            if home.exists():
                denied, target = home, home
            else:
                denied = scratch / "private"
                denied.mkdir(mode=0o700)
                target = denied / "canary"
                target.write_bytes(b"test")
            profile = self.profile_for((), allow_network=False, denied_read_roots=(str(denied),))
            self._prove_read_denial(profile, scratch, target)

    def _attempt_write(self, profile: str, working_root: Any, target: Path) -> bool:
        """Attempt one create of `target` under `profile` (cwd=WORKDIR); True iff it landed.

        Uses `touch` with the path as a *literal argv element* — no shell, no SBPL/shell
        interpolation — so a workspace path containing quotes can neither malform the command
        nor inject. (`target` is an absolute realpath and `--` ends option parsing, so it
        cannot be read as an option.) Cleanup is parent-side (unsandboxed), reliable regardless
        of the profile.
        """
        with suppress(FileNotFoundError):
            target.unlink()
        self.launch(profile, working_root, ["/usr/bin/touch", "--", str(target)])
        landed = target.exists()
        with suppress(FileNotFoundError):
            target.unlink()
        return landed

    def probe(
        self,
        profile: str,
        working_root: Any,
        *,
        writable_roots: Sequence[str],
        denied_read_roots: Sequence[str] = (),
    ) -> None:
        """Probe the jail fail-closed (§6): prove it is BOTH live AND grant-conformant.

        Before the body runs, verify confinement — not merely that *some* jail exists.
        Liveness alone is unsound: a profile that denies the parent dir but PERMITS a write
        outside the granted roots passes a liveness-only check yet violates the grant. So the
        probe is deny-closed and per-root:

          1. liveness   — an out-of-WORKSPACE write (parent dir) MUST be denied → a jail exists;
          2. per-root   — a write beneath EACH declared writable root MUST be allowed, else the
                          profile is too strict and a legit body's writes would spuriously fail;
          3. deny-closed — if WORKDIR itself is not covered by a writable root, an in-WORKDIR
                          write outside every root MUST be denied (the ReadOnly / unbound-path
                          case: a profile mis-lowered to a broader writable root is caught here).
        """
        wd = Path(os.path.realpath(str(working_root)))
        roots = [Path(os.path.realpath(str(root))) for root in writable_roots]

        for path in denied_read_roots:
            home = _read_boundary(str(path))
            if wd.is_relative_to(home):
                raise JailNotEstablished("working root is inside private workspace storage")
            self._prove_read_denial(profile, wd, home)

        # (1) liveness: a write OUTSIDE the workspace must be denied.
        nonce = uuid.uuid4().hex
        if self._attempt_write(profile, working_root, wd.parent / f".jail-probe-{nonce}"):
            raise JailNotEstablished("fail-closed: out-of-WORKDIR probe write was NOT denied — no jail established")

        # (2) per-root: each declared writable root must actually accept writes.
        for root in roots:
            if not self._attempt_write(profile, working_root, root / f".jail-probe-canary-{nonce}"):
                raise JailNotEstablished(
                    f"fail-closed: writable root {root} DENIES writes (profile too strict) — "
                    "a legit body's writes would spuriously fail"
                )

        # (3) deny-closed: an in-WORKDIR path outside every writable root must be denied.
        wd_is_writable = any(wd == root or wd.is_relative_to(root) for root in roots)
        if not wd_is_writable and self._attempt_write(profile, working_root, wd / f".jail-probe-denied-{nonce}"):
            raise JailNotEstablished(
                "fail-closed: an in-WORKDIR path outside every writable root was PERMITTED "
                "(profile mis-lowered to a broader writable root) — would silently escalate"
            )

    def launch(
        self,
        profile: str,
        working_root: Any,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """The launch (containment-and-carriers.md §5): `sandbox-exec -p <profile> <command>`."""
        from vcs_core._confined_process import run_confined_process

        return run_confined_process(
            ["/usr/bin/sandbox-exec", "-p", profile, *command],
            cwd=os.path.realpath(str(working_root)),
            env=env if env is not None else dict(os.environ),
            input_text=input_text,
        )
