from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256
from typing import NoReturn, cast
from uuid import UUID

from app.core.types import JsonValue
from app.core.utils.json_guards import is_json_list, is_json_mapping

_KEY_VERSION = "v1"
_TURN_FINGERPRINT_VERSION = "v1"
_MAX_TURN_METADATA_LENGTH = 16_384
_MAX_THREAD_SOURCE_LENGTH = 128
_UUID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

_SESSION_ID_HEADER = "session-id"
_THREAD_ID_HEADER = "thread-id"
_TURN_METADATA_HEADER = "x-codex-turn-metadata"

_SESSION_ID_FIELD = "session_id"
_THREAD_ID_FIELD = "thread_id"
_TURN_ID_FIELD = "turn_id"
_PARENT_THREAD_ID_FIELD = "parent_thread_id"
_THREAD_SOURCE_FIELD = "thread_source"
_METADATA_FIELDS = frozenset(
    {
        _SESSION_ID_FIELD,
        _THREAD_ID_FIELD,
        _TURN_ID_FIELD,
        _PARENT_THREAD_ID_FIELD,
        _THREAD_SOURCE_FIELD,
    }
)


class CodexIdentityErrorCode(StrEnum):
    REQUIRED = "codex_session_identity_required"
    MALFORMED = "codex_session_identity_malformed"
    CONFLICT = "codex_session_identity_conflict"


_ERROR_MESSAGES = {
    CodexIdentityErrorCode.REQUIRED: "Codex session identity is required.",
    CodexIdentityErrorCode.MALFORMED: "Codex session identity is malformed.",
    CodexIdentityErrorCode.CONFLICT: "Codex session identity signals conflict.",
}


class CodexIdentityError(ValueError):
    """A prompt-safe canonical identity failure with a stable public code."""

    def __init__(self, code: CodexIdentityErrorCode, *, field: str | None = None) -> None:
        self.code = code
        self.field = field
        super().__init__(_ERROR_MESSAGES[code])


class CodexTenantKind(StrEnum):
    API_KEY = "api_key"
    ANONYMOUS = "anonymous"


@dataclass(frozen=True, slots=True)
class CodexTenantScope:
    """Opaque tenant scope derived exclusively from trusted server context."""

    kind: CodexTenantKind
    key: str


class CodexIdentityAliasKind(StrEnum):
    ROOT_SESSION = "root_session"
    THREAD = "thread"
    TURN = "turn"


@dataclass(frozen=True, slots=True)
class CodexIdentityAlias:
    """A tenant-scoped, hashed alias safe to persist or expose internally."""

    kind: CodexIdentityAliasKind
    key: str


@dataclass(frozen=True, slots=True)
class CodexTurnMetadata:
    session_id: UUID
    thread_id: UUID
    turn_id: UUID
    parent_thread_id: UUID | None = None
    thread_source: str | None = None


