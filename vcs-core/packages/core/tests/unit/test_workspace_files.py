# under-test: vcs_core._workspace_files
"""A bounded selected read and one isolated replacement, without prepared execution."""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

import pytest
from vcs_core import Store, VcsCore, build_builtin_substrate_context
from vcs_core.substrates import FilesystemSubstrate, MarkerSubstrate
from vcs_core.testing import adopt_workspace_baseline

if TYPE_CHECKING:
    from pathlib import Path

_LIMIT = 1024 * 1024


def _workspace(root: Path) -> VcsCore:
    (root / "docs").mkdir()
    (root / "docs" / "before.txt").write_bytes(b"baseline\r\n")
    (root / "runner").write_bytes(b"print('sample')\n")
    (root / "runner").chmod(0o755)
    store = Store(str(root / ".vcscore"))
    context = build_builtin_substrate_context(store, workspace=root, config={"backend": "copy"})
    mg = VcsCore(str(root), store=store, substrates=[MarkerSubstrate(context), FilesystemSubstrate(context)])
    store.create_root_commit()
    adopt_workspace_baseline(store, root, source="worktree")
    return mg


def _basis(mg: VcsCore) -> tuple[str, str, str, str]:
    selected = mg.read_selected_binding_revision_with_head("workspace")
    assert selected is not None
    return selected.binding, selected.store_id, selected.resource_id, selected.head


def test_selected_read_and_single_proposal(tmp_path: Path) -> None:
    with _workspace(tmp_path) as mg:
        basis = _basis(mg)
        name = "docs/before.txt"
        original = mg.read_workspace_input(name, maximum=_LIMIT, basis=basis, writable=True)
        assert original.selected == b"baseline\r\n"
        with pytest.raises(ValueError, match="isolated"):
            original.write(mg, tmp_path, b"no checkout access")
        writer = mg.fork(mg.ground, "write", hints={"isolated": True})
        root = mg.overlay_mount_path_for_scope(writer)
        original.write(mg, root, original.selected)
        assert not mg.overlay_changes_for_scope(writer)
        data = b"hello\r\nworld\n!"
        original.write(mg, root, data)
        assert mg.overlay_changes_for_scope(writer) == [(name, data)]
        mg.seal(writer)
        mg.select_retained_output(writer.name, parent=mg.ground)
        with pytest.raises(ValueError, match="current selected"):
            mg.read_workspace_input(name, maximum=_LIMIT, basis=basis)
        assert mg.read_workspace_input(name, maximum=_LIMIT, basis=_basis(mg)).selected == data
        assert (tmp_path / name).read_bytes() == b"baseline\r\n"
        with pytest.raises(ValueError, match="conflicts"):
            mg.read_workspace_input(name, maximum=_LIMIT, basis=_basis(mg), local=True)
        mg.push()
        assert (tmp_path / name).read_bytes() == data


def test_writer_refuses_before_unrelated_or_invalid_delta(tmp_path: Path) -> None:
    with _workspace(tmp_path) as mg:
        basis = _basis(mg)
        for name in (
            "",
            ".",
            "../new",
            "path//new",
            "docs/./new",
            ".git/HEAD",
            ".VCSCORE/r",
            "DOCS/new",
            "docs/Before.txt",
        ):
            with pytest.raises(ValueError):
                mg.read_workspace_input(name, maximum=_LIMIT, basis=basis)
        with pytest.raises(IsADirectoryError):
            mg.read_workspace_input("docs", maximum=_LIMIT, basis=basis)
        with pytest.raises(FileNotFoundError):
            mg.read_workspace_input("missing/file", maximum=_LIMIT, basis=basis)
        with pytest.raises(ValueError, match="mode"):
            mg.read_workspace_input("runner", maximum=_LIMIT, basis=basis, writable=True)
        with pytest.raises(ValueError, match="exceeds"):
            mg.read_workspace_input("docs/before.txt", maximum=3, basis=basis)
        target = mg.read_workspace_input("docs/new.txt", maximum=_LIMIT, basis=basis, writable=True)
        assert target.selected is None
        child = mg.fork(mg.ground, "isolated", hints={"isolated": True})
        root = mg.overlay_mount_path_for_scope(child)
        target.write(mg, root, b"first")
        mg.exec("filesystem", "write", scope=child, path="other", content=b"foreign")
        with pytest.raises(ValueError, match="unexpected file delta"):
            target.verify(mg, root, b"first")
        mg.discard(child)
        assert not (tmp_path / "docs/new.txt").exists()


