"""Keyless shape tests for the dialect's providers (W1 of the real-SDK demo plan).

The demo provider is never a CI gate (``deterministic-fake-v1-provider``) — what
CI pins is its *shape*: the negotiation discipline shared with the fake, the
S1-proven argv (`spikes/260610-real-sdk-jail-probe`, 5/5), and the dialect's
dependency posture (CLI-direct: no SDK package, no legacy ``shepherd_providers``
reach). Nothing here touches the network, the key, or the CLI.
"""

from __future__ import annotations

import subprocess
import sys

import pytest
from vcs_core.spi import ExecutionAuthorityRequired

from shepherd_dialect import ClaudeAgentProvider, DeterministicFakeProvider
from shepherd_dialect import providers as providers_module
from shepherd_dialect.providers import ClaudeHeadlessProvider, _HostLoginLookup, claude_auth_mode


def _found(blob: bytes) -> _HostLoginLookup:
    """A host-login lookup that found a credential in the default config file."""
    return _HostLoginLookup(blob, (("default_config", "default_config_found"),))


def _absent() -> _HostLoginLookup:
    """A host-login lookup that found no credential anywhere."""
    return _HostLoginLookup(None, (("default_config", "default_config_missing"),))


@pytest.mark.parametrize("provider", [DeterministicFakeProvider(), ClaudeAgentProvider(prompt="x")])
def test_providers_refuse_without_execution_authority(provider) -> None:
    """Both bodies run only jailed — no capability/spec, no execution (fail-closed)."""
    with pytest.raises(ExecutionAuthorityRequired):
        provider.execute(None, None, None, {}, execution=None, confinement=None)


def test_command_argv_is_the_s1_shape(tmp_path) -> None:
    """Hard stop outermost, env redirect into the single writable root, body last."""
    provider = ClaudeAgentProvider(prompt="do the thing", max_turns=3, budget_seconds=90)
    argv = provider.command_argv(tmp_path, "/somewhere/claude")
    assert argv[0] == "/usr/bin/perl", "the alarm prefix must be outermost"
    assert "alarm" in argv[2]
    assert argv[3] == "90"
    env_block = argv[argv.index("/usr/bin/env") : argv.index("/somewhere/claude")]
    scratch = str(tmp_path / ".claude-scratch")
    for var in ("HOME", "CLAUDE_CONFIG_DIR", "TMPDIR", "CLAUDE_CODE_TMPDIR"):
        assert any(a.startswith(f"{var}={scratch}") for a in env_block), f"{var} must redirect into the scratch"
    assert "DISABLE_AUTOUPDATER=1" in env_block
    body = argv[argv.index("/somewhere/claude") :]
    assert body[1:3] == ["-p", "do the thing"]
    assert body[body.index("--allowed-tools") + 1] == "Write,Edit,Read"
    assert body[body.index("--max-turns") + 1] == "3"


def _clear_claude_auth_env(monkeypatch) -> None:
    for var in (
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "SHEPHERD_NO_CREDENTIAL_SEEDING",
        "SHEPHERD_ALLOW_KEYLESS_CLAUDE",
    ):
        monkeypatch.delenv(var, raising=False)


def test_claude_auth_prefers_env_credentials(monkeypatch) -> None:
    """Env-carried credentials win; no host login is read."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _found(b"{}"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert claude_auth_mode() == "api_key"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")
    assert claude_auth_mode() == "oauth_token"


def test_claude_auth_uses_host_login_with_opt_out(monkeypatch) -> None:
    """Keyless + signed-in CLI → subscription seeding; opt-out env disables it."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _found(b"{}"))
    assert claude_auth_mode() == "subscription_login"
    monkeypatch.setenv("SHEPHERD_NO_CREDENTIAL_SEEDING", "1")
    assert claude_auth_mode() is None


def test_claude_auth_none_without_any_credentials(monkeypatch) -> None:
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _absent())
    assert claude_auth_mode() is None


