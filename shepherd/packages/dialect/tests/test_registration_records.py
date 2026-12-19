"""Canonical admission and prepared record algebra, without importing submitted code."""

import base64
import copy
import hashlib
import io
import json

import pytest

from shepherd_dialect.workspace_control.registration_records import (
    CEILING_INTENT_DERIVE,
    CEILING_INTENT_EXPLICIT,
    CEILING_INTENT_LITERAL,
    CEILING_PROVENANCE_METADATA_KEY,
    DERIVED_FROM_CALLABLE_METADATA_KEY,
    FRAME_BYTES,
    REQUEST_SCHEMA,
    RegistrationRequest,
    bounded_bytes,
)


def request_value(source=b"def work() -> int: return 7\n"):
    sha = hashlib.sha256(source).hexdigest()
    return {
        "schema": REQUEST_SCHEMA,
        "operation_id": "one",
        "context_id": "1" * 32,
        "expected_world_oid": None,
        "task_id": "work",
        "base_version": None,
        "task_image": {
            "schema": "vcs_core.file_image.v1",
            "entries": [
                {"path": ".", "kind": "directory", "mode": 493},
                {"path": "task", "kind": "directory", "mode": 493},
                {"path": "task/work.py", "kind": "file", "mode": 292, "size": len(source), "sha256": sha},
            ],
        },
        "content": {sha: base64.b64encode(source).decode()},
        "entrypoint": {"module": "work", "qualname": "work"},
        "environment": {},
        "intrinsic_policy": {},
        "ceiling_intent": CEILING_INTENT_LITERAL,
        "declared_dependencies": {},
        "provenance": {"produced_by_run": None, "derived_from": None, "source_identity": None},
        "metadata": {},
    }


def test_request_canonical_roundtrip_and_detached_input():
    data = request_value()
    request = RegistrationRequest.from_json(data)
    data["environment"]["CHANGED"] = "yes"
    assert request.to_json()["environment"] == {}
    assert RegistrationRequest.read_frame(io.BytesIO(request.canonical_bytes + b"\n")) == request
    assert request.captured_image().manifest.ref.digest.startswith("sha256:")


def test_v3_literal_empty_policy_request_roundtrips_without_request_provenance():
    data = request_value()
    request = RegistrationRequest.from_json(data)
    restored = request.to_json()
    assert restored["intrinsic_policy"] == {}
    assert restored["ceiling_intent"] == CEILING_INTENT_LITERAL
    assert CEILING_PROVENANCE_METADATA_KEY not in restored["metadata"]
    assert request.canonical_bytes == bounded_bytes(data)


@pytest.mark.parametrize("metadata", [{}, {CEILING_PROVENANCE_METADATA_KEY: "derive-prepared-ceiling.v1"}])
def test_v2_request_fails_closed_even_with_old_metadata_marker(metadata):
    data = request_value()
    data.pop("ceiling_intent")
    data["schema"] = "shepherd.registration_request.v2"
    data["metadata"] = metadata
    with pytest.raises(ValueError, match="unsupported registration request epoch"):
        RegistrationRequest.from_json(data)
    with pytest.raises(ValueError, match="unsupported registration request epoch"):
        RegistrationRequest.read_frame(io.BytesIO(bounded_bytes(data) + b"\n"))


def test_v3_request_requires_ceiling_intent():
    data = request_value()
    data.pop("ceiling_intent")
    with pytest.raises(ValueError):
        RegistrationRequest.from_json(data)


@pytest.mark.parametrize(
    ("intent", "intrinsic_policy"),
    [
        (CEILING_INTENT_DERIVE, {}),
        (CEILING_INTENT_EXPLICIT, {"may_default": "ReadWrite"}),
        (CEILING_INTENT_LITERAL, {}),
    ],
)
def test_v3_ceiling_intent_is_explicit_and_policy_consistent(intent, intrinsic_policy):
    data = request_value()
    data["ceiling_intent"] = intent
    data["intrinsic_policy"] = intrinsic_policy
    assert RegistrationRequest.from_json(data).to_json()["ceiling_intent"] == intent