def test_local_links_refuse_and_stdin_preserves_exact_bytes(tmp_path: Path) -> None:
    import hashlib

    owner = _workspace(tmp_path)
    (tmp_path / "alias").symlink_to("docs")
    (tmp_path / "sym").symlink_to("docs/before.txt")
    os.link(tmp_path / "docs/before.txt", tmp_path / "hard")
    data = "😀".encode() * (_LIMIT // 4 - 1) + b"\r\n\na"
    assert len(data) == _LIMIT
    (tmp_path / "new").write_bytes(data)
    with owner as mg:
        basis = _basis(mg)
        for name in ("hard", "sym"):
            with pytest.raises(ValueError, match="links"):
                mg.read_workspace_input(name, maximum=_LIMIT, basis=basis, local=True)
        with pytest.raises(FileNotFoundError):
            mg.read_workspace_input("alias/before.txt", maximum=_LIMIT, basis=basis, local=True)
        target = mg.read_workspace_input("new", maximum=_LIMIT, basis=basis, writable=True, local=True)
        assert target.local == data
        child = mg.fork(mg.ground, "isolated", hints={"isolated": True})
        root = mg.overlay_mount_path_for_scope(child)
        command = target.command(mg, root, "sha256:" + hashlib.sha256(data).hexdigest())
        assert len(str(command)) < 1024
        # Check only the fixed script and stdin protocol. Native launch is exercised separately.
        assert subprocess.run(command, cwd=root, input=b"modified", capture_output=True, check=False).returncode != 0
        assert not (root / "new").exists()
        subprocess.run(command, cwd=root, input=data, check=True)
        target.verify(mg, root, data)
        mg.discard(child)


@pytest.mark.parametrize("preview", [True, False])
def test_checkout_refuses_unreviewed_edits_before_any_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, preview: bool
) -> None:
    from click.testing import CliRunner
    from vcs_core.cli import main

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    baseline = tmp_path / "old"
    baseline.write_bytes(b"baseline")
    result = runner.invoke(main, ["init", "--adopt", "worktree", "--all", str(tmp_path)])
    assert result.exit_code == 0, result.output

    def refused(message: str) -> None:
        result = runner.invoke(main, ["push", "--dry-run"] if preview else ["push"])
        assert result.exit_code == 1, result
        assert isinstance(result.exception, SystemExit), result
        assert message in result.output
        assert "Traceback" not in result.output

    link = tmp_path / "new"
    link.symlink_to(baseline)
    refused("symbolic link")
    assert link.is_symlink()
    link.unlink()
    os.link(baseline, link)
    refused("unsupported")
    assert baseline.stat().st_nlink == 2
    link.unlink()
    link.write_bytes(b"new file")
    refused("new or modified")
    assert link.read_bytes() == b"new file"
    link.unlink()
    baseline.write_bytes(b"modified")
    refused("a local edit")
    assert baseline.read_bytes() == b"modified"


def test_one_file_checks_manifest_and_header_without_loading_the_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vcs_core import InvalidRepositoryStateError, _workspace_files
    from vcs_core.testing import workspace_materialization_module

    (tmp_path / "large").write_bytes(b"x" * (_LIMIT + 1))
    with _workspace(tmp_path) as mg:
        basis = _basis(mg)
        assert mg._selected_workspace_tree() is not None
        substrate = mg._world_storage().store(basis[1])
        original = substrate.read_revision_payload
        original_blob = _workspace_files.require_blob
        reads = []

        def read_one(*args, **kwargs):
            reads.append(kwargs["context"])
            return original_blob(*args, **kwargs)

        def whole_tree(*_args, **_kwargs):
            pytest.fail("a single-path read invoked whole-tree verification")

        with monkeypatch.context() as scoped:
            scoped.setattr(substrate, "_validate_tree_backed_correspondence", whole_tree)
            scoped.setattr(workspace_materialization_module, "read_tree_files", whole_tree)
            scoped.setattr(_workspace_files, "require_blob", read_one)
            selected = mg.read_workspace_input(
                "docs/before.txt", maximum=_LIMIT, basis=basis, writable=True, local=True
            )
            assert selected.selected == selected.local == b"baseline\r\n"
            with pytest.raises(ValueError, match="exceeds"):
                mg.read_workspace_input("large", maximum=_LIMIT, basis=basis)
            assert reads == ["docs/before.txt", "docs/before.txt"]

            def mismatched(head: str):
                payload = original(head)
                for entry in payload["state_manifest"]["entries"]:
                    if entry["path"] == "docs/before.txt":
                        entry["content_digest"] = "sha256:" + "0" * 64
                return payload

            scoped.setattr(substrate, "read_revision_payload", mismatched)
            with pytest.raises(InvalidRepositoryStateError, match="manifest"):
                mg.read_workspace_input("docs/before.txt", maximum=_LIMIT, basis=basis)
