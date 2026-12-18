"""Validate pending file and coordination effects against immutable source trees."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pygit2

from vcs_core._errors import InvalidRepositoryStateError
from vcs_core._pygit2_helpers import require_blob, require_commit, require_tree
from vcs_core.git_store import causal_interval, diff_workspace_trees, read_effect_json

if TYPE_CHECKING:
    from collections.abc import Sequence

    from vcs_core._workspace_materialization import FrozenWorkspaceInput
    from vcs_core.types import CommitInfo

_COORDINATION = {
    "marker": {"Marker"},
    "vcscore": {"OperationStarted", "OperationAborted", "OperationCompleted", "ScopeMerge", "DiscardSnapshot"},
    "vcscore.authority": {
        "PreparedAuthorityMerge",
        "AuthorityDecision",
        "AuthoritySettlement",
        "PreparedRetainedOutputSelection",
        "RetainedOutputAuthorityDecision",
        "RetainedOutputAuthoritySettlement",
    },
    "filesystem": {"FileRead", "FileCreate", "FileDelete", "FilePatch", "WorkspaceBaselineAdopt"},
}
_OBSERVATIONS = {
    "sqlite": {"SqlCarrierForked", "SqlReconcileRecorded", "SqlQueryObserved", "SqlStatementObserved"},
    "git": {"GitCommitCreated", "GitBranchCreated", "GitCheckout", "GitStatusObserved"},
}
_FILE_WRITES = {"FileCreate", "FileDelete", "FilePatch"}


def classified(metadata: dict[str, object], *, files_only: bool) -> bool:
    """True if the effect needs no independently buffered materializer."""
    substrate = metadata.get("substrate")
    kind = metadata.get("type")
    key = metadata.get("materializer_key")
    if not isinstance(kind, str) or not isinstance(substrate, str):
        return False
    if substrate == "filesystem" and key in (None, "builtin:filesystem"):
        return kind in _COORDINATION[substrate]
    if not files_only and kind in _OBSERVATIONS.get(substrate, set()):
        return key is None or (substrate == "sqlite" and kind in {"SqlCarrierForked", "SqlReconcileRecorded"})
    return key is None and kind in _COORDINATION.get(substrate, set())


def require_file_interval(pending: Sequence[CommitInfo]) -> None:
    """Admit only fully understood records for the file-only recovery path."""
    for commit in pending:
        if not classified(commit.metadata, files_only=True):
            raise InvalidRepositoryStateError(
                f"Cannot prove file-only coverage at {commit.oid}. Inspect pending effects."
            )


def verify_file_coverage(frozen: FrozenWorkspaceInput, *, files_only: bool) -> None:
    """Prove file effects are represented by the selected endpoint before advancing.

    The scalar workspace may lag after decisions on a retained selection.
    Compare only paths this interval actually changed. Intermediate writes
    to a path are covered by its causally last write in that interval.
    """
    from vcs_core._workspace_materialization import read_tree_files

    repo = frozen.repo

    def cursor(name: str) -> pygit2.Commit:
        oid = pygit2.Oid(hex=str(frozen.descriptor[name]))
        return require_commit(repo, oid, context="materialization cursor")

    baseline = cursor("scalar_baseline_oid")
    target = cursor("scalar_target_oid")

    def entry(tree: pygit2.Oid, path: str) -> tuple[str, int] | None:
        root = require_tree(repo, tree, context="file effect")
        try:
            value = root[path]
        except KeyError:
            return None
        require_blob(repo, value.id, context=path)
        return str(value.id), int(value.filemode)

    changed: dict[str, pygit2.Oid] = {}
    values: dict[str, tuple[str, int] | None] = {}
    for commit in causal_interval(repo, baseline, target):
        metadata = read_effect_json(repo, commit)
        if not isinstance(metadata, dict) or not isinstance(metadata.get("type"), str):
            raise InvalidRepositoryStateError(f"Invalid effect metadata at {commit.id}.")
        if files_only and not classified(metadata, files_only=True):
            raise InvalidRepositoryStateError(f"Cannot prove file-only coverage at {commit.id}.")
        if not commit.parents:
            raise InvalidRepositoryStateError(f"Unrelated effect history at {commit.id}.")
        tree = commit.tree["workspace"].id
        previous = commit.parents[0].tree["workspace"].id
        kind = metadata["type"]
        if tree == previous and kind not in _FILE_WRITES:
            continue
        paths = {change.path for change in diff_workspace_trees(repo, previous, tree)}
        if metadata.get("substrate") == "filesystem" and kind in _FILE_WRITES:
            path = metadata.get("path")
            if not isinstance(path, str) or paths - {path}:
                raise InvalidRepositoryStateError(f"File effect and paths disagree at {commit.id}.")
            if (entry(tree, path) is None) != (kind == "FileDelete"):
                raise InvalidRepositoryStateError(f"File effect and committed value disagree at {commit.id}.")
            paths.add(path)
        elif metadata.get("substrate") == "vcscore" and kind == "ScopeMerge":
            # A merge joins histories. Only an explicit file operation can supersede an earlier write.
            for path in paths:
                if path not in values or entry(tree, path) != values[path]:
                    raise InvalidRepositoryStateError(f"Uncovered merge effect at {path!r}.")
            continue
        elif paths and (metadata.get("substrate"), kind) != ("filesystem", "WorkspaceBaselineAdopt"):
            raise InvalidRepositoryStateError(f"Unclassified workspace changes at {commit.id}.")
        for path in paths:
            prior = changed.get(path)
            if prior is not None and not repo.descendant_of(commit.id, prior):
                raise InvalidRepositoryStateError(f"Ambiguous dependent file effects at {path!r}.")
            changed[path] = commit.id
            values[path] = entry(tree, path)
    if changed:
        scalar = read_tree_files(repo, str(target.tree["workspace"].id))
        _, selected = frozen.files()
        for path in changed:
            last = scalar.get(path)
            if (None if last is None else (last[2], last[1])) != values[path] or last != selected.get(path):
                raise InvalidRepositoryStateError(
                    f"Uncovered file effect for {path!r}. Preserve the original selection."
                )