def test_headless_execute_seeds_login_into_scratch_and_scrubs(tmp_path, monkeypatch) -> None:
    """Keyless launch seeds .credentials.json (0600) into the scratch config; scrub removes it."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _found(b'{"probe": true}'))
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)
    seen = {}

    class _Proc:
        returncode = 1
        stderr = "refused for the probe"
        stdout = ""

    class _Cap:
        working_path = str(tmp_path)

        def launch_confined(self, command, confinement):
            cred = tmp_path / ".claude-scratch" / "config" / ".credentials.json"
            seen["present"] = cred.is_file()
            seen["mode"] = cred.stat().st_mode & 0o777 if cred.is_file() else None
            return _Proc()

    provider = ClaudeHeadlessProvider(prompt="x")
    with pytest.raises(RuntimeError):
        provider.execute(None, None, None, {}, execution=_Cap(), confinement=object())
    assert seen["present"] is True
    assert seen["mode"] == 0o600
    assert not (tmp_path / ".claude-scratch").exists()


def test_headless_execute_does_not_seed_when_env_key_present(tmp_path, monkeypatch) -> None:
    """With an env credential the scratch config stays empty — no host login is touched."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(
        providers_module,
        "_read_host_claude_login",
        lambda: (_ for _ in ()).throw(AssertionError("host login must not be read")),
    )
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)
    seen = {}

    class _Proc:
        returncode = 1
        stderr = "refused for the probe"
        stdout = ""

    class _Cap:
        working_path = str(tmp_path)

        def launch_confined(self, command, confinement):
            seen["cred_absent"] = not (tmp_path / ".claude-scratch" / "config" / ".credentials.json").exists()
            return _Proc()

    provider = ClaudeHeadlessProvider(prompt="x")
    with pytest.raises(RuntimeError):
        provider.execute(None, None, None, {}, execution=_Cap(), confinement=object())
    assert seen["cred_absent"] is True


def test_headless_argv_is_uncapped_by_default(tmp_path) -> None:
    """No ``max_turns`` set → no ``--max-turns`` flag; the budget alarm is the bound."""
    argv = ClaudeHeadlessProvider(prompt="do the thing").command_argv(tmp_path, "/somewhere/claude")
    assert "--max-turns" not in argv
    scratch = tmp_path / ".claude-scratch" / "tmp"
    assert f"CLAUDE_CODE_TMPDIR={scratch}" in argv
    assert f"TMPDIR={scratch}" in argv
    # The wall-clock alarm still rides the argv as the always-on guardrail.
    assert argv[0] == "/usr/bin/perl"
    assert argv[3] == "240"


def test_headless_argv_passes_explicit_turn_cap(tmp_path) -> None:
    """An explicit ``max_turns`` opts into a hard turn cap via ``--max-turns``."""
    argv = ClaudeHeadlessProvider(prompt="do the thing", max_turns=8, budget_seconds=90).command_argv(
        tmp_path, "/somewhere/claude"
    )
    assert argv[argv.index("--max-turns") + 1] == "8"
    assert argv[3] == "90"


def test_provider_requires_a_prompt() -> None:
    """The prompt is the body — an empty one is a caller bug, not an API call."""
    provider = ClaudeAgentProvider()

    class _Cap:
        working_path = "/nowhere"

    with pytest.raises(ValueError, match="needs a prompt"):
        provider.execute(None, None, None, {}, execution=_Cap(), confinement=object())


# A faithful (trimmed) headless not-logged-in envelope: the CLI reports the auth
# failure *inside* a well-formed stream-json result and still exits 1, with the
# reason ~900 chars before the trailing bookkeeping fields a tail-slice surfaces.
_NOT_LOGGED_IN_STDOUT = (
    '{"type":"assistant","message":{"content":[{"type":"text",'
    '"text":"Not logged in \\u00b7 Please run /login"}],"error":"authentication_failed"}}\n'
    '{"type":"result","subtype":"success","is_error":true,'
    '"result":"Not logged in \\u00b7 Please run /login","usage":{"service_tier":"standard",'
    '"inference_geo":"","iterations":[],"speed":"standard"},"modelUsage":{},'
    '"permission_denials":[],"terminal_reason":"completed","fast_mode_state":"off",'
    '"uuid":"00000000-0000-0000-0000-000000000000"}\n'
)


