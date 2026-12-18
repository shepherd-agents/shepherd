"""Normalized views of physical and Git-backed workspace state."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

import pygit2

from vcs_core._physical_files import ExactPhysicalState, observe, parent_directory, validate_names
from vcs_core._pygit2_helpers import require_blob, require_object, require_tree
from vcs_core._regular_file import alias_key
from vcs_core._workspace_paths import normalize_workspace_relative_path

if TYPE_CHECKING:
    from collections.abc import Iterable

ExternalSource = Literal["git-head", "worktree"]

_CONTROL_DIRS = {".git", ".vcscore"}
_SUPPORTED_FILE_MODES = {
    pygit2.GIT_FILEMODE_BLOB,
    pygit2.GIT_FILEMODE_BLOB_EXECUTABLE,
}


@dataclass(frozen=True)
class ExternalWorkspaceFile:
    """Content and Git mode for one workspace-relative external file."""

    content: bytes
    mode: int = pygit2.GIT_FILEMODE_BLOB
    permissions: int | None = None


@dataclass(frozen=True)
class ExternalWorkspaceBlocker:
    """One external workspace path that prevents safe acknowledgement/use."""

    path: str
    reason: str


@dataclass(frozen=True)
class GitWorkspace:
    """The enclosing Git worktree plus the selected workspace subdirectory."""

    root: Path
    prefix: str


def validate_relative_path(path: str) -> str:
    pure = normalize_workspace_relative_path(path)
    if pure.as_posix() != path or any(
        alias_key(part) in _CONTROL_DIRS or alias_key(part).startswith(".vcs-core-restore-") for part in pure.parts
    ):
        raise ValueError(f"Refusing to adopt control-plane path: {path!r}")
    return pure.as_posix()


def is_control_path(path: str | Path) -> bool:
    parts = PurePosixPath(os.fspath(path)).parts
    return any(part in _CONTROL_DIRS for part in parts)


class ExternalWorkspace:
    """Policy boundary for physical and Git-backed workspace state."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace
        self.git_workspace = discover_git_workspace(workspace)

    def validate_relative_path(self, path: str) -> str:
        return validate_relative_path(path)

    def read_git_head_source(self) -> dict[str, ExternalWorkspaceFile]:
        return _read_git_head_workspace(self.workspace, self.git_workspace)

    def read_worktree_source(self) -> dict[str, ExternalWorkspaceFile]:
        return _read_worktree_workspace(self.workspace, self.git_workspace)

    def read_adoption_source(self, source: ExternalSource) -> dict[str, ExternalWorkspaceFile]:
        if source == "git-head":
            return self.read_git_head_source()
        if source == "worktree":
            return self.read_worktree_source()
        raise ValueError(f"Unknown external workspace source: {source!r}")

    def git_status_blockers(self, *, reason: str = "git-worktree-dirty") -> tuple[ExternalWorkspaceBlocker, ...]:
        return _git_status_blockers(self.workspace, self.git_workspace, reason=reason)

    def git_index_blockers(self, *, reason: str = "git-index-dirty") -> tuple[ExternalWorkspaceBlocker, ...]:
        return _git_index_blockers(self.workspace, self.git_workspace, reason=reason)

    def read_exact_physical(self, path: str) -> ExactPhysicalState:
        return observe(self.workspace, validate_relative_path(path))

    def preflight_adoption(self, source: ExternalSource) -> dict[str, ExternalWorkspaceFile]:
        """Verify all physical inputs before acquiring a persistent installation."""
        if blockers := self.git_index_blockers():
            first = blockers[0]
            raise ValueError(
                f"Cannot adopt {first.path!r} ({first.reason}). "
                "Resolve the Git index entry before retrying. Your staged changes are preserved."
            )
        if source == "git-head" and (dirty := self.git_status_blockers()):
            raise ValueError(
                f"Cannot adopt Git HEAD with dirty or untracked non-ignored path {dirty[0].path!r}. "
                "Clean the worktree or use `vcs-core init --adopt worktree --all` to adopt physical state."
            )
        if source not in ("git-head", "worktree"):
            raise ValueError(f"Unknown external workspace source: {source!r}")
        files = self.read_worktree_source()
        if source == "git-head":
            head = self.read_git_head_source()
            for path in sorted(files.keys() | head.keys()):
                if (
                    path not in files
                    or path not in head
                    or files[path].content != head[path].content
                    or files[path].mode != head[path].mode
                ):
                    raise ValueError(
                        f"Cannot adopt Git HEAD because {path!r} differs from the worktree. "
                        "Use `vcs-core init --adopt worktree --all` to preserve exact checkout bytes and modes."
                    )
        return files

    def tracked_files(self) -> dict[str, str]:
        """HEAD entries bound to their Git blob and logical mode, including missing files."""
        if self.git_workspace is None:
            return {}
        repo = pygit2.Repository(str(self.git_workspace.root))
        if repo.head_is_unborn:
            return {}
        result = _git(self.workspace, "ls-tree", "-rz", "--full-name", "HEAD", "--", ".")
        files = {}
        for record in result.split(b"\0"):
            if not record:
                continue
            meta, name = record.split(b"\t", 1)
            rel = _workspace_relative_git_path(_decode_git_path(name), self.git_workspace)
            if rel is not None:
                files[rel] = meta.decode("ascii")
        return files