@dataclass(frozen=True, slots=True)
class CodexSessionIdentity:
    tenant_scope: CodexTenantScope
    root_session_id: UUID
    thread_id: UUID
    turn_id: UUID
    parent_thread_id: UUID | None = None
    thread_source: str | None = None

    @property
    def policy_key(self) -> str:
        return _opaque_key("codex-policy", self.tenant_scope.key, str(self.root_session_id))

    @property
    def activity_key(self) -> str:
        return _opaque_key("codex-activity", self.tenant_scope.key, str(self.root_session_id))

    @property
    def affinity_key(self) -> str:
        return _opaque_key("codex-affinity", self.tenant_scope.key, str(self.root_session_id))

    @property
    def transport_affinity_key(self) -> str:
        """Keep one upstream transport per concrete Codex thread.

        Session policy and account stickiness remain rooted at ``root_session_id``.
        The HTTP bridge transport cannot safely multiplex sibling threads because
        some upstream incremental events do not carry a response identifier.
        """

        return _opaque_key(
            "codex-transport-affinity",
            self.tenant_scope.key,
            str(self.root_session_id),
            str(self.thread_id),
        )

    @property
    def root_alias_key(self) -> str:
        return _alias_key(self.tenant_scope, CodexIdentityAliasKind.ROOT_SESSION, self.root_session_id)

    @property
    def thread_alias_key(self) -> str:
        return _alias_key(self.tenant_scope, CodexIdentityAliasKind.THREAD, self.thread_id)

    @property
    def turn_alias_key(self) -> str:
        return _alias_key(self.tenant_scope, CodexIdentityAliasKind.TURN, self.turn_id)

    @property
    def parent_thread_alias_key(self) -> str | None:
        if self.parent_thread_id is None:
            return None
        return _alias_key(self.tenant_scope, CodexIdentityAliasKind.THREAD, self.parent_thread_id)

    @property
    def aliases(self) -> tuple[CodexIdentityAlias, ...]:
        aliases = [
            CodexIdentityAlias(CodexIdentityAliasKind.ROOT_SESSION, self.root_alias_key),
            CodexIdentityAlias(CodexIdentityAliasKind.THREAD, self.thread_alias_key),
            CodexIdentityAlias(CodexIdentityAliasKind.TURN, self.turn_alias_key),
        ]
        parent_key = self.parent_thread_alias_key
        if parent_key is not None and parent_key != self.thread_alias_key:
            aliases.append(CodexIdentityAlias(CodexIdentityAliasKind.THREAD, parent_key))
        return tuple(aliases)

    @property
    def turn_metadata(self) -> CodexTurnMetadata:
        return CodexTurnMetadata(
            session_id=self.root_session_id,
            thread_id=self.thread_id,
            turn_id=self.turn_id,
            parent_thread_id=self.parent_thread_id,
            thread_source=self.thread_source,
        )


@dataclass(frozen=True, slots=True)
class _PartialTurnMetadata:
    session_id: UUID | None
    thread_id: UUID | None
    turn_id: UUID | None
    parent_thread_id: UUID | None
    thread_source: str | None
    present_fields: frozenset[str]


class _MalformedMetadataJson(ValueError):
    pass


def resolve_tenant_scope(
    *,
    api_key_id: str | None = None,
    anonymous_scope: str | None = None,
) -> CodexTenantScope:
    """Build an opaque tenant namespace from authenticated server-side context."""

    if api_key_id is not None and anonymous_scope is not None:
        raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field="tenant_scope")
    if api_key_id is None and anonymous_scope is None:
        raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field="tenant_scope")

    if api_key_id is not None:
        value = _validated_scope_component(api_key_id)
        kind = CodexTenantKind.API_KEY
    else:
        value = _validated_scope_component(cast(str, anonymous_scope))
        kind = CodexTenantKind.ANONYMOUS

    return CodexTenantScope(kind=kind, key=_opaque_key("codex-tenant", kind.value, value))


def resolve_codex_native_identity_alias(
    value: str,
    *,
    tenant_scope: CodexTenantScope,
    kind: CodexIdentityAliasKind,
) -> CodexIdentityAlias:
    """Derive one tenant-scoped alias from a native Codex UUID.

    Native subprotocols such as alpha-search carry a root session UUID in
    their payload but omit the canonical Responses identity headers.  The raw
    value is only a lookup candidate: callers must still resolve the returned
    opaque alias against an already persisted session in the same tenant.
    """

    try:
        native_id = UUID(value.strip())
    except (AttributeError, ValueError) as exc:
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=kind.value) from exc
    return CodexIdentityAlias(kind=kind, key=_alias_key(tenant_scope, kind, native_id))