# An org-policy denial: valid credential, but the account/organization is not
# permitted (HTTP 403). The human message is in `result`, `api_error_status:403`
# is the machine signal, and the model was never called (empty modelUsage).
_ORG_403_STDOUT = (
    '{"type":"assistant","message":{"content":[{"type":"text",'
    '"text":"Your organization has disabled Claude subscription access for this account."}],'
    '"error":"permission_error"}}\n'
    '{"type":"result","subtype":"success","is_error":true,"api_error_status":403,'
    '"result":"Your organization has disabled Claude subscription access for this account.",'
    '"usage":{"iterations":[]},"modelUsage":{},"terminal_reason":"completed",'
    '"uuid":"00000000-0000-0000-0000-000000000000"}\n'
)


def _run_headless_with_proc(tmp_path, monkeypatch, proc):
    """Drive ClaudeHeadlessProvider.execute against a fake confined process.

    Opts into ``SHEPHERD_ALLOW_KEYLESS_CLAUDE`` so the body actually launches:
    these tests exercise the *CLI-envelope diagnosis* of a returned proc, not the
    keyless preflight (which is covered separately below)."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setenv("SHEPHERD_ALLOW_KEYLESS_CLAUDE", "1")
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _absent())
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)

    class _Cap:
        working_path = str(tmp_path)

        def launch_confined(self, command, confinement):
            return proc

    provider = ClaudeHeadlessProvider(prompt="x")
    return provider.execute(None, None, None, {}, execution=_Cap(), confinement=object())


def test_headless_auth_failure_surfaces_cli_reason_and_remedy(tmp_path, monkeypatch) -> None:
    """rc=1 not-logged-in envelope → the CLI's own reason + an actionable remedy,
    not a blind tail-slice that drops the cause (the reporter's opaque case)."""
    from shepherd_dialect.provider_runtime import ProviderInvocationError

    class _Proc:
        returncode = 1
        stderr = ""
        stdout = _NOT_LOGGED_IN_STDOUT

    with pytest.raises(ProviderInvocationError) as excinfo:
        _run_headless_with_proc(tmp_path, monkeypatch, _Proc())

    message = str(excinfo.value)
    assert message.startswith("confined body refused (rc=1)")
    assert "Not logged in" in message, "the CLI's own reason must be surfaced, not dropped"
    assert "CLAUDE_CODE_OAUTH_TOKEN" in message
    assert "ANTHROPIC_API_KEY" in message
    failed = excinfo.value.provider_events[-1]
    assert failed.payload["failure_classification"] == "auth_failure"
    # the durable trace keeps the full envelope, not just a 300-char tail
    assert failed.payload["stdout_length"] == len(_NOT_LOGGED_IN_STDOUT)


def test_agent_provider_auth_failure_is_actionable(tmp_path, monkeypatch) -> None:
    """The legacy ClaudeAgentProvider gets the same actionable reason + remedy
    (it raises RuntimeError, not ProviderInvocationError, and records no events)."""
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)

    class _Proc:
        returncode = 1
        stderr = ""
        stdout = _NOT_LOGGED_IN_STDOUT

    class _Cap:
        working_path = str(tmp_path)

        def launch_confined(self, command, confinement):
            return _Proc()

    provider = ClaudeAgentProvider(prompt="x")
    with pytest.raises(RuntimeError, match="Not logged in") as excinfo:
        provider.execute(None, None, None, {}, execution=_Cap(), confinement=object())
    message = str(excinfo.value)
    assert message.startswith("confined body refused (rc=1)")
    assert "CLAUDE_CODE_OAUTH_TOKEN" in message


