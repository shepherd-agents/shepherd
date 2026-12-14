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
from pathlib import Path

import pytest
from vcs_core.file_images import capture_file_image

from shepherd_dialect.workspace_control import _runtime_packages as packages
from shepherd_dialect.workspace_control import preparation_runtime, runtime_release
from shepherd_dialect.workspace_control._runtime_packages import (
    SelectedEntry,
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


def test_installed_files_are_copied_only_when_they_match_their_record(tmp_path: Path) -> None:
    site = tmp_path / "site"
    (site / "pkg").mkdir(parents=True)
    (site / "pkg/__init__.py").write_bytes(b"value = 1\n")
    entry = SelectedEntry("pkg-dist", "pkg", site / "pkg", (("pkg/__init__.py", _record(b"value = 1\n"), 10),))
    copy_runtime_packages((entry,), tmp_path / "out")
    assert (tmp_path / "out/pkg/__init__.py").read_bytes() == b"value = 1\n"
    (site / "pkg/__init__.py").write_bytes(b"value = 2\n")
    with pytest.raises(ValueError, match="differs from its RECORD"):
        copy_runtime_packages((entry,), tmp_path / "again")


def test_editable_sources_are_copied_without_bytecode(tmp_path: Path) -> None:
    source = tmp_path / "src/pkg"
    (source / "__pycache__").mkdir(parents=True)
    (source / "__init__.py").write_text("x = 1\n")
    (source / "__pycache__/x.pyc").write_bytes(b"compiled")
    copy_runtime_packages((SelectedEntry("pkg", "pkg", source, None),), tmp_path / "out")
    assert sorted(path.name for path in (tmp_path / "out/pkg").iterdir()) == ["__init__.py"]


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


def test_selection_reads_records_and_refuses_collisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = tmp_path / "site"
    found = {
        "alpha": _dist(site, "alpha", {"alpha/__init__.py": b"a\n", "alpha.libs/libx.so": b"lib"}),
        "beta": _dist(site, "beta", {"beta.py": b"b\n"}),
        "gamma": _dist(tmp_path / "other", "gamma", {"alpha/__init__.py": b"g\n"}),
    }
    monkeypatch.setattr(packages.importlib.metadata, "distribution", found.__getitem__)
    selection = select_runtime_packages(("alpha", "beta"), ())
    assert [entry.name for entry in selection] == ["alpha", "alpha.libs", "beta.py"]
    assert runtime_modules(selection) == ("alpha", "beta")
    with pytest.raises(ValueError, match="provided by both"):
        select_runtime_packages(("alpha", "gamma"), ())


@pytest.fixture
def public_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    files = {f"{module}/__init__.py": b"value = 1\n" for module in packages.BUNDLE_MODULES.values()}
    files.update(
        {
            f"{module}/__init__.py": b"optional\n"
            for module in ("shepherd_export", "shepherd_providers", "shepherd_contexts", "shepherd_citation_checker")
        }
    )
    found = {"shepherd-ai": _dist(tmp_path / "site", "shepherd-ai", files)}

    def distribution(name):
        if name not in found:
            raise importlib.metadata.PackageNotFoundError(name)
        return found[name]

    monkeypatch.setattr(packages.importlib.metadata, "distribution", distribution)
    return found


def test_public_bundle_selects_existing_modules_with_real_record_owner(public_bundle, tmp_path: Path) -> None:
    selection = select_runtime_packages(tuple(name for name in packages.BUNDLE_MODULES if name != "shepherd"))
    assert runtime_modules(selection) == tuple(sorted(packages.BUNDLE_MODULES.values()))
    assert {entry.distribution for entry in selection} == {"shepherd-ai"}
    copy_runtime_packages(selection, tmp_path / "copy")
    assert sorted(path.name for path in (tmp_path / "copy").iterdir()) == list(runtime_modules(selection))


@pytest.mark.parametrize("individual", tuple(packages.BUNDLE_MODULES))
def test_public_bundle_refuses_mixed_workspace_metadata(public_bundle, tmp_path: Path, individual: str) -> None:
    public_bundle[individual] = _dist(tmp_path / "individual", individual, {"other/__init__.py": b"mixed\n"})
    with pytest.raises(ValueError, match="mixes shepherd-ai and individual"):
        select_runtime_packages(("vcs-core",), ())


def test_public_bundle_refuses_incomplete_record(public_bundle) -> None:
    bundle = public_bundle["shepherd-ai"]
    record = Path(str(bundle.locate_file("shepherd-ai-1.0.dist-info/RECORD")))
    record.write_text(
        "\n".join(line for line in record.read_text().splitlines() if not line.startswith("vcs_core/")) + "\n"
    )
    with pytest.raises(ValueError, match="missing package vcs_core"):
        select_runtime_packages(("vcs-core",), ())


def test_public_bundle_tampered_selected_bytes_refuse_copy(public_bundle, tmp_path: Path) -> None:
    selection = select_runtime_packages(("vcs-core",), ())
    Path(str(public_bundle["shepherd-ai"].locate_file("vcs_core/__init__.py"))).write_bytes(b"value = 2\n")
    with pytest.raises(ValueError, match="differs from its RECORD"):
        copy_runtime_packages(selection, tmp_path / "copy")


def test_public_bundle_missing_recorded_nested_file_refuses_copy(public_bundle, tmp_path: Path) -> None:
    bundle = public_bundle["shepherd-ai"]
    record = Path(str(bundle.locate_file("shepherd-ai-1.0.dist-info/RECORD")))
    raw = b"required = True\n"
    record.write_text(record.read_text() + f"vcs_core/required.py,sha256={_record(raw)},{len(raw)}\n")
    selection = select_runtime_packages(("vcs-core",), ())
    assert any(path == "vcs_core/required.py" for entry in selection for path, _, _ in entry.files)
    with pytest.raises(ValueError, match="is missing"):
        copy_runtime_packages(selection, tmp_path / "copy")


def test_this_environment_selects_the_whole_runtime_closure() -> None:
    modules = runtime_modules(select_runtime_packages())
    for name in ("shepherd", "shepherd_dialect", "vcs_core", "pygit2", "pydantic_core", "_cffi_backend", "click"):
        assert name in modules
    assert "psutil" not in modules


def test_registration_requires_a_matching_cpython_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    # The interpreter check is under test, not this host's pinned-release lookup.
    monkeypatch.setattr(preparation_runtime, "current_release", lambda: runtime_release.RELEASES["linux", "aarch64"])
    monkeypatch.setattr(preparation_runtime.platform, "python_implementation", lambda: "PyPy")
    with pytest.raises(ValueError, match=r"CPython 3\.12"):
        preparation_runtime.runtime_platform()


def test_assembly_combines_layer_packages_and_worker(release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _pinned, archive = release
    install_interpreter_layer(archive)
    site = tmp_path / "site"
    (site / "pkg").mkdir(parents=True)
    (site / "pkg/__init__.py").write_bytes(b"value = 1\n")
    selection = (SelectedEntry("pkg-dist", "pkg", site / "pkg", (("pkg/__init__.py", _record(b"value = 1\n"), 10),)),)
    monkeypatch.setattr(preparation_runtime, "select_runtime_packages", lambda: selection)
    facts = {"system_profile": preparation_runtime.PROFILE}
    monkeypatch.setattr(preparation_runtime, "runtime_platform", lambda: facts)
    image = preparation_runtime.assemble_preparation_runtime(tmp_path / "image")
    paths = {entry["path"]: entry for entry in image.manifest.entries()}
    assert paths["runtime/bin/python3.12"]["mode"] == 0o555
    assert paths["runtime/lib/python3.12/os.py"]["mode"] == 0o444
    assert "packages/pkg/__init__.py" in paths
    assert "worker/declaration_worker.py" in paths
    with pytest.raises(ValueError, match="fresh destination"):
        preparation_runtime.assemble_preparation_runtime(tmp_path / "image")


@pytest.mark.parametrize("escape", ["pkg/../../escaped.py", "/abs/escaped.py", "pkg\\x.py"])
def test_record_paths_outside_the_installation_root_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, escape: str
) -> None:
    """A RECORD row that leaves the installation root refuses selection.

    ``importlib.metadata`` drops rows whose files do not exist, so each escaping target is
    created first; the refusal must come from the selection rule, not from an absent file.
    """
    site = tmp_path / "site"
    found = {"pkg": _dist(site, "pkg", {"pkg/__init__.py": b"ok\n"})}
    target = Path(escape) if escape.startswith("/") else site / escape
    if escape.startswith("/"):
        target = tmp_path / "abs" / "escaped.py"
        escape = str(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"x")
    record = site / "pkg-1.0.dist-info/RECORD"
    record.write_text(record.read_text() + f"{escape},sha256={_record(b'x')},1\n")
    monkeypatch.setattr(packages.importlib.metadata, "distribution", found.__getitem__)
    assert any(str(file) == escape for file in found["pkg"].files), "the escaping row must reach the selector"
    with pytest.raises(ValueError, match="outside its installation root"):
        select_runtime_packages(("pkg",), ())


def test_a_missing_installed_file_refuses_rather_than_raising_an_os_error(tmp_path: Path) -> None:
    site = tmp_path / "site"
    (site / "pkg").mkdir(parents=True)
    entry = SelectedEntry("pkg-dist", "pkg", site / "pkg", (("pkg/gone.py", _record(b"x"), 1),))
    with pytest.raises(ValueError, match="is missing"):
        copy_runtime_packages((entry,), tmp_path / "out")
    assert not (tmp_path / "out/pkg/gone.py").exists()


def test_a_copied_file_never_lands_outside_the_destination(tmp_path: Path) -> None:
    site = tmp_path / "site"
    (site / "pkg").mkdir(parents=True)
    (site / "escaped.py").write_bytes(b"x")
    entry = SelectedEntry("pkg-dist", "pkg", site / "pkg", (("pkg/../escaped.py", _record(b"x"), 1),))
    with pytest.raises(ValueError, match="escapes its installation root"):
        copy_runtime_packages((entry,), tmp_path / "out")
    assert not (tmp_path / "escaped.py").exists()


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


def test_a_runtime_package_named_like_the_standard_library_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Packages follow the standard library on the path, so a stdlib-named package would be unreachable."""
    found = {"shadow": _dist(tmp_path / "site", "shadow", {"queue/__init__.py": b"x = 1\n"})}
    monkeypatch.setattr(packages.importlib.metadata, "distribution", found.__getitem__)
    with pytest.raises(ValueError, match="standard-library name"):
        select_runtime_packages(("shadow",), ())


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
    release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str | None
) -> None:
    """Real copy, record and worker verification. Substitute the host and launcher only."""
    from shepherd_dialect.workspace_control import runtime_readiness as readiness

    _pinned, archive = release
    if failure != "layer":
        install_interpreter_layer(archive)
    else:
        assert not runtime_release.default_layer_root().exists()
    site = tmp_path / "site"
    found = {"sample": _dist(site, "sample", {"sample.py": b"n = 1\n"})}
    monkeypatch.setattr(packages.importlib.metadata, "distribution", found.__getitem__)
    monkeypatch.setattr(
        preparation_runtime, "select_runtime_packages", lambda: select_runtime_packages(("sample",), ())
    )
    if failure == "distribution":
        (site / "sample.py").write_bytes(b"n = 2\n")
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
        assert (root / "packages/sample.py").read_bytes() == b"n = 1\n"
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
        assert "sample.py" in checks[stage].detail
        assert "RECORD" in checks[stage].detail