@pytest.mark.parametrize(
    ("intent", "intrinsic_policy"),
    [
        (CEILING_INTENT_DERIVE, {"may_default": "ReadWrite"}),
        (CEILING_INTENT_EXPLICIT, {}),
        (CEILING_INTENT_LITERAL, {"may_default": "ReadOnly"}),
        ("unknown", {}),
    ],
)
def test_v3_ceiling_intent_mismatch_refuses_at_admission(intent, intrinsic_policy):
    data = request_value()
    data["ceiling_intent"] = intent
    data["intrinsic_policy"] = intrinsic_policy
    with pytest.raises(ValueError, match="ceiling intent"):
        RegistrationRequest.from_json(data)


def test_v3_derive_and_literal_empty_policies_select_distinct_preparation_envelopes():
    from shepherd_dialect.workspace_control.registration import _preparation_envelope

    literal = RegistrationRequest.from_json(request_value()).to_json()
    derived = RegistrationRequest.from_json({**request_value(), "ceiling_intent": CEILING_INTENT_DERIVE}).to_json()
    assert literal["intrinsic_policy"] == derived["intrinsic_policy"] == {}
    assert _preparation_envelope(literal)["schema"] == "shepherd.prepare_declaration.v1"
    assert _preparation_envelope(derived)["schema"] == "shepherd.prepare_declaration.v2"


@pytest.mark.parametrize("reserved_key", [CEILING_PROVENANCE_METADATA_KEY, DERIVED_FROM_CALLABLE_METADATA_KEY])
def test_v3_request_refuses_reserved_provenance_metadata(reserved_key):
    data = request_value()
    data["metadata"] = {reserved_key: "derive-prepared-ceiling.v1"}
    with pytest.raises(ValueError, match="reserved provenance"):
        RegistrationRequest.from_json(data)


def test_effectful_request_applies_core_environment_policy() -> None:
    data = request_value()
    data["environment"] = {"MODE": "x" * 65_536}
    with pytest.raises(ValueError, match="environment exceeds"):
        RegistrationRequest.from_json(data)


@pytest.mark.parametrize(
    "change",
    [
        {"task_id": ""},
        {"task_id": "work@v1"},
        {"base_version": 1},
        {"context_id": "other"},
        {"expected_world_oid": True},
        {"schema": "shepherd.registration_request.v0"},
        {"environment": {"PYTHONPATH": "host"}},
        {"environment": {"X": float("inf")}},
        {"intrinsic_policy": {"may_default": "Unbounded"}},
        {"content": {}},
        {"extra": None},
        {"declared_dependencies": {"a.b": {"task_id": "x", "selector": "active"}}},
        {"provenance": {"produced_by_run": None, "derived_from": ["mutable"], "source_identity": None}},
    ],
)
def test_invalid_request_refuses_at_construction(change):
    with pytest.raises((TypeError, ValueError)):
        RegistrationRequest.from_json({**request_value(), **change})


@pytest.mark.parametrize("raw", [b'{"schema":1,"schema":2}', b'{"x":1e999}', b'{"x":"\xff"}', b'{"x":NaN}'])
def test_strict_wire_refuses_invalid_encoding_duplicate_keys_and_numbers(raw):
    with pytest.raises(ValueError):
        RegistrationRequest(raw)


def test_noncanonical_wire_and_bounded_framing_refuse():
    value = request_value()
    with pytest.raises(ValueError, match="canonical"):
        RegistrationRequest(json.dumps(value).encode())
    with pytest.raises(ValueError, match="framing"):
        RegistrationRequest.read_frame(io.BytesIO(b"{}"))
    stream = io.BytesIO(b" " * (FRAME_BYTES + 10) + b"\n")
    with pytest.raises(ValueError, match="limit"):
        RegistrationRequest.read_frame(stream)
    assert stream.tell() == FRAME_BYTES + 1