def resolve_codex_session_identity(
    headers: Mapping[str, str],
    *,
    tenant_scope: CodexTenantScope,
    client_metadata: Mapping[str, JsonValue] | None = None,
) -> CodexSessionIdentity:
    """Resolve current Codex headers and corroborate any payload metadata.

    The current ``Session-Id`` and ``Thread-Id`` headers plus
    ``X-Codex-Turn-Metadata`` establish identity. Payload ``client_metadata``
    can only corroborate those values; it never fills a missing header field.
    Other continuity/cache signals are deliberately outside this resolver.
    """

    root_session_id = _resolve_uuid_header(headers, _SESSION_ID_HEADER, _SESSION_ID_FIELD)
    thread_id = _resolve_uuid_header(headers, _THREAD_ID_HEADER, _THREAD_ID_FIELD)
    metadata = _resolve_turn_metadata_header(headers)

    _require_equal(root_session_id, metadata.session_id, _SESSION_ID_FIELD)
    _require_equal(thread_id, metadata.thread_id, _THREAD_ID_FIELD)
    _corroborate_client_metadata(client_metadata, metadata)

    return CodexSessionIdentity(
        tenant_scope=tenant_scope,
        root_session_id=root_session_id,
        thread_id=thread_id,
        turn_id=metadata.turn_id,
        parent_thread_id=metadata.parent_thread_id,
        thread_source=metadata.thread_source,
    )


def resolve_codex_websocket_turn_identity(
    headers: Mapping[str, str],
    *,
    tenant_scope: CodexTenantScope,
    client_metadata: Mapping[str, JsonValue] | None,
) -> CodexSessionIdentity:
    """Resolve one WebSocket turn under the stable handshake identity.

    ``Session-Id`` and ``Thread-Id`` belong to the WebSocket handshake and
    therefore constrain the connection for its whole lifetime.  The canonical
    turn metadata inside each ``response.create`` supplies that message's
    current ``turn_id``.  Handshake turn metadata is only a compatibility
    projection of the turn that opened the socket and cannot pin later turns
    to that first identifier.
    """

    root_session_id = _resolve_uuid_header(headers, _SESSION_ID_HEADER, _SESSION_ID_FIELD)
    thread_id = _resolve_uuid_header(headers, _THREAD_ID_HEADER, _THREAD_ID_FIELD)

    handshake_metadata = _resolve_optional_websocket_handshake_metadata(headers)
    if handshake_metadata is not None:
        _require_equal(root_session_id, cast(UUID, handshake_metadata.session_id), _SESSION_ID_FIELD)
        _require_equal(thread_id, cast(UUID, handshake_metadata.thread_id), _THREAD_ID_FIELD)

    turn_metadata = _resolve_client_turn_metadata(client_metadata)
    _require_equal(root_session_id, turn_metadata.session_id, _SESSION_ID_FIELD)
    _require_equal(thread_id, turn_metadata.thread_id, _THREAD_ID_FIELD)

    return CodexSessionIdentity(
        tenant_scope=tenant_scope,
        root_session_id=root_session_id,
        thread_id=thread_id,
        turn_id=turn_metadata.turn_id,
        parent_thread_id=turn_metadata.parent_thread_id,
        thread_source=turn_metadata.thread_source,
    )


def resolve_codex_identity(
    headers: Mapping[str, str],
    *,
    tenant_scope: CodexTenantScope,
    client_metadata: Mapping[str, JsonValue] | None = None,
) -> CodexSessionIdentity:
    """Concise alias for :func:`resolve_codex_session_identity`."""

    return resolve_codex_session_identity(
        headers,
        tenant_scope=tenant_scope,
        client_metadata=client_metadata,
    )


def fingerprint_latest_user_turn(input_value: JsonValue) -> str | None:
    """Hash all user content that could belong to the current turn.

    The request must already have passed Responses input normalization. A single
    user item preserves the original fingerprint contract. Multiple user items
    receive a distinct hash namespace covering their complete ordered content
    rather than silently trusting only the final item. ``None`` means that no
    user-role item is present, as is expected for continuations.
    """

    contents = _user_turn_contents(input_value)
    if contents is None:
        return None
    if len(contents) == 1:
        namespace = "codex-latest-user-turn"
        fingerprint_value: JsonValue = contents[0]
    else:
        namespace = "codex-latest-user-turn-group"
        fingerprint_value = contents
    canonical = _canonical_json(fingerprint_value)

    material = f"{namespace}:{_TURN_FINGERPRINT_VERSION}\0{canonical}".encode("utf-8")
    return sha256(material).hexdigest()


