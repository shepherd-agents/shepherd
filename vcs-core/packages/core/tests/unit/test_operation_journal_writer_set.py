# under-test: vcs_core._world_operation_journal
"""Keep the journal membership writers routed through expected-OID RefMoves.

Ownership orders supported writers; failed multi-ref writes may partially apply.
"""

from __future__ import annotations

import ast
from pathlib import Path

import vcs_core._world_operation_journal as journal_module

# The enumerated membership writers. A genuinely non-membership RefMove (e.g. a future
# closed->archived move) needs an explicit writer audit.
_SANCTIONED_OPEN_MEMBERSHIP_WRITERS = frozenset({"prepare_open", "prepare_terminal", "prepare_cleanup_stale_open_ref"})

_MODULE_SOURCE = Path(journal_module.__file__).read_text()
_MODULE_TREE = ast.parse(_MODULE_SOURCE)


def _nearest_enclosing_function(parents: dict[ast.AST, ast.AST], node: ast.AST) -> str | None:
    cur = parents.get(node)
    while cur is not None:
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return cur.name
        cur = parents.get(cur)
    return None


def _refmove_producing_functions() -> set[str]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(_MODULE_TREE):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    producers: set[str] = set()
    for node in ast.walk(_MODULE_TREE):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "RefMove":
            enclosing = _nearest_enclosing_function(parents, node)
            if enclosing is not None:
                producers.add(enclosing)
    return producers


def test_open_ref_membership_refmoves_originate_only_in_the_sanctioned_writers() -> None:
    # RefMove is the ONLY carrier of journal-ref membership moves into _commit_moves, and the journal module constructs RefMoves solely for journal membership. So the set
    # of functions building a RefMove must equal the enumerated writer set; a fourth fails here.
    assert _refmove_producing_functions() == set(_SANCTIONED_OPEN_MEMBERSHIP_WRITERS)


def test_no_raw_open_ref_deletion_bypasses_expected_oid_moves() -> None:
    # Backstop: the old non-atomic raw delete helper is gone, and no direct ref deletion (pygit2 or
    # `git update-ref -d`) may reappear in the journal store — open-ref deletion must ride a RefMove
    # so it carries the observed expected OID.
    assert "_delete_ref_if_targets" not in _MODULE_SOURCE
    assert "references.delete(" not in _MODULE_SOURCE
    assert '"-d"' not in _MODULE_SOURCE
    assert "'-d'" not in _MODULE_SOURCE