def test_headless_root_permission_failure_is_actionable(tmp_path, monkeypatch) -> None:
    """The rootful `--dangerously-skip-permissions` refusal gets its own remedy."""
    from shepherd_dialect.provider_runtime import ProviderInvocationError

    class _Proc:
        returncode = 1
        stderr = "--dangerously-skip-permissions cannot be used with root/sudo privileges for security reasons"
        stdout = ""

    with pytest.raises(ProviderInvocationError) as excinfo:
        _run_headless_with_proc(tmp_path, monkeypatch, _Proc())
    message = str(excinfo.value)
    assert "non-root user" in message
    assert excinfo.value.provider_events[-1].payload["failure_classification"] == "root_permission"


def test_headless_access_denied_403_is_classified(tmp_path, monkeypatch) -> None:
    """An org-policy 403 is `access_denied` (not `auth_failure`): the human message
    is surfaced, the 403 status is preserved, and the remedy is not "re-login"."""
    from shepherd_dialect.provider_runtime import ProviderInvocationError

    class _Proc:
        returncode = 1
        stderr = ""
        stdout = _ORG_403_STDOUT

    with pytest.raises(ProviderInvocationError) as excinfo:
        _run_headless_with_proc(tmp_path, monkeypatch, _Proc())

    message = str(excinfo.value)
    assert "disabled Claude subscription access" in message, "the CLI's own reason must be surfaced"
    assert "organization policy" in message or "organization" in message
    assert "setup-token" not in message, "a 403 is not a login problem; do not steer to re-login first"
    payload = excinfo.value.provider_events[-1].payload
    assert payload["failure_classification"] == "access_denied"
    assert payload["cli_api_error_status"] == 403
    assert payload["cli_is_error"] is True
    assert payload["cli_assistant_error"] == "permission_error"


def test_access_denied_classified_from_assistant_error_without_status() -> None:
    """A `permission_error` assistant message classifies `access_denied` even when the
    envelope omits `api_error_status` and the `result` text matches no policy phrase —
    the extracted assistant error must drive classification, not just be recorded."""
    stdout = (
        '{"type":"assistant","message":{"content":[{"type":"text","text":"..."}],'
        '"error":"permission_error"}}\n'
        '{"type":"result","subtype":"success","is_error":true,'
        '"result":"Request failed with status 403","modelUsage":{},'
        '"terminal_reason":"completed","uuid":"0"}\n'
    )
    diagnosis = providers_module._diagnose_claude_cli_failure(1, stdout, "")
    assert diagnosis.classification == "access_denied"
    assert diagnosis.cli_api_error_status is None
    assert diagnosis.cli_assistant_error == "permission_error"
    assert "setup-token" not in (diagnosis.remedy or ""), "a 403 is not a login problem"


def test_access_denied_classified_from_bare_403_result_text() -> None:
    """A bare `403`/`forbidden` in the result text classifies `access_denied` even with
    no assistant error and no structured status (a differently-phrased policy denial)."""
    stdout = (
        '{"type":"result","subtype":"success","is_error":true,'
        '"result":"HTTP 403 Forbidden returned by the API","modelUsage":{},"uuid":"0"}\n'
    )
    diagnosis = providers_module._diagnose_claude_cli_failure(1, stdout, "")
    assert diagnosis.classification == "access_denied"


def test_headless_alarm_kill_maps_to_budget_exhausted(tmp_path, monkeypatch) -> None:
    """SIGALRM (rc -14) from the budget alarm is a trace-preserving Exhausted, not a refusal."""
    from shepherd_dialect.nucleus import BudgetExhausted

    class _Proc:
        returncode = -14
        stderr = ""
        stdout = ""

    with pytest.raises(BudgetExhausted, match="budget exceeded"):
        _run_headless_with_proc(tmp_path, monkeypatch, _Proc())