def render_latest_user_turn(input_value: JsonValue) -> str | None:
    """Render the complete ordered text-only user envelope for classification.

    ``None`` denotes a non-user continuation. An empty string denotes user
    content that cannot be represented completely by the classifier contract;
    the classifier already maps empty input to a fail-closed ``indeterminate``
    result. Multiple user items are serialized together with ordered JSON
    boundaries. Images, files, and unknown or non-text content blocks in any
    item reject the whole envelope rather than producing an authoritative
    partial rendering. Callers must keep the returned canonical JSON in memory
    only.
    """

    contents = _user_turn_contents(input_value)
    if contents is None:
        return None
    if not all(_classifier_can_represent_user_content(content) for content in contents):
        return ""
    rendered_value: JsonValue = contents[0] if len(contents) == 1 else contents
    return _canonical_json(rendered_value)


def _canonical_json(value: JsonValue) -> str:
    try:
        return json.dumps(
            _to_builtin_json(value),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError, RecursionError):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="latest_user_turn") from None


def _user_turn_contents(input_value: JsonValue) -> list[JsonValue] | None:
    if isinstance(input_value, str):
        return [input_value]
    if not is_json_list(input_value):
        return None

    contents: list[JsonValue] = []
    for item in input_value:
        if not is_json_mapping(item) or item.get("role") != "user":
            continue
        if "content" not in item:
            raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="latest_user_turn")
        contents.append(item["content"])
    return contents or None


def _classifier_can_represent_user_content(content: JsonValue) -> bool:
    if isinstance(content, str):
        return bool(content.strip())
    if not is_json_list(content) or not content:
        return False

    has_nonempty_text = False
    for part in content:
        if not is_json_mapping(part) or part.get("type") != "input_text":
            return False
        text = part.get("text")
        if not isinstance(text, str):
            return False
        has_nonempty_text = has_nonempty_text or bool(text.strip())
    return has_nonempty_text


def _to_builtin_json(value: JsonValue) -> bool | int | float | str | None | list[object] | dict[str, object]:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        return value
    if isinstance(value, list):
        return [_to_builtin_json(item) for item in value]
    if isinstance(value, Mapping):
        output: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("JSON object key must be a string")
            output[key] = _to_builtin_json(item)
        return output
    raise TypeError("unsupported JSON value")


def _validated_scope_component(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="tenant_scope")
    return value.strip()


def _resolve_uuid_header(headers: Mapping[str, str], header_name: str, field: str) -> UUID:
    values = _header_values(headers, header_name)
    if not values:
        raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field=field)
    parsed_values = {_parse_uuid(value, field=field) for value in values}
    if len(parsed_values) != 1:
        raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field=field)
    return next(iter(parsed_values))


def _resolve_turn_metadata_header(headers: Mapping[str, str]) -> CodexTurnMetadata:
    values = _header_values(headers, _TURN_METADATA_HEADER)
    if not values:
        raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field="turn_metadata")

    parsed_values = {_parse_required_turn_metadata(value) for value in values}
    if len(parsed_values) != 1:
        raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field="turn_metadata")
    return next(iter(parsed_values))


def _resolve_optional_websocket_handshake_metadata(
    headers: Mapping[str, str],
) -> _PartialTurnMetadata | None:
    values = _header_values(headers, _TURN_METADATA_HEADER)
    if not values:
        return None

    parsed_values = {_parse_turn_metadata_value(value, require_identity=False) for value in values}
    if len(parsed_values) != 1:
        raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field="turn_metadata")
    metadata = next(iter(parsed_values))
    for field in (_SESSION_ID_FIELD, _THREAD_ID_FIELD):
        if field not in metadata.present_fields:
            raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field=field)
    return metadata