def adoption_digest(workspace: Path, source: ExternalSource) -> str:
    """Stable setup identity, independent of Git's split-index timestamp maintenance."""
    view = ExternalWorkspace(workspace)
    files = view.preflight_adoption(source)
    inventory = {
        path: [item.mode, item.permissions, hashlib.sha256(item.content).hexdigest()] for path, item in files.items()
    }
    payload = [source, view.tracked_files(), inventory]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _git(workspace: Path, *args: str, stdin: bytes | None = None) -> bytes:
    try:
        return subprocess.run(
            ["git", "-C", str(workspace), *args],
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            input=stdin,
            check=True,
            capture_output=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        if args[0] == "check-ignore" and isinstance(exc, subprocess.CalledProcessError) and exc.returncode == 1:
            return b""
        raise ValueError(f"Cannot verify Git {args[0]} for {workspace}") from exc


def discover_git_workspace(workspace: Path) -> GitWorkspace | None:
    """Return enclosing Git worktree information, or None outside Git."""
    from vcs_core._workspace_association import discover_workspace

    location = discover_workspace(workspace)
    return GitWorkspace(root=location.worktree, prefix=location.git_prefix) if location is not None else None


def _workspace_relative_git_path(git_path: str, git_workspace: GitWorkspace) -> str | None:
    path = PurePosixPath(git_path).as_posix()
    prefix = git_workspace.prefix
    if prefix:
        if path == prefix:
            return None
        prefix_with_slash = f"{prefix}/"
        if not path.startswith(prefix_with_slash):
            return None
        path = path[len(prefix_with_slash) :]
    if not path or is_control_path(path):
        return None
    return validate_relative_path(path)


def _walk_git_tree(
    repo: pygit2.Repository,
    tree: pygit2.Tree,
    *,
    git_workspace: GitWorkspace,
    prefix: str = "",
) -> dict[str, ExternalWorkspaceFile]:
    files: dict[str, ExternalWorkspaceFile] = {}
    for entry in tree:
        git_path = f"{prefix}{entry.name}"
        obj = require_object(repo, entry.id)
        if isinstance(obj, pygit2.Tree):
            files.update(_walk_git_tree(repo, obj, git_workspace=git_workspace, prefix=f"{git_path}/"))
            continue
        workspace_path = _workspace_relative_git_path(git_path, git_workspace)
        if workspace_path is None:
            continue
        if not isinstance(obj, pygit2.Blob):
            raise TypeError(f"Cannot adopt unsupported Git tree entry: {workspace_path}")
        mode = int(entry.filemode)
        if mode not in _SUPPORTED_FILE_MODES:
            raise ValueError(f"Cannot adopt unsupported Git file mode {mode:o} at {workspace_path!r}.")
        blob = require_blob(repo, entry.id, context=f"git-head workspace read {workspace_path}")
        files[workspace_path] = ExternalWorkspaceFile(content=bytes(blob.data), mode=mode)
    return files


def _read_git_head_workspace(
    workspace: Path,
    git_workspace: GitWorkspace | None,
) -> dict[str, ExternalWorkspaceFile]:
    """Read regular files from HEAD under the selected workspace root."""
    if git_workspace is None:
        raise ValueError(f"{workspace} does not have a readable Git worktree to adopt.")
    try:
        repo = pygit2.Repository(str(git_workspace.root))
        commit = repo.head.peel(pygit2.Commit)
    except (KeyError, ValueError, pygit2.GitError) as exc:
        raise ValueError(f"{workspace} does not have a readable Git HEAD to adopt.") from exc
    tree = require_tree(repo, commit.tree_id, context="git-head adoption HEAD tree")
    return _walk_git_tree(repo, tree, git_workspace=git_workspace)


def read_git_head_workspace(workspace: Path) -> dict[str, ExternalWorkspaceFile]:
    return ExternalWorkspace(workspace).read_git_head_source()


def _status_workspace_path(path: str, git_workspace: GitWorkspace) -> str | None:
    return _workspace_relative_git_path(path, git_workspace)


def _decode_git_path(raw_path: bytes) -> str:
    return raw_path.decode("utf-8", errors="surrogateescape")


def _iter_porcelain_z_entries(output: bytes) -> tuple[tuple[str, tuple[str, ...]], ...]:
    tokens = output.split(b"\0")
    entries: list[tuple[str, tuple[str, ...]]] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if not token:
            continue
        status = token[:2].decode("ascii", errors="strict")
        path = _decode_git_path(token[3:])
        paths = [path]
        if "R" in status or "C" in status:
            if index >= len(tokens) or not tokens[index]:
                raise ValueError("Malformed Git porcelain rename/copy record.")
            paths.append(_decode_git_path(tokens[index]))
            index += 1
        entries.append((status, tuple(paths)))
    return tuple(entries)


def _git_status_blockers(
    workspace: Path,
    git_workspace: GitWorkspace | None,
    *,
    reason: str = "git-worktree-dirty",
) -> tuple[ExternalWorkspaceBlocker, ...]:
    """Return dirty/staged/untracked non-ignored paths under workspace."""
    if git_workspace is None:
        return ()
    result = _git(workspace, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--", ".")
    blockers: list[ExternalWorkspaceBlocker] = []
    for _status, raw_paths in _iter_porcelain_z_entries(result):
        for raw_path in raw_paths:
            path = _status_workspace_path(raw_path, git_workspace)
            if path is None:
                continue
            blockers.append(ExternalWorkspaceBlocker(path=path, reason=reason))
    return tuple(sorted(blockers, key=lambda blocker: (blocker.path, blocker.reason)))


def git_status_blockers(
    workspace: Path,
    *,
    reason: str = "git-worktree-dirty",
) -> tuple[ExternalWorkspaceBlocker, ...]:
    return ExternalWorkspace(workspace).git_status_blockers(reason=reason)


def _git_index_blockers(
    workspace: Path,
    git_workspace: GitWorkspace | None,
    *,
    reason: str = "git-index-dirty",
) -> tuple[ExternalWorkspaceBlocker, ...]:
    """Return staged/index dirty paths under workspace, excluding untracked paths."""
    if git_workspace is None:
        return ()

    # Compare the two documented projections to keep the intent bit observable
    # even when an absent intent path and an ordinary deletion both report " D".
    def cached(*, visible: bool) -> dict[bytes, bytes]:
        option = "--ita-visible-in-index" if visible else "--ita-invisible-in-index"
        output = _git(
            workspace,
            "diff",
            "--cached",
            option,
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--no-relative",
            "--",
            ".",
        )
        fields = iter(output.split(b"\0")[:-1])
        return {name: status for status, name in zip(fields, fields, strict=True)}

    changed = cached(visible=True)
    ordinary = cached(visible=False)
    blockers: list[ExternalWorkspaceBlocker] = []
    for raw in sorted(changed | ordinary):
        path = _workspace_relative_git_path(_decode_git_path(raw), git_workspace)
        if path is not None:
            blockers.append(
                ExternalWorkspaceBlocker(
                    path=path, reason=reason if changed.get(raw) == ordinary.get(raw) else "git-intent-to-add"
                )
            )
    return tuple(blockers)


def git_index_blockers(
    workspace: Path,
    *,
    reason: str = "git-index-dirty",
) -> tuple[ExternalWorkspaceBlocker, ...]:
    return ExternalWorkspace(workspace).git_index_blockers(reason=reason)


def git_visibility(workspace: Path, paths: Iterable[str]) -> dict[str, object]:
    """Describe Git's view of a verified inventory, separately from physical evidence."""
    location = discover_git_workspace(workspace)
    if location is None:
        raise ValueError("Git visibility requires an attached Git workspace.")
    selected = {validate_relative_path(path) for path in paths}

    def names(*options: str) -> set[str]:
        raw = _git(workspace, "ls-files", "-z", "--full-name", *options, "--", ".")
        return {
            path
            for name in raw.split(b"\0")
            if name and (path := _workspace_relative_git_path(_decode_git_path(name), location)) is not None
        }

    tracked = names("--cached")
    visible = names("--others", "--exclude-standard")
    # Ask only about selected files. Walking the whole ignored tree could
    # disclose unrelated names or scan a large dependency installation.
    candidates = bytearray()
    for name in sorted(selected - tracked - visible):
        try:
            with parent_directory(workspace, name) as (fd, leaf):
                os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            continue
        candidates.extend(b"./" + os.fsencode(name) + b"\0")
    ignored = set()
    if candidates:
        raw = _git(workspace, "check-ignore", "-z", "--stdin", stdin=bytes(candidates))
        ignored = {_decode_git_path(name).removeprefix("./") for name in raw.split(b"\0") if name}
    return {
        "index_empty": not tracked,
        "tracked": sorted(selected & tracked),
        "untracked": sorted(selected & visible),
        "ignored": sorted(selected & ignored),
    }


def _git_nonignored_worktree_paths(workspace: Path, git_workspace: GitWorkspace | None) -> set[str] | None:
    if git_workspace is None:
        return None
    result = _git(workspace, "ls-files", "-z", "-c", "-o", "--exclude-standard", "--full-name", "--", ".")
    paths: set[str] = set()
    for raw in result.split(b"\0"):
        if not raw:
            continue
        raw_path = _decode_git_path(raw)
        path = _workspace_relative_git_path(raw_path, git_workspace)
        if path is not None:
            paths.add(path)
    return paths


def _read_worktree_workspace(
    workspace: Path,
    git_workspace: GitWorkspace | None,
) -> dict[str, ExternalWorkspaceFile]:
    """Read physical workspace files, excluding control and ignored files."""
    allowed_git_paths = _git_nonignored_worktree_paths(workspace, git_workspace)
    files: dict[str, ExternalWorkspaceFile] = {}
    if allowed_git_paths is None:
        selected_paths = [
            candidate.relative_to(workspace).as_posix()
            for candidate in sorted(workspace.rglob("*"))
            if candidate.is_symlink() or not candidate.is_dir()
        ]
    else:
        selected_paths = sorted(allowed_git_paths)

    for rel in selected_paths:
        if is_control_path(rel):
            continue
        path = validate_relative_path(rel)
        exact = observe(workspace, path)
        if allowed_git_paths is not None and exact.kind == "absent":
            continue
        if exact.kind == "symlink":
            raise ValueError(f"Cannot adopt symbolic link: {rel}")
        if exact.kind != "file" or exact.content is None or exact.mode is None:
            raise ValueError(f"Cannot adopt unsupported filesystem entry: {rel} ({exact.detail or exact.kind})")
        files[path] = ExternalWorkspaceFile(content=exact.content, mode=exact.mode, permissions=exact.permissions)
    validate_names(workspace, files)
    return files


def read_worktree_workspace(workspace: Path) -> dict[str, ExternalWorkspaceFile]:
    return ExternalWorkspace(workspace).read_worktree_source()


def read_exact_physical_workspace_path(workspace: Path, path: str) -> ExactPhysicalState:
    return ExternalWorkspace(workspace).read_exact_physical(path)


def read_external_workspace_source(workspace: Path, source: ExternalSource) -> dict[str, ExternalWorkspaceFile]:
    return ExternalWorkspace(workspace).read_adoption_source(source)