def test_headless_alarm_kill_hints_at_hung_body_when_silent(tmp_path, monkeypatch) -> None:
    """rc=-14 with zero output reads as a hung body (stale CLI / blocked network),
    not "the model ran long"; when the model produced output, no hint is added."""
    from shepherd_dialect.nucleus import BudgetExhausted

    class _Silent:
        returncode = -14
        stderr = ""
        stdout = ""

    with pytest.raises(BudgetExhausted, match="hung before starting"):
        _run_headless_with_proc(tmp_path, monkeypatch, _Silent())

    class _Ran:
        returncode = -14
        stderr = ""
        stdout = '{"type":"assistant","message":{"content":[{"type":"text","text":"working..."}]}}'

    with pytest.raises(BudgetExhausted) as excinfo:
        _run_headless_with_proc(tmp_path, monkeypatch, _Ran())
    assert "hung before starting" not in str(excinfo.value)


class _RecordingCap:
    """A fake ExecutionCapability that records whether launch_confined ran."""

    def __init__(self, tmp_path, proc=None):
        self.working_path = str(tmp_path)
        self.launched = False
        self._proc = proc

    def launch_confined(self, command, confinement):
        self.launched = True
        return self._proc


def _headless_with_cap(monkeypatch, cap, *, host_login, allow_keyless=False):
    """Run ClaudeHeadlessProvider.execute against a recording cap, with env cleared."""
    _clear_claude_auth_env(monkeypatch)
    if allow_keyless:
        monkeypatch.setenv("SHEPHERD_ALLOW_KEYLESS_CLAUDE", "1")
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: host_login)
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)
    provider = ClaudeHeadlessProvider(prompt="x")
    return provider.execute(None, None, None, {}, execution=cap, confinement=object())


def test_headless_refuses_keyless_launch_before_confinement(tmp_path, monkeypatch) -> None:
    """No env credential and no host login → refuse *before* launch_confined, naming all
    three exits; the failed event says launch_attempted:false (a preflight, not a jail denial)."""
    from shepherd_dialect.provider_runtime import ProviderInvocationError

    cap = _RecordingCap(tmp_path)
    with pytest.raises(ProviderInvocationError) as excinfo:
        _headless_with_cap(monkeypatch, cap, host_login=_absent())

    assert cap.launched is False, "a known-keyless run must not spend a confined launch"
    message = str(excinfo.value)
    assert "CLAUDE_CODE_OAUTH_TOKEN" in message
    assert "ANTHROPIC_API_KEY" in message
    assert "SHEPHERD_ALLOW_KEYLESS_CLAUDE" in message
    failed = excinfo.value.provider_events[-1]
    assert failed.payload["failure_classification"] == "auth_missing"
    assert failed.payload["error_type"] == "ClaudeAuthMissing"
    assert failed.payload["launch_attempted"] is False
    assert failed.payload["auth_mode"] == "none"


def test_headless_keyless_allow_flag_permits_launch(tmp_path, monkeypatch) -> None:
    """SHEPHERD_ALLOW_KEYLESS_CLAUDE=1 opts a wrapper back into the launch path."""
    from shepherd_dialect.provider_runtime import ProviderInvocationError

    class _Proc:
        returncode = 1
        stderr = ""
        stdout = _NOT_LOGGED_IN_STDOUT

    cap = _RecordingCap(tmp_path, _Proc())
    with pytest.raises(ProviderInvocationError):  # the CLI still fails, but the body ran
        _headless_with_cap(monkeypatch, cap, host_login=_absent(), allow_keyless=True)
    assert cap.launched is True


def test_headless_refuses_expired_login_before_confinement(tmp_path, monkeypatch) -> None:
    """An expired seeded subscription blob is refused before launch as auth_expired —
    a jailed run cannot refresh it, so seeding-and-launching is a guaranteed failure."""
    import time

    from shepherd_dialect.provider_runtime import ProviderInvocationError

    expired = int((time.time() - 3600) * 1000)
    cap = _RecordingCap(tmp_path)
    with pytest.raises(ProviderInvocationError) as excinfo:
        _headless_with_cap(monkeypatch, cap, host_login=_found(b'{"claudeAiOauth":{"expiresAt":%d}}' % expired))

    assert cap.launched is False
    failed = excinfo.value.provider_events[-1]
    assert failed.payload["failure_classification"] == "auth_expired"
    assert failed.payload["error_type"] == "ClaudeAuthExpired"
    assert failed.payload["launch_attempted"] is False
    assert "CLAUDE_CODE_OAUTH_TOKEN" in str(excinfo.value)