def test_content_limit_exact_boundary_and_changed_bytes():
    request = RegistrationRequest.from_json(request_value(b"x" * (4 * 1024 * 1024)))
    assert len(request.captured_image().blobs[0].data) == 4 * 1024 * 1024
    with pytest.raises(ValueError, match="bounds"):
        RegistrationRequest.from_json(request_value(b"x" * (4 * 1024 * 1024 + 1)))
    changed = copy.deepcopy(request_value())
    key = next(iter(changed["content"]))
    changed["content"][key] = base64.b64encode(b"X" * changed["task_image"]["entries"][-1]["size"]).decode()
    with pytest.raises(ValueError, match="manifest"):
        RegistrationRequest(bounded_bytes(changed))


def test_alias_elaboration_and_default_order():
    from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration

    namespace = {}
    exec(
        "from typing import TypeVar\ntry:\n    from typing import TypeAliasType\nexcept ImportError:\n    from typing_extensions import TypeAliasType\n"
        "T = TypeVar('T')\nValues = TypeAliasType('Values', dict[str, tuple[T, ...]], type_params=(T,))\n"
        "def work(value: Values[int] = {'z': (3,), 'a': (1,)}) -> int: pass",
        namespace,
    )
    contract = normalize_declaration(namespace["work"], intrinsic_policy={})
    assert list(contract.bind_values().arguments["value"]) == ["z", "a"]
    assert contract.bind_values().arguments["value"]["z"] == (3,)


@pytest.mark.parametrize("path", ["task/café.py", "task/你好.py"])
def test_unicode_manifest_keeps_image_owner_canonical_identity_through_frame_readback(path):
    from vcs_core.file_images import FileImageManifest

    data = request_value()
    data["task_image"]["entries"][-1]["path"] = path
    manifest = FileImageManifest.from_json(data["task_image"])
    request = RegistrationRequest.from_json(data)
    restored = RegistrationRequest.read_frame(io.BytesIO(request.canonical_bytes + b"\n"))
    assert restored.captured_image().manifest == manifest
    assert restored.captured_image().manifest.ref == manifest.ref


@pytest.mark.parametrize("change", ["schema", "extra", "mode", "order"])
def test_manifest_adapter_does_not_normalize_invalid_image_records(change):
    data = request_value()
    manifest = data["task_image"]
    if change == "schema":
        manifest["schema"] = "unknown"
    elif change == "extra":
        manifest["extra"] = True
    elif change == "mode":
        manifest["entries"][-1]["mode"] = True
    else:
        manifest["entries"].reverse()
    with pytest.raises(ValueError):
        RegistrationRequest.from_json(data)


def test_duplicate_content_digest_cannot_hide_an_inconsistent_file_size():
    data = request_value()
    entry = data["task_image"]["entries"][-1]
    data["task_image"]["entries"].insert(2, {**entry, "path": "task/other.py", "size": entry["size"] + 1})
    with pytest.raises(ValueError, match="inconsistent sizes"):
        RegistrationRequest.from_json(data)


@pytest.mark.parametrize("annotation", ["set[int]", "object", "bytes", "type[int]", "Any", "list[GitRepo]"])
def test_unsupported_worker_types_have_deliberate_refusal(annotation):
    from shepherd_dialect.workspace_control.declaration_worker import normalize_declaration

    namespace = {}
    exec(f"from typing import Any\nfrom shepherd import GitRepo\ndef work(value: {annotation}) -> int: pass", namespace)
    with pytest.raises(ValueError, match=r"unsupported|supported|prepared"):
        normalize_declaration(namespace["work"], intrinsic_policy={})


def test_request_accepts_writable_policy_without_issuing_authority():
    request = RegistrationRequest.from_json(
        {**request_value(), "intrinsic_policy": {"may_default": "ReadWrite"}, "ceiling_intent": CEILING_INTENT_EXPLICIT}
    )
    assert request.to_json()["intrinsic_policy"] == {"may_default": "ReadWrite"}
    assert "authority" not in request.to_json()


@pytest.mark.parametrize(
    ("producer", "identity"),
    [("run-1", None), (None, "world:" + "1" * 40 + ":path:work.py"), ("run-1", "world:" + "1" * 40 + ":path:work.py")],
)
def test_inert_registration_request_refuses_producer_attribution(producer, identity):
    data = request_value()
    data["provenance"].update(produced_by_run=producer, source_identity=identity)
    with pytest.raises(ValueError, match="producer attribution"):
        RegistrationRequest.from_json(data)
