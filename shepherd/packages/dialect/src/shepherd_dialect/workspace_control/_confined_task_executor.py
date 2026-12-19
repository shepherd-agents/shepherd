"""Task execution refusal and per-binding authority records."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


class ConfinedTaskExecutionError(RuntimeError):
    """Structured confined-task failure surfaced to run terminalization."""

    phase: Literal["prelaunch_refused", "monitor_refused", "body_refused"]
    refusal_type: str
    detail: str
    monitor_established: bool

    def __init__(
        self,
        *,
        phase: Literal["prelaunch_refused", "monitor_refused", "body_refused"],
        refusal_type: str,
        detail: str,
        monitor_established: bool,
    ) -> None:
        self.phase = phase
        self.refusal_type = refusal_type
        self.detail = detail
        self.monitor_established = monitor_established
        super().__init__(detail)

    @classmethod
    def prelaunch(cls, exc: BaseException) -> ConfinedTaskExecutionError:
        return cls(
            phase="prelaunch_refused",
            refusal_type=type(exc).__name__,
            detail=str(exc),
            monitor_established=False,
        )

    @classmethod
    def monitor(cls, exc: BaseException) -> ConfinedTaskExecutionError:
        return cls(
            phase="monitor_refused",
            refusal_type=_monitor_refusal_type(exc),
            detail=str(exc),
            monitor_established=False,
        )

    @classmethod
    def body(cls, *, refusal_type: str, detail: str) -> ConfinedTaskExecutionError:
        return cls(
            phase="body_refused",
            refusal_type=refusal_type,
            detail=detail,
            monitor_established=True,
        )

    def evidence(self) -> dict[str, str]:
        return {"type": self.refusal_type, "message": self.detail}


@dataclass(frozen=True)
class ConfinedProcessTaskExecutorDescriptor:
    """Run-ledger descriptor for the confined subprocess workspace runner."""

    executor_kind: Literal["confined_process"] = "confined_process"
    executor_id: str = "shepherd.workspace_control.executor.confined_process.v0"
    executor_policy: str = "artifact_subprocess_syscall_jail"


@dataclass(frozen=True)
class ConfinedBindingAuthority:
    """One named binding's confined-run authority (Lane C LC-3e).

    ``param`` names the task parameter the in-body handle is injected as; ``binding`` is the
    bound name; ``authority`` is the clamped per-binding authority (``"readonly"``/``"readwrite"``
    — never a run-wide scalar, per the S2 tripwire); ``root`` is the bound subtree's
    **working-path-relative** POSIX path (``""``/``"."`` for the whole working path). The caller
    (LC-3f wiring) relativizes the workspace-absolute bound root against the run working path.
    """

    param: str
    binding: str
    authority: str
    root: str


def _monitor_refusal_type(exc: BaseException) -> str:
    cause_type = type(exc).__name__
    if cause_type == "JailNotEstablished" or "no jail-capable" not in str(exc):
        return cause_type
    return "JailNotEstablished"