def _header_values(headers: Mapping[str, str], header_name: str) -> tuple[str, ...]:
    values: list[str] = []
    for key, value in headers.items():
        if not isinstance(key, str) or key.lower() != header_name:
            continue
        if not isinstance(value, str) or not value.strip():
            raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=header_name)
        values.append(value.strip())
    return tuple(values)


def _parse_required_turn_metadata(raw_value: object) -> CodexTurnMetadata:
    partial = _parse_turn_metadata_value(raw_value, require_identity=True)
    return CodexTurnMetadata(
        session_id=cast(UUID, partial.session_id),
        thread_id=cast(UUID, partial.thread_id),
        turn_id=cast(UUID, partial.turn_id),
        parent_thread_id=partial.parent_thread_id,
        thread_source=partial.thread_source,
    )


def _parse_turn_metadata_value(
    raw_value: object,
    *,
    require_identity: bool,
) -> _PartialTurnMetadata:
    if isinstance(raw_value, str):
        mapping = _load_metadata_json(raw_value)
    elif is_json_mapping(raw_value):
        mapping = cast(Mapping[str, object], raw_value)
    else:
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="turn_metadata")
    return _parse_turn_metadata_mapping(mapping, require_identity=require_identity)


def _load_metadata_json(raw_value: str) -> Mapping[str, object]:
    if len(raw_value) > _MAX_TURN_METADATA_LENGTH:
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="turn_metadata")
    try:
        decoded = json.loads(
            raw_value,
            object_pairs_hook=_object_without_duplicate_keys,
            parse_constant=_reject_non_json_number,
        )
    except (json.JSONDecodeError, _MalformedMetadataJson, RecursionError, UnicodeError):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="turn_metadata") from None
    if not isinstance(decoded, Mapping):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="turn_metadata")
    return cast(Mapping[str, object], decoded)


def _object_without_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    output: dict[str, object] = {}
    for key, value in pairs:
        if key in output:
            raise _MalformedMetadataJson
        output[key] = value
    return output


def _reject_non_json_number(_value: str) -> NoReturn:
    raise _MalformedMetadataJson


def _parse_turn_metadata_mapping(
    mapping: Mapping[str, object],
    *,
    require_identity: bool,
) -> _PartialTurnMetadata:
    present_fields = frozenset(field for field in _METADATA_FIELDS if field in mapping)
    if require_identity:
        for field in (_SESSION_ID_FIELD, _THREAD_ID_FIELD, _TURN_ID_FIELD):
            if field not in present_fields:
                raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field=field)

    session_id = _parse_present_uuid(mapping, present_fields, _SESSION_ID_FIELD)
    thread_id = _parse_present_uuid(mapping, present_fields, _THREAD_ID_FIELD)
    turn_id = _parse_present_uuid(mapping, present_fields, _TURN_ID_FIELD)
    parent_thread_id = _parse_optional_uuid(mapping, present_fields, _PARENT_THREAD_ID_FIELD)
    thread_source = _parse_thread_source(mapping, present_fields)

    return _PartialTurnMetadata(
        session_id=session_id,
        thread_id=thread_id,
        turn_id=turn_id,
        parent_thread_id=parent_thread_id,
        thread_source=thread_source,
        present_fields=present_fields,
    )


def _parse_present_uuid(mapping: Mapping[str, object], present_fields: frozenset[str], field: str) -> UUID | None:
    if field not in present_fields:
        return None
    return _parse_uuid(mapping[field], field=field)


def _parse_optional_uuid(
    mapping: Mapping[str, object],
    present_fields: frozenset[str],
    field: str,
) -> UUID | None:
    if field not in present_fields or mapping[field] is None:
        return None
    return _parse_uuid(mapping[field], field=field)


def _parse_thread_source(mapping: Mapping[str, object], present_fields: frozenset[str]) -> str | None:
    if _THREAD_SOURCE_FIELD not in present_fields or mapping[_THREAD_SOURCE_FIELD] is None:
        return None
    value = mapping[_THREAD_SOURCE_FIELD]
    if not isinstance(value, str):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=_THREAD_SOURCE_FIELD)
    normalized = value.strip()
    if not normalized or len(normalized) > _MAX_THREAD_SOURCE_LENGTH:
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=_THREAD_SOURCE_FIELD)
    return normalized


