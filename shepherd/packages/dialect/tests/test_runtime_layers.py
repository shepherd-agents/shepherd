"""Runtime layers are selections of verified upstream and installed bytes, never modifications."""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import io
import json
import os
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest
from vcs_core.file_images import capture_file_image

from shepherd_dialect.workspace_control import _runtime_packages as packages
from shepherd_dialect.workspace_control import preparation_runtime, runtime_release
from shepherd_dialect.workspace_control._runtime_packages import (
    GUEST_FILES,
    copy_runtime_packages,
    runtime_modules,
    select_runtime_packages,
)
from shepherd_dialect.workspace_control.runtime_release import (
    LAYERS_ENV,
    InterpreterRelease,
    copy_interpreter_layer,
    install_interpreter_layer,
    installed_interpreter_layer,
    select_member,
)


@pytest.mark.parametrize(
    ("member", "selected"),
    [
        ("python/bin/python3.12", "bin/python3.12"),
        ("python/bin/python3", None),
        ("python/bin/pip3.12", None),
        ("python/lib/libpython3.12.dylib", "lib/libpython3.12.dylib"),
        ("python/lib/libpython3.12.so.1.0", "lib/libpython3.12.so.1.0"),
        ("python/lib/libpython3.12.so", None),
        ("python/lib/libtcl9.0.dylib", None),
        ("python/lib/tcl9.0/init.tcl", None),
        ("python/lib/python3.12/os.py", "lib/python3.12/os.py"),
        (
            "python/lib/python3.12/lib-dynload/_dbm.cpython-312-darwin.so",
            "lib/python3.12/lib-dynload/_dbm.cpython-312-darwin.so",
        ),
        ("python/lib/python3.12/lib-dynload/_tkinter.cpython-312-darwin.so", None),
        ("python/lib/python3.12/tkinter/__init__.py", None),
        ("python/lib/python3.12/idlelib/idle.py", None),
        ("python/lib/python3.12/ensurepip/__init__.py", None),
        ("python/lib/python3.12/site-packages/pip/__init__.py", None),
        ("python/lib/python3.12/config-3.12-darwin/Makefile", None),
        ("python/lib/python3.12/test/test_os.py", None),
        ("python/lib/python3.12/json/__pycache__/decoder.cpython-312.pyc", None),
        ("python/include/python3.12/Python.h", None),
        ("python/share/man/man1/python3.12.1", None),
        ("/python/bin/python3.12", None),
        ("python/../python/bin/python3.12", None),
        ("other/bin/python3.12", None),
    ],
)
def test_selection_rule(member: str, selected: str | None) -> None:
    assert select_member(member) == selected


def _archive(path: Path, members: dict[str, bytes], links: dict[str, str] | None = None) -> str:
    with tarfile.open(path, "w:gz") as bundle:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(("python3.12", ".dylib")) else 0o644
            bundle.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            bundle.addfile(info)
    return hashlib.sha256(path.read_bytes()).hexdigest()


MEMBERS = {
    "python/bin/python3.12": b"interpreter",
    "python/lib/libpython3.12.dylib": b"library",
    "python/lib/python3.12/os.py": b"import sys\n",
    "python/lib/python3.12/lib-dynload/.empty": b"",
    "python/lib/python3.12/tkinter/__init__.py": b"excluded\n",
    "python/lib/python3.12/site-packages/pip.py": b"excluded\n",
    "python/include/python3.12/Python.h": b"excluded\n",
}


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[InterpreterRelease, Path]:
    archive = tmp_path / "python.tar.gz"
    digest = _archive(archive, MEMBERS, {"python/bin/python3": "python3.12"})
    pinned = InterpreterRelease("t", archive.name, digest, sys.platform, "arm64", "3.12.13", "cpython-312-darwin")
    monkeypatch.setattr(runtime_release, "current_release", lambda: pinned)
    monkeypatch.setenv(LAYERS_ENV, str(tmp_path / "layers"))
    return pinned, archive


def test_install_selects_verifies_and_freezes_once(release, tmp_path: Path) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    files = sorted(str(path.relative_to(tree)) for path in tree.rglob("*") if path.is_file())
    assert files == [
        "bin/python3.12",
        "lib/libpython3.12.dylib",
        "lib/python3.12/lib-dynload/.empty",
        "lib/python3.12/os.py",
    ]
    assert not (tree / "bin/python3").exists()
    assert (tree / "bin/python3.12").stat().st_mode & 0o777 == 0o555
    assert (tree / "lib/python3.12/os.py").stat().st_mode & 0o777 == 0o444
    assert all(path.stat().st_mode & 0o222 == 0 for path in (tree, *tree.rglob("*")))
    archive.unlink()
    assert install_interpreter_layer() == tree, "an installed layer is reused without its archive"
    layer, manifest = installed_interpreter_layer()
    assert layer == tree
    assert manifest == capture_file_image(tree).manifest