def test_claude_auth_status_env_and_absent(monkeypatch) -> None:
    """Env credentials pass; no credentials is a hard offline fail."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _absent())
    status = providers_module.claude_auth_status()
    assert status.mode is None
    assert status.ok is False

    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    status = providers_module.claude_auth_status()
    assert status.mode == "api_key"
    assert status.ok is True


def test_claude_auth_status_hard_fails_on_expired_subscription_blob(monkeypatch) -> None:
    """A readable-but-expired login is a hard fail (a jailed run cannot refresh it);
    a valid blob is ok-but-unverified; an unrecognized shape is ok-but-unverified."""
    import time

    _clear_claude_auth_env(monkeypatch)
    expired = int((time.time() - 3600) * 1000)
    valid = int((time.time() + 3600) * 1000)

    monkeypatch.setattr(
        providers_module, "_read_host_claude_login", lambda: _found(b'{"claudeAiOauth":{"expiresAt":%d}}' % expired)
    )
    status = providers_module.claude_auth_status()
    assert status.mode == "subscription_login"
    assert status.ok is False
    assert "expired" in status.detail

    monkeypatch.setattr(
        providers_module, "_read_host_claude_login", lambda: _found(b'{"claudeAiOauth":{"expiresAt":%d}}' % valid)
    )
    status = providers_module.claude_auth_status()
    assert status.ok is True
    assert "not verified" in status.detail

    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _found(b'{"unexpected":"shape"}'))
    status = providers_module.claude_auth_status()
    assert status.ok is True
    assert "not verified" in status.detail


def test_claude_auth_status_names_the_keyless_source(monkeypatch) -> None:
    """A `mode is None` verdict names the source that failed, not a flat "no credentials"."""
    _clear_claude_auth_env(monkeypatch)

    # Seeding disabled by env is distinct from "nothing found".
    monkeypatch.setenv("SHEPHERD_NO_CREDENTIAL_SEEDING", "1")
    status = providers_module.claude_auth_status()
    assert status.ok is False
    assert "seeding is disabled" in status.detail
    monkeypatch.delenv("SHEPHERD_NO_CREDENTIAL_SEEDING")

    # A keychain denial/timeout is distinguishable from a clean "not found".
    monkeypatch.setattr(
        providers_module,
        "_read_host_claude_login",
        lambda: _HostLoginLookup(None, (("macos_keychain", "keychain_timeout"),)),
    )
    assert "keychain lookup timed out" in providers_module.claude_auth_status().detail

    monkeypatch.setattr(
        providers_module,
        "_read_host_claude_login",
        lambda: _HostLoginLookup(None, (("macos_keychain", "keychain_failed"),)),
    )
    assert "denied or failed" in providers_module.claude_auth_status().detail

    # An actionable earlier status (unreadable file) is surfaced even when a later
    # attempt terminates the trail with a plain "not found" — the trail is scanned
    # whole, not just its last status.
    monkeypatch.setattr(
        providers_module,
        "_read_host_claude_login",
        lambda: _HostLoginLookup(
            None,
            (
                ("default_config", "default_config_unreadable"),
                ("macos_keychain", "keychain_not_found"),
            ),
        ),
    )
    assert "unreadable" in providers_module.claude_auth_status().detail


def test_read_host_login_records_source_trail_without_secrets(tmp_path, monkeypatch) -> None:
    """The real reader returns a `(source_class, status)` trail — no paths, no bytes —
    and continues past a missing configured source to the default file."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module.sys, "platform", "linux")
    cfg = tmp_path / "cfgdir"
    cfg.mkdir()
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / ".credentials.json").write_bytes(b'{"claudeAiOauth":{"expiresAt":1}}')
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))  # dir exists, credential file does not
    monkeypatch.setattr(providers_module.Path, "home", classmethod(lambda cls: home))

    lookup = providers_module._read_host_claude_login()
    assert lookup.blob == b'{"claudeAiOauth":{"expiresAt":1}}'
    assert lookup.source == "default_config"
    assert lookup.attempts[0] == ("configured_config", "configured_config_missing")
    assert lookup.attempts[-1] == ("default_config", "default_config_found")
    # The trail is source classes + coarse statuses only — never a path or bytes.
    flat = repr(lookup.attempts)
    assert str(cfg) not in flat
    assert str(home) not in flat
    assert "expiresAt" not in flat


