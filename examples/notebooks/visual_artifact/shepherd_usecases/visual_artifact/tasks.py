"""Provider-owned task declarations for the visual-artifact notebooks."""

from __future__ import annotations

import shepherd as sp

STATIC_ARTIFACT_TASK_REF = "static_artifact_task"
LIVE_ARTIFACT_TASK_REF = "live_artifact_task"
LIVE_REVIEW_TASK_REF = "live_review_task"


@sp.agent
def static_artifact_task(repo: sp.GitRepo, output_path: str, output_text: str, inputs: dict = {}) -> None:  # noqa: B006
    """Propose the exact supplied text at the caller-selected path."""


@sp.agent
def live_artifact_task(
    repo: sp.GitRepo,
    prompt: str,
    variant: str,
    instruction: str,
    output_path: str = "index.html",
) -> None:
    """Create one self-contained HTML visual artifact.

    Use the user prompt, variant name, and instruction to produce a polished
    single-file HTML/CSS artifact. Write the final document to `output_path`.
    Do not write provider logs, transcripts, credentials, or scratch files.
    """


@sp.agent
def live_review_task(
    repo: sp.GitRepo,
    prompt: str,
    output_path: str = "verdict.json",
    inputs: dict = {},  # noqa: B006 - immutable declaration default
) -> None:
    """Review cited visual artifacts and write a JSON verdict.

    Inspect the candidate artifact references materialized by the runtime.
    Write a JSON object to `output_path` with:
    `selected`, the chosen candidate id; and `candidates`, a list of objects
    with `id`, `verdict`, and `issues` fields. Prefer artifacts that match the
    prompt and clearly show the update path descending toward the minimum.
    """


__all__ = [
    "LIVE_ARTIFACT_TASK_REF",
    "LIVE_REVIEW_TASK_REF",
    "STATIC_ARTIFACT_TASK_REF",
    "live_artifact_task",
    "live_review_task",
    "static_artifact_task",
]