def _parse_uuid(value: object, *, field: str) -> UUID:
    if not isinstance(value, str):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=field)
    normalized = value.strip()
    if not _UUID_PATTERN.fullmatch(normalized):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=field)
    try:
        parsed = UUID(normalized)
    except ValueError:
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=field) from None
    if parsed.int == 0:
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field=field)
    return parsed


def _corroborate_client_metadata(
    client_metadata: Mapping[str, JsonValue] | None,
    authoritative: CodexTurnMetadata,
) -> None:
    if client_metadata is None:
        return
    if not isinstance(client_metadata, Mapping):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="client_metadata")

    if any(field in client_metadata for field in _METADATA_FIELDS):
        candidate = _parse_turn_metadata_value(client_metadata, require_identity=False)
        _corroborate_candidate(candidate, authoritative)

    for key, raw_value in client_metadata.items():
        if not isinstance(key, str) or key.lower() != _TURN_METADATA_HEADER:
            continue
        if not isinstance(raw_value, (str, Mapping)):
            raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="client_metadata")
        candidate = _parse_turn_metadata_value(raw_value, require_identity=False)
        _corroborate_candidate(candidate, authoritative)


def _resolve_client_turn_metadata(
    client_metadata: Mapping[str, JsonValue] | None,
) -> CodexTurnMetadata:
    if client_metadata is None:
        raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field="turn_metadata")
    if not isinstance(client_metadata, Mapping):
        raise CodexIdentityError(CodexIdentityErrorCode.MALFORMED, field="client_metadata")

    raw_values = [
        raw_value
        for key, raw_value in client_metadata.items()
        if isinstance(key, str) and key.lower() == _TURN_METADATA_HEADER
    ]
    if not raw_values:
        raise CodexIdentityError(CodexIdentityErrorCode.REQUIRED, field="turn_metadata")
    parsed_values = {_parse_required_turn_metadata(raw_value) for raw_value in raw_values}
    if len(parsed_values) != 1:
        raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field="turn_metadata")
    authoritative = next(iter(parsed_values))
    _corroborate_client_metadata(client_metadata, authoritative)
    return authoritative


def _corroborate_candidate(candidate: _PartialTurnMetadata, authoritative: CodexTurnMetadata) -> None:
    authoritative_values: Mapping[str, object] = {
        _SESSION_ID_FIELD: authoritative.session_id,
        _THREAD_ID_FIELD: authoritative.thread_id,
        _TURN_ID_FIELD: authoritative.turn_id,
        _PARENT_THREAD_ID_FIELD: authoritative.parent_thread_id,
        _THREAD_SOURCE_FIELD: authoritative.thread_source,
    }
    candidate_values: Mapping[str, object] = {
        _SESSION_ID_FIELD: candidate.session_id,
        _THREAD_ID_FIELD: candidate.thread_id,
        _TURN_ID_FIELD: candidate.turn_id,
        _PARENT_THREAD_ID_FIELD: candidate.parent_thread_id,
        _THREAD_SOURCE_FIELD: candidate.thread_source,
    }
    for field in candidate.present_fields:
        if candidate_values[field] != authoritative_values[field]:
            raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field=field)


def _require_equal(left: UUID, right: UUID, field: str) -> None:
    if left != right:
        raise CodexIdentityError(CodexIdentityErrorCode.CONFLICT, field=field)


def _alias_key(scope: CodexTenantScope, kind: CodexIdentityAliasKind, value: UUID) -> str:
    return _opaque_key("codex-alias", scope.key, kind.value, str(value))


def _opaque_key(namespace: str, *parts: str) -> str:
    canonical = json.dumps(
        [namespace, _KEY_VERSION, *parts],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    digest = sha256(canonical.encode("utf-8")).hexdigest()
    return f"{namespace}:{_KEY_VERSION}:{digest}"