@pytest.mark.parametrize("keychain", ["fresh", "expired", "missing", "denied", "timeout"])
def test_expired_default_login_uses_fresh_keychain_or_preserves_expiry(tmp_path, monkeypatch, keychain) -> None:
    """A real browser-login refresh must survive a stale default file without hiding lookup failures."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(providers_module.sys, "platform", "darwin")
    monkeypatch.setattr(providers_module.time, "time", lambda: 10)
    monkeypatch.setattr(providers_module.Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / ".claude").mkdir()
    stale = b'{"claudeAiOauth":{"expiresAt":1}}'
    fresh = b'{"claudeAiOauth":{"expiresAt":20000}}'
    (tmp_path / ".claude/.credentials.json").write_bytes(stale)

    def lookup(command, **kwargs):
        assert command == ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"]
        assert kwargs["timeout"] == 10
        if keychain == "timeout":
            raise subprocess.TimeoutExpired(command, 10)
        code = {"fresh": 0, "expired": 0, "missing": 44, "denied": 1}[keychain]
        return subprocess.CompletedProcess(command, code, stdout=fresh if keychain == "fresh" else stale)

    monkeypatch.setattr(providers_module.subprocess, "run", lookup)
    resolution = providers_module._resolve_claude_auth_diagnostic()
    assert resolution.blob == (fresh if keychain == "fresh" else stale)
    assert resolution.source == ("macos_keychain" if keychain == "fresh" else "default_config")
    assert providers_module.claude_auth_status().ok is (keychain == "fresh")
    assert resolution.attempts[0] == ("default_config", "default_config_expired")
    assert str(tmp_path) not in repr(resolution.attempts)
    assert "expiresAt" not in repr(resolution.attempts)


@pytest.mark.parametrize("source", ["configured_config", "default_config"])
def test_explicit_or_current_login_never_queries_keychain(tmp_path, monkeypatch, source) -> None:
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(providers_module.sys, "platform", "darwin")
    monkeypatch.setattr(providers_module.time, "time", lambda: 10)
    monkeypatch.setattr(providers_module.Path, "home", classmethod(lambda cls: tmp_path))
    config = tmp_path / ".claude"
    config.mkdir()
    blob = b'{"claudeAiOauth":{"expiresAt":20000}}'
    if source == "configured_config":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        blob = b'{"claudeAiOauth":{"expiresAt":1}}'
    (config / ".credentials.json").write_bytes(blob)

    def forbidden(*args, **kwargs):
        raise AssertionError("unexpected keychain lookup")

    monkeypatch.setattr(providers_module.subprocess, "run", forbidden)
    resolution = providers_module._resolve_claude_auth_diagnostic()
    assert resolution.source == source
    assert resolution.blob == blob


def test_keychain_not_found_is_not_a_credential_source() -> None:
    assert _HostLoginLookup(None, (("macos_keychain", "keychain_not_found"),)).source is None


def test_probe_claude_auth_reports_not_logged_in(monkeypatch) -> None:
    """The live probe classifies a not-logged-in envelope as a failed auth."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "t")  # env auth ⇒ no seeding needed
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)

    class _Proc:
        returncode = 1
        stdout = _NOT_LOGGED_IN_STDOUT
        stderr = ""

    monkeypatch.setattr(providers_module.subprocess, "run", lambda *a, **k: _Proc())
    ok, detail = providers_module.probe_claude_auth()
    assert ok is False
    assert "Not logged in" in detail


