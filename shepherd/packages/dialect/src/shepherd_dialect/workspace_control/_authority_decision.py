"""Adapt dialect grant policy to core execution authority decisions."""

from __future__ import annotations

from typing import TYPE_CHECKING

from vcs_core.runtime_api import AuthorityDecision

from shepherd_dialect.workspace_control.authority import GitRepoAuthorityView

if TYPE_CHECKING:
    from vcs_core.runtime_api import AuthorityOutcome

    from shepherd_dialect.workspace_control.authority import (
        GitRepoAuthorityDecisionPolicy,
        GitRepoAuthoritySurface,
        GitRepoCompleteness,
    )


def decide_gitrepo_authority_request(
    *,
    request: object,
    surface: GitRepoAuthoritySurface,
    policy: GitRepoAuthorityDecisionPolicy,
) -> AuthorityDecision:
    """Evaluate a classified flat GitRepo authority request against a surface."""
    request_reason = getattr(request, "reason_code", None)
    if request_reason is not None:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=_best_effort_match_mapping(request),
            outcome="refused",
            reason_code=str(request_reason),
            completeness="incomplete",
        )

    try:
        view = GitRepoAuthorityView.from_mapping(dict(request.match_view.as_mapping()))  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError) as exc:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=None,
            outcome="refused",
            reason_code=f"{policy.invalid_view_reason_code_prefix}:{type(exc).__name__}",
            completeness="incomplete",
        )
    mapping = view.as_mapping()

    if view.domain != policy.domain:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=_unsupported_reason(policy, "domain"),
            completeness="incomplete",
        )
    if view.route not in policy.routes:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=_unsupported_reason(policy, "route"),
            completeness="incomplete",
        )
    if policy.binding_refs is not None and view.binding_ref not in policy.binding_refs:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=_unsupported_reason(policy, "binding"),
            completeness="incomplete",
        )
    if view.control_plane and not policy.allow_control_plane:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=_unsupported_reason(policy, "control_plane"),
            completeness="incomplete",
        )
    if view.classification_basis == "unclassifiable":
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=policy.unclassifiable_reason_code,
            completeness="incomplete",
        )
    if view.classification_basis == "changed_paths_fallback":
        if not policy.allow_changed_paths_fallback:
            return _authority_decision(
                request=request,
                surface=surface,
                policy=policy,
                mapping=mapping,
                outcome="refused",
                reason_code=_unsupported_reason(policy, "classification_basis"),
                completeness="incomplete",
            )
        if surface.path_sensitive and not policy.allow_changed_paths_fallback_for_path_sensitive:
            return _authority_decision(
                request=request,
                surface=surface,
                policy=policy,
                mapping=mapping,
                outcome="refused",
                reason_code=policy.path_fallback_incomplete_reason_code,
                completeness="incomplete",
            )
        completeness: GitRepoCompleteness = "advisory"
    elif view.classification_basis in policy.allowed_classification_bases:
        completeness = "complete"
    else:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=_unsupported_reason(policy, "classification_basis"),
            completeness="incomplete",
        )

    try:
        allowed = surface.effective_match.matches(mapping)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="refused",
            reason_code=f"{policy.match_evaluation_failed_reason_code_prefix}:{type(exc).__name__}",
            completeness="incomplete",
        )
    if allowed:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="allowed",
            reason_code=policy.allow_reason_code,
            completeness=completeness,
            matched=True,
        )
    if view.mutates and policy.denied_when_mutates_outside_match:
        return _authority_decision(
            request=request,
            surface=surface,
            policy=policy,
            mapping=mapping,
            outcome="denied",
            reason_code=policy.mutating_outside_match_reason_code,
            completeness=completeness,
        )
    return _authority_decision(
        request=request,
        surface=surface,
        policy=policy,
        mapping=mapping,
        outcome="refused",
        reason_code=policy.outside_match_reason_code,
        completeness=completeness,
    )


def _best_effort_match_mapping(request: object) -> dict[str, object] | None:
    try:
        return GitRepoAuthorityView.from_mapping(dict(request.match_view.as_mapping())).as_mapping()  # type: ignore[attr-defined]
    except (AttributeError, TypeError, ValueError):
        return None


def _authority_decision(
    *,
    request: object,
    surface: GitRepoAuthoritySurface,
    policy: GitRepoAuthorityDecisionPolicy,
    mapping: dict[str, object] | None,
    outcome: AuthorityOutcome,
    reason_code: str,
    completeness: GitRepoCompleteness,
    matched: bool = False,
) -> AuthorityDecision:
    request_id = getattr(request, "request_id", None)
    monitor_basis = policy.default_monitor_basis
    if mapping is not None:
        mapped_monitor_basis = mapping.get("monitor_basis")
        if isinstance(mapped_monitor_basis, str) and mapped_monitor_basis:
            monitor_basis = mapped_monitor_basis
    matched_grant_ref = None
    if matched:
        grant_ref = surface.effective_match_descriptor.get("grant_ref")
        if isinstance(grant_ref, str) and grant_ref:
            matched_grant_ref = grant_ref
    return AuthorityDecision(
        outcome=outcome,
        reason_code=reason_code,
        request_id=request_id if isinstance(request_id, str) else None,
        matched_grant_ref=matched_grant_ref,
        monitor_basis=monitor_basis,
        completeness=completeness,
    )


def _unsupported_reason(policy: GitRepoAuthorityDecisionPolicy, field: str) -> str:
    return f"unsupported_{policy.reason_code_subject}_{field}"