def test_install_creates_owner_only_directories_in_a_fresh_cache_home(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default layout, not only the override, must work on a host that has never cached anything."""
    _pinned, archive = release
    monkeypatch.delenv(LAYERS_ENV)
    from vcs_core.testing import HOST_CACHE_HOME_ENV

    home = tmp_path / "fresh-cache-home"
    monkeypatch.setenv(HOST_CACHE_HOME_ENV, str(home))
    tree = install_interpreter_layer(archive)
    assert tree.parent == (home / "shepherd" / "interpreter-layers").resolve()
    for directory in (home / "shepherd", home / "shepherd" / "interpreter-layers"):
        assert directory.stat().st_mode & 0o777 == 0o700
    assert installed_interpreter_layer()[0] == tree


def test_archive_digest_must_equal_the_pin(release, tmp_path: Path) -> None:
    other = tmp_path / "other.tar.gz"
    _archive(other, {**MEMBERS, "python/lib/python3.12/os.py": b"import os\n"})
    with pytest.raises(ValueError, match="not the pinned"):
        install_interpreter_layer(other)
    with pytest.raises(RuntimeError, match="make native-env"):
        installed_interpreter_layer()


def test_selected_member_must_be_a_regular_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive = tmp_path / "linked.tar.gz"
    digest = _archive(archive, {"python/bin/python3.11": b"x"}, {"python/bin/python3.12": "python3.11"})
    pinned = InterpreterRelease("t", archive.name, digest, sys.platform, "arm64", "3.12.13", "cpython-312-darwin")
    monkeypatch.setattr(runtime_release, "current_release", lambda: pinned)
    monkeypatch.setenv(LAYERS_ENV, str(tmp_path / "layers"))
    with pytest.raises(ValueError, match="not a regular file"):
        install_interpreter_layer(archive)


def test_copy_checks_every_file_against_the_installation_manifest(release, tmp_path: Path) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    copy_interpreter_layer(tmp_path / "copy")
    assert (tmp_path / "copy/bin/python3.12").read_bytes() == b"interpreter"
    assert capture_file_image(tmp_path / "copy").manifest == capture_file_image(tree).manifest
    target = tree / "lib/python3.12/os.py"
    target.parent.chmod(0o755)
    target.chmod(0o644)
    target.write_bytes(b"import os\n")  # same size, different bytes
    with pytest.raises(ValueError, match="changed after installation"):
        copy_interpreter_layer(tmp_path / "second")


def test_reinstall_repairs_changed_interpreter_bytes(release, tmp_path: Path) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    interpreter = tree / "bin/python3.12"
    (tree / "bin").chmod(0o755)
    interpreter.chmod(0o755)
    interpreter.write_bytes(b"bad-runtime")
    with pytest.raises(ValueError, match="changed after installation"):
        copy_interpreter_layer(tmp_path / "damaged-copy")
    assert install_interpreter_layer(archive) == tree
    assert interpreter.read_bytes() == MEMBERS["python/bin/python3.12"]
    copy_interpreter_layer(tmp_path / "repaired-copy")
    assert (tmp_path / "repaired-copy/bin/python3.12").read_bytes() == MEMBERS["python/bin/python3.12"]


def test_reinstall_repairs_missing_file_and_changed_mode(release, tmp_path: Path) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    directory = tree / "lib/python3.12"
    directory.chmod(0o755)
    missing = directory / "os.py"
    missing.unlink()
    assert install_interpreter_layer(archive) == tree
    assert missing.read_bytes() == MEMBERS["python/lib/python3.12/os.py"]
    assert directory.stat().st_mode & 0o777 == 0o555
    missing.chmod(0o644)
    assert install_interpreter_layer(archive) == tree
    assert missing.stat().st_mode & 0o777 == 0o444


def test_interrupted_repair_leaves_no_installation_and_next_install_recovers(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    (tree / "bin").chmod(0o755)
    (tree / "bin/python3.12").unlink()
    freeze = runtime_release._freeze

    def interrupt_once(root: Path) -> None:
        monkeypatch.setattr(runtime_release, "_freeze", freeze)
        raise InterruptedError("simulated interruption after replacing the tree")

    monkeypatch.setattr(runtime_release, "_freeze", interrupt_once)
    with pytest.raises(InterruptedError, match="simulated interruption"):
        install_interpreter_layer(archive)
    with pytest.raises(RuntimeError, match="not installed"):
        installed_interpreter_layer()
    assert install_interpreter_layer(archive) == tree
    copy_interpreter_layer(tmp_path / "recovered-copy")


def test_reader_refuses_while_repair_replaces_the_tree(
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    (tree / "bin").chmod(0o755)
    (tree / "bin/python3.12").unlink()
    remove = runtime_release._remove_frozen

    def observe_removed_marker(path: Path) -> None:
        with pytest.raises(RuntimeError, match="not installed"):
            copy_interpreter_layer(tmp_path / "during-repair")
        remove(path)

    monkeypatch.setattr(runtime_release, "_remove_frozen", observe_removed_marker)
    install_interpreter_layer(archive)
    copy_interpreter_layer(tmp_path / "after-repair")


def test_a_tampered_marker_is_not_an_installation(release) -> None:
    pinned, archive = release
    install_interpreter_layer(archive)
    marker = Path(os.environ[LAYERS_ENV]) / (pinned.sha256 + ".json")
    marker.write_text(marker.read_text().replace('"release":"t"', '"release":"u"'))
    with pytest.raises(RuntimeError, match="not installed"):
        installed_interpreter_layer()


def _record(raw: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()


def _dist(root: Path, name: str, files: dict[str, bytes]) -> importlib.metadata.Distribution:
    info = root / f"{name}-1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n")
    rows = []
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        rows.append(f"{relative},sha256={_record(data)},{len(data)}")
    rows.append(f"{info.name}/RECORD,,")
    (info / "RECORD").write_text("\n".join(rows) + "\n")
    return importlib.metadata.PathDistribution(info)


@pytest.fixture
def public_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    files = dict.fromkeys(GUEST_FILES.values(), b"value = 1\n")
    files.update(
        {"shepherd_export/__init__.py": b"optional\n", "shepherd_dialect/workspace_control/workspace.py": b"client\n"}
    )
    found = {"shepherd-ai": _dist(tmp_path / "site", "shepherd-ai", files)}

    def distribution(name):
        if name not in found:
            raise importlib.metadata.PackageNotFoundError(name)
        return found[name]

    monkeypatch.setattr(packages.importlib.metadata, "distribution", distribution)
    return found


def test_public_bundle_selects_exact_inventory_with_real_record_owner(public_bundle, tmp_path: Path) -> None:
    selection = select_runtime_packages()
    assert runtime_modules(selection) == ("shepherd", "shepherd_dialect", "shepherd_runtime")
    assert all(entry.expected == (_record(b"value = 1\n"), 10) for entry in selection)
    copy_runtime_packages(selection, tmp_path)
    copied = {
        p.relative_to(tmp_path).as_posix()
        for d in ("packages", "worker")
        for p in (tmp_path / d).rglob("*")
        if p.is_file()
    }
    assert copied == GUEST_FILES.keys()
    assert all((tmp_path / file).read_bytes() == b"value = 1\n" for file in copied)


@pytest.mark.parametrize("individual", packages._COMPONENTS)
def test_public_bundle_refuses_mixed_workspace_metadata(public_bundle, tmp_path: Path, individual: str) -> None:
    public_bundle[individual] = _dist(tmp_path / "other", individual, {"other/__init__.py": b"mixed"})
    with pytest.raises(ValueError, match="mixes shepherd-ai and individual"):
        select_runtime_packages()


@pytest.mark.parametrize("mode", ["omit", "duplicate", "unhashed"])
def test_public_bundle_refuses_incomplete_record(public_bundle, mode):
    record = Path(str(public_bundle["shepherd-ai"].locate_file("shepherd-ai-1.0.dist-info/RECORD")))
    first, *rest = record.read_text().splitlines()
    if mode == "duplicate":
        rest.extend([first, first])
    if mode == "unhashed":
        rest.append(first.split(",")[0] + ",,")
    record.write_text("\n".join(rest) + "\n")
    with pytest.raises(ValueError, match="RECORD"):
        select_runtime_packages()


@pytest.mark.parametrize("target", list(GUEST_FILES))
def test_public_bundle_tampered_selected_bytes_refuse_copy(public_bundle, tmp_path: Path, target: str):
    selection = select_runtime_packages()
    source = Path(str(public_bundle["shepherd-ai"].locate_file(GUEST_FILES[target])))
    source.write_bytes(b"value = 2\n")
    with pytest.raises(ValueError, match="differs from its RECORD"):
        copy_runtime_packages(selection, tmp_path)


@pytest.mark.parametrize("damage", ["missing", "file-link", "directory-link"])
def test_worker_sources_require_regular_files(public_bundle, tmp_path: Path, damage):
    source = Path(str(public_bundle["shepherd-ai"].locate_file("shepherd_runtime/nucleus/handles.py")))
    if damage == "directory-link":
        original = source.parent.rename(tmp_path / "real")
        source.parent.parent.joinpath("nucleus").symlink_to(original, target_is_directory=True)
    else:
        source.unlink()
        if damage == "file-link":
            target = tmp_path / "target"
            target.write_bytes(b"value = 1\n")
            source.symlink_to(target)
    with pytest.raises(ValueError, match=r"is missing|not a regular file|link"):
        copy_runtime_packages(select_runtime_packages(), tmp_path)


def test_component_versions_must_match(tmp_path, monkeypatch):
    found = {name: _dist(tmp_path / name, name, {"example.py": b""}) for name in packages._INDIVIDUAL}
    info = tmp_path / "shepherd-runtime/shepherd-runtime-1.0.dist-info/METADATA"
    info.write_text(info.read_text().replace("Version: 1.0", "Version: 2.0"))

    def distribution(name):
        if name not in found:
            raise importlib.metadata.PackageNotFoundError(name)
        return found[name]

    monkeypatch.setattr(packages.importlib.metadata, "distribution", distribution)
    with pytest.raises(ValueError, match="mixes Shepherd component versions"):
        select_runtime_packages()


def test_this_environment_selects_the_exact_worker_files(tmp_path: Path):
    selection = select_runtime_packages()
    assert runtime_modules(selection) == ("shepherd", "shepherd_dialect", "shepherd_runtime")
    copy_runtime_packages(selection, tmp_path)
    assert {p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()} == GUEST_FILES.keys()
    for entry in selection:
        assert (tmp_path / entry.target).read_bytes() == (entry.root / entry.relative).read_bytes()


@pytest.mark.parametrize("minor", [11, 12, 13, 14])
def test_controller_does_not_select_the_guest_abi(monkeypatch, minor):
    release = runtime_release.RELEASES["linux", "aarch64"]
    monkeypatch.setattr(preparation_runtime, "current_release", lambda: release)
    monkeypatch.setattr(preparation_runtime.sys, "version_info", (3, minor, 0))
    assert preparation_runtime.runtime_platform()["abi"] == "cpython-312-aarch64-linux-gnu"
    monkeypatch.setattr(
        preparation_runtime, "current_release", lambda: replace(release, abi="cpython-313-aarch64-linux-gnu")
    )
    with pytest.raises(ValueError, match="unsupported prepared artifact platform"):
        preparation_runtime.runtime_platform()


def test_registration_requires_a_supported_cpython(monkeypatch):
    monkeypatch.setattr(preparation_runtime, "current_release", lambda: runtime_release.RELEASES["linux", "aarch64"])
    monkeypatch.setattr(preparation_runtime.platform, "python_implementation", lambda: "PyPy")
    with pytest.raises(ValueError, match="CPython"):
        preparation_runtime.runtime_platform()


def test_assembly_combines_layer_packages_and_worker(release, tmp_path: Path, monkeypatch):
    _pinned, archive = release
    install_interpreter_layer(archive)
    facts = {"system_profile": preparation_runtime.PROFILE}
    monkeypatch.setattr(preparation_runtime, "runtime_platform", lambda: facts)
    image = preparation_runtime.assemble_preparation_runtime(tmp_path / "image")
    paths = {entry["path"]: entry for entry in image.manifest.entries()}
    assert paths["runtime/bin/python3.12"]["mode"] == 0o555
    assert paths["runtime/lib/python3.12/os.py"]["mode"] == 0o444
    assert {
        name for name, entry in paths.items() if entry["kind"] == "file" and not name.startswith("runtime/")
    } == GUEST_FILES.keys()
    with pytest.raises(ValueError, match="fresh destination"):
        preparation_runtime.assemble_preparation_runtime(tmp_path / "image")


@pytest.mark.parametrize("escape", ["pkg/../../escaped.py", "/abs/escaped.py", "pkg\\x.py"])
def test_record_paths_outside_the_installation_root_are_refused(public_bundle, escape):
    record = Path(str(public_bundle["shepherd-ai"].locate_file("shepherd-ai-1.0.dist-info/RECORD")))
    record.write_text(record.read_text() + f"{escape},sha256={_record(b'x')},1\n")
    with pytest.raises(ValueError, match="escapes its installation root"):
        select_runtime_packages()


def test_copied_files_exact_selection(public_bundle, tmp_path):
    first, *rest = select_runtime_packages()
    bad = replace(first, target="worker/../../escaped.py")
    for entries in (tuple(rest), (bad, *rest), (first, first, *rest)):
        with pytest.raises(ValueError, match="inventory"):
            copy_runtime_packages(entries, tmp_path)
    assert not (tmp_path / "worker").exists()


def test_an_import_hook_editable_install_is_named_in_its_refusal(tmp_path: Path) -> None:
    """Only path-mode editable installs expose a source root; a finder-hook install refuses by name."""
    site = tmp_path / "site"
    dist = _dist(site, "hooked", {"__editable__.hooked-1.0.pth": b"import __editable___hooked_finder; x()\n"})
    (site / "hooked-1.0.dist-info/direct_url.json").write_text('{"url": "file:///src", "dir_info": {"editable": true}}')
    with pytest.raises(ValueError, match="import-hook editable install"):
        packages._editable_roots(dist)


def test_a_linux_host_library_never_overwrites_an_image_file(tmp_path: Path) -> None:
    """Selected host libraries are created exclusively; a name already in the image refuses."""
    from shepherd_dialect.workspace_control._linux_runtime import LinuxSystemSelection, copy_linux_system_files

    library = tmp_path / "host/libpython3.12.so.1.0"
    library.parent.mkdir()
    library.write_bytes(b"host bytes")
    certificate = tmp_path / "host/ca.crt"
    certificate.write_bytes(b"certificate")
    image = tmp_path / "image"
    (image / "runtime/lib").mkdir(parents=True)
    (image / "runtime/lib/libpython3.12.so.1.0").write_bytes(b"layer bytes")
    selection = LinuxSystemSelection(
        libraries=(("libpython3.12.so.1.0", library, hashlib.sha256(b"host bytes").hexdigest()),),
        certificate=certificate,
        certificate_sha256=hashlib.sha256(b"certificate").hexdigest(),
    )
    with pytest.raises(ValueError, match="collides with a file already in the image"):
        copy_linux_system_files(image, selection)
    assert (image / "runtime/lib/libpython3.12.so.1.0").read_bytes() == b"layer bytes"


def test_the_linux_ca_bundle_copied_is_the_one_verified(tmp_path: Path) -> None:
    """A host CA update between the verified read and the copy cannot make the image disagree with its record."""
    from shepherd_dialect.workspace_control._linux_runtime import LinuxSystemSelection, copy_linux_system_files

    class UpdatedAfterRead(type(tmp_path)):
        def read_bytes(self) -> bytes:
            data = super().read_bytes()
            super().write_bytes(b"updated by the host")
            return data

    certificate = UpdatedAfterRead(tmp_path / "host/ca.crt")
    certificate.parent.mkdir()
    certificate.write_bytes(b"certificate")
    image = tmp_path / "image"
    (image / "runtime/lib").mkdir(parents=True)
    selection = LinuxSystemSelection(
        libraries=(), certificate=certificate, certificate_sha256=hashlib.sha256(b"certificate").hexdigest()
    )
    copy_linux_system_files(image, selection)
    copied = (image / "runtime/certificates/ca-certificates.crt").read_bytes()
    recorded = json.loads((image / "runtime/selection.json").read_text())["certificate_sha256"]
    assert copied == b"certificate"
    assert hashlib.sha256(copied).hexdigest() == recorded
    assert certificate.read_bytes() == b"updated by the host"


def test_a_runtime_package_named_like_the_target_standard_library_refuses(public_bundle, monkeypatch):
    monkeypatch.setitem(GUEST_FILES, "packages/queue/__init__.py", GUEST_FILES["packages/shepherd/__init__.py"])
    with pytest.raises(ValueError, match="standard-library name"):
        select_runtime_packages()


def test_verify_detects_same_size_layer_drift_and_repair(release) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    assert runtime_release.verify_interpreter_layer() == tree
    module = tree / "lib/python3.12/os.py"
    module.chmod(0o644)
    module.write_bytes(b"import abc\n")
    module.chmod(0o444)
    assert module.stat().st_size == len(MEMBERS["python/lib/python3.12/os.py"])
    with pytest.raises(ValueError, match="shepherd runtime install"):
        runtime_release.verify_interpreter_layer()
    install_interpreter_layer(archive)
    assert runtime_release.verify_interpreter_layer() == tree


def test_warm_install_refuses_wrong_explicit_archive_without_replacing_layer(release, tmp_path: Path) -> None:
    _pinned, archive = release
    tree = install_interpreter_layer(archive)
    wrong = tmp_path / "corrupt.tar.gz"
    wrong.write_bytes(b"wrong archive")
    with pytest.raises(ValueError, match="not the pinned"):
        install_interpreter_layer(wrong)
    assert runtime_release.verify_interpreter_layer() == tree


def test_cold_download_uses_pinned_url_and_reuses_cache(release, monkeypatch: pytest.MonkeyPatch) -> None:
    pinned, archive = release
    downloads = []

    def fetch(url: str, *, timeout: int) -> io.BytesIO:
        downloads.append((url, timeout))
        return io.BytesIO(archive.read_bytes())

    monkeypatch.delenv(runtime_release.ARCHIVE_ENV, raising=False)
    monkeypatch.setattr(runtime_release.urllib.request, "urlopen", fetch)
    tree = install_interpreter_layer()
    assert runtime_release.verify_interpreter_layer() == tree
    assert install_interpreter_layer() == tree
    assert downloads == [(pinned.url, 300)]
    assert (tree.parent / "archives" / pinned.archive).read_bytes() == archive.read_bytes()


@pytest.mark.parametrize("failure", ["layer", "distribution", "assembly", "launch", None])
def test_preflight_reports_first_failed_stage_and_cleans_private_runtime(
    release, public_bundle, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    """Real copy, record and worker verification. Substitute the host and launcher only."""
    from shepherd_dialect.workspace_control import runtime_readiness as readiness

    _pinned, archive = release
    if failure != "layer":
        install_interpreter_layer(archive)
    else:
        assert not runtime_release.default_layer_root().exists()
    member = GUEST_FILES["packages/shepherd/__init__.py"]
    if failure == "distribution":
        (tmp_path / "site" / member).write_bytes(b"value = 2\n")
    facts = {"system_profile": preparation_runtime.PROFILE, "abi": "cpython-312-darwin", "python_version": "3.12.13"}
    monkeypatch.setattr(readiness, "require_prepared_host", lambda: facts)
    if failure == "assembly":

        def refuse_finish(_destination):
            raise ValueError("runtime assembly refused")

        monkeypatch.setattr(preparation_runtime, "_finish_assembly", refuse_finish)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(readiness.tempfile, "tempdir", str(scratch))
    launches = []

    def launcher(root: Path, profile: str) -> None:
        launches.append(profile)
        assert root.is_absolute()
        assert root.is_relative_to(scratch.resolve())
        assert root.parent.stat().st_mode & 0o077 == 0
        assert (root / "packages/shepherd/__init__.py").read_bytes() == b"value = 1\n"
        assert (root / preparation_runtime.BOOTSTRAP).is_file()
        if failure == "launch":
            raise RuntimeError("launch refused")

    monkeypatch.setattr(readiness, "prime_prepared_runtime", launcher)
    checks = {check.name: check for check in readiness.prepared_runtime_checks()}
    assert not list(scratch.iterdir())
    if failure == "layer":
        assert not runtime_release.default_layer_root().exists()
    assert launches == ([preparation_runtime.PROFILE] if failure in (None, "launch") else [])
    if failure is None:
        assert all(item.ok for item in checks.values()), checks
        return
    stage, hint = {
        "layer": ("interpreter-layer", "shepherd runtime install"),
        "distribution": ("runtime-packages", "Reinstall shepherd-ai"),
        "assembly": ("runtime-assembly", "host runtime libraries"),
        "launch": ("confined-imports", "execution permissions"),
    }[failure]
    ordered = list(checks)
    failed_index = ordered.index(stage)
    assert checks[stage].ok is False, checks
    assert hint in checks[stage].detail, checks
    assert all(checks[name].ok is True for name in ordered[:failed_index])
    assert all(checks[name].ok is None for name in ordered[failed_index + 1 :])
    if failure == "distribution":
        assert member in checks[stage].detail
        assert "RECORD" in checks[stage].detail