def test_probe_claude_auth_success(monkeypatch) -> None:
    """A clean success envelope authenticates."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)

    class _Proc:
        returncode = 0
        stdout = '{"type":"result","subtype":"success","is_error":false,"result":"ok","usage":{}}'
        stderr = ""

    monkeypatch.setattr(providers_module.subprocess, "run", lambda *a, **k: _Proc())
    ok, detail = providers_module.probe_claude_auth()
    assert ok is True
    assert "authenticated" in detail


def test_probe_claude_auth_no_credentials(monkeypatch) -> None:
    """No resolvable credential is a failed probe, not a crash."""
    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setattr(providers_module, "_read_host_claude_login", lambda: _absent())
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: "/fake/claude" if cmd == "claude" else None)
    ok, detail = providers_module.probe_claude_auth()
    assert ok is False
    assert "no signed-in `claude` login found" in detail


def test_providers_import_no_sdk_and_no_legacy_reach() -> None:
    """CLI-direct posture: the dialect's dependency set is unchanged by W1."""
    probe = (
        "import sys\n"
        "import shepherd_dialect.providers\n"
        "bad = [m for m in sys.modules if m.startswith(('claude_agent_sdk', 'shepherd_providers', 'shepherd_core'))]\n"
        "print(','.join(bad) or 'none')\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "none"


def test_headless_shell_uses_only_owned_scratch_and_records_command_digest(tmp_path, monkeypatch):
    """A keyless CLI double creates the UID-scoped shell snapshot and returns a Bash event."""
    import hashlib
    import json
    import os
    import subprocess
    from types import SimpleNamespace

    _clear_claude_auth_env(monkeypatch)
    monkeypatch.setenv("SHEPHERD_ALLOW_KEYLESS_CLAUDE", "1")
    monkeypatch.setenv("SHEPHERD_NO_CREDENTIAL_SEEDING", "1")
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "outside"))
    cli = tmp_path / "claude"
    command = "/bin/sh ./check.sh"
    transcript = [
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call",
                        "name": "Bash",
                        "input": {"command": command, "description": "private description"},
                    }
                ]
            },
        },
        {
            "type": "user",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "call",
                        "content": "passed",
                    }
                ]
            },
        },
        {"type": "result", "is_error": False, "result": "done"},
    ]
    cli.write_text(
        '#!/bin/sh\nset -eu\ntest "$CLAUDE_CODE_TMPDIR" = "$TMPDIR"\n'
        'mkdir -p "$CLAUDE_CODE_TMPDIR/claude-$(id -u)/project"\n'
        "cat <<'RESULT'\n" + "\n".join(map(json.dumps, transcript)) + "\nRESULT\n"
    )
    cli.chmod(0o700)
    monkeypatch.setattr(providers_module.shutil, "which", lambda cmd: str(cli) if cmd == "claude" else None)
    confinement = object()

    class FakeExecution:
        working_path = str(tmp_path)
        identity = SimpleNamespace(scope_instance_id="own", scope_name="test")

        def launch_confined(self, argv, spec):
            assert spec is confinement
            result = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, check=True)
            snapshots = tmp_path / ".claude-scratch" / "tmp" / f"claude-{os.getuid()}" / "project"
            assert snapshots.is_dir()
            return result

    result = ClaudeHeadlessProvider(prompt="check").execute(
        None, None, None, {}, execution=FakeExecution(), confinement=confinement
    )
    assert not (tmp_path / ".claude-scratch").exists()
    assert not (tmp_path / "outside").exists()
    (event,) = [item for item in result.provider_events if item.kind == "tool.call.started"]
    assert event.payload["command_digest"] == "sha256:" + hashlib.sha256(command.encode()).hexdigest()
    assert command not in repr(event.payload)
    assert "private description" not in repr(event.payload)
