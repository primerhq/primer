"""Declarative REST-to-tool metadata and trusted in-process dispatch.

The REST route owns behaviour: a generated tool sends an ASGI request through the app, so validation, dependencies,
access checks and RFC 7807 handlers are the HTTP ones. The only extra trust is an object-identity marker in the ASGI
scope, set by :class:`_TrustedAsgiApp`, which no header or value can select.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import re
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal, TypeVar, get_args, get_origin
from urllib.parse import quote

import anyio
import httpx
from fastapi import FastAPI, Request
from fastapi.dependencies.utils import get_dependant
from fastapi.routing import APIRoute, _IncludedRouter, request_response
from starlette.responses import Response, StreamingResponse
from starlette.types import Send

from primer.access.person import Person, person_for_tool
from primer.common.preview_paths import missing_paths
from primer.common.shielded import run_in_background
from primer.model.chat import Tool, ToolCallResult
from primer.model.except_ import ConfigError
from primer.model.principal import PrincipalRef
from primer.model.yield_ import ToolContext
from primer.toolset._describe import make_tool
from primer.toolset.internal import InternalToolsetProvider
from primer.toolset.tool_docs import doc_for


logger = logging.getLogger(__name__)
audit_logger = logging.getLogger("primer.api.route_tool.audit")

MappingState = Literal["curated", "generated", "skip"]
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
_METADATA_ATTR = "__primer_route_tool_metadata__"
_TRUST_SCOPE_KEY = "primer.route_tool_dispatch"
_TRUST_PERSON_SCOPE_KEY = "primer.route_tool_person"
_TRUST_SESSION_SCOPE_KEY = "primer.route_tool_session_id"
_TRUST_TURN_SCOPE_KEY = "primer.route_tool_turn_no"
_TRUST_ORIGIN_SCOPE_KEY = "primer.route_tool_originating_credential"
_TRUST_ORIGIN_REF_SCOPE_KEY = "primer.route_tool_originating_ref"
_TRUST_OBJECT = object()
_DISPATCH_DEPTH: ContextVar[int] = ContextVar("primer_route_tool_dispatch_depth", default=0)
_STREAM_CLEANUP_OWNERS: ContextVar[list[asyncio.Task[BaseException | None]] | None] = ContextVar(
    "primer_route_tool_stream_cleanup_owners", default=None,
)
_DISPATCH_TIMEOUT_S = 30.0
_STREAM_CLEANUP_TIMEOUT_S = 1.0
_MAX_RESPONSE_BYTES = 1_048_576
_MAX_LOCAL_REF_DEPTH = 64
_COMPILED_ROUTE_CONTRACT_CACHE_SIZE = 8
_STABLE_ROUTE_PART_CACHE_SIZE = 4_096
_F = TypeVar("_F", bound=Callable[..., Any])


def _freeze_pairs(value: Mapping[str, str] | Sequence[tuple[str, str]] | None) -> tuple[tuple[str, str], ...]:
    if value is None:
        return ()
    items = value.items() if isinstance(value, Mapping) else value
    return tuple(sorted((str(source), str(target)) for source, target in items))


@dataclass(frozen=True)
class RouteToolMetadata:
    """Immutable declaration on an endpoint: ``scoped_id``, or ``resource_id`` plus ``tool_id``. Collisions fail the
    build.
    """

    mapping_state: MappingState = "generated"
    scoped_id: str | None = None
    resource_id: str | None = None
    tool_id: str | None = None
    purpose: str | None = None
    use_when: str | None = None
    argument_overrides: tuple[tuple[str, str], ...] = ()
    read_only: bool | None = None
    yields: bool = False
    requires_workspace: bool = False
    required_role: str | None = None
    interruptible: bool | None = None
    aggregation_id: str | None = None
    skip_code: str | None = None
    methods: frozenset[str] = frozenset()
    #: Argument paths the tool's approval card may show and draws first, checked against the argument schema at build.
    #: ``None`` declares nothing; ``()`` is a card that shows no value.
    preview_args: tuple[str, ...] | None = None
    preview_lead: tuple[str, ...] | None = None
    #: The scoped ids a curated route publishes, in declared order; None otherwise.
    curated_tool_ids: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.curated_tool_ids is not None:
            object.__setattr__(self, "curated_tool_ids", tuple(self.curated_tool_ids))
        if self.scoped_id is not None and self.scoped_id.count("__") != 1:
            raise ValueError("scoped_id must be '<toolset>__<tool>'")
        if self.mapping_state == "skip" and not self.skip_code:
            raise ValueError("skip route metadata requires skip_code")
        if self.mapping_state != "skip" and self.skip_code is not None:
            raise ValueError("skip_code is valid only for skipped routes")
        if self.methods and any(method not in _HTTP_METHODS for method in self.methods):
            raise ValueError(f"unsupported route-tool method set: {sorted(self.methods)}")
        if self.mapping_state == "curated" and not self.curated_tool_ids:
            raise ValueError("curated route metadata requires curated_tool_ids")
        if self.mapping_state != "curated" and self.curated_tool_ids is not None:
            raise ValueError("curated_tool_ids is valid only for curated routes")
        if self.curated_tool_ids is not None and any(
            item.count("__") != 1 for item in self.curated_tool_ids
        ):
            raise ValueError("curated_tool_ids entries must be '<toolset>__<tool>'")
        if self.curated_tool_ids is not None and len(set(self.curated_tool_ids)) != len(self.curated_tool_ids):
            raise ValueError("curated_tool_ids must not contain duplicate ids")


def route_tool(
    *,
    mapping_state: MappingState = "generated",
    scoped_id: str | None = None,
    resource_id: str | None = None,
    tool_id: str | None = None,
    purpose: str | None = None,
    use_when: str | None = None,
    argument_overrides: Mapping[str, str] | Sequence[tuple[str, str]] | None = None,
    read_only: bool | None = None,
    yields: bool = False,
    requires_workspace: bool = False,
    required_role: str | None = None,
    interruptible: bool | None = None,
    aggregation_id: str | None = None,
    skip_code: str | None = None,
    methods: Sequence[str] = (),
    preview_args: Sequence[str] | None = None,
    preview_lead: Sequence[str] | None = None,
    curated_tool_ids: Sequence[str] | None = None,
) -> Callable[[_F], _F]:
    """Attach one REST-to-tool declaration to an endpoint; ``preview_args``/``preview_lead`` declare its approval
    card.
    """

    metadata = RouteToolMetadata(
        mapping_state=mapping_state,
        scoped_id=scoped_id,
        resource_id=resource_id,
        tool_id=tool_id,
        purpose=purpose,
        use_when=use_when,
        argument_overrides=_freeze_pairs(argument_overrides),
        read_only=read_only,
        yields=yields,
        requires_workspace=requires_workspace,
        required_role=required_role,
        interruptible=interruptible,
        aggregation_id=aggregation_id,
        skip_code=skip_code,
        methods=frozenset(method.upper() for method in methods),
        preview_args=tuple(preview_args) if preview_args is not None else None,
        preview_lead=tuple(preview_lead) if preview_lead is not None else None,
        curated_tool_ids=(
            tuple(curated_tool_ids) if curated_tool_ids is not None else None
        ),
    )

    def decorate(endpoint: _F) -> _F:
        existing = tuple(getattr(endpoint, _METADATA_ATTR, ()))
        setattr(endpoint, _METADATA_ATTR, (*existing, metadata))
        return endpoint

    return decorate


_CRUD_OPERATIONS: frozenset[str] = frozenset(
    {"create", "get", "update", "delete", "list", "find"}
)


@dataclass(frozen=True)
class CrudToolDeclaration:
    """One CRUD resource's generated-operation and shared-guard declaration."""

    resource_id: str
    generated_operations: frozenset[str]
    guards: Any = None
    operation_ids: tuple[tuple[str, str], ...] = ()
    #: The verbs a hand-written tool wins, mapped to its ids; ``None`` when the factory generates every verb.
    curated_tool_ids: Mapping[str, Sequence[str]] | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "generated_operations", frozenset(self.generated_operations))
        curated = {
            verb: tuple(ids) for verb, ids in (self.curated_tool_ids or {}).items()
        }
        keys = set(curated)
        if keys & self.generated_operations:
            raise ValueError(
                "curated verb map overlaps generated operations: "
                f"{sorted(keys & self.generated_operations)}"
            )
        if keys | self.generated_operations != _CRUD_OPERATIONS:
            raise ValueError(
                "curated verb map keys plus generated_operations must cover "
                "the CRUD verbs exactly once"
            )
        for ids in curated.values():
            RouteToolMetadata(mapping_state="curated", curated_tool_ids=ids)
        if self.curated_tool_ids is not None:
            object.__setattr__(self, "curated_tool_ids", MappingProxyType(curated))

    @property
    def curated_operations(self) -> frozenset[str]:
        """CRUD verbs whose existing hand-written tool wins publication."""

        return frozenset(self.curated_tool_ids or ())

    def metadata_for(self, operation: str) -> RouteToolMetadata:
        if operation not in _CRUD_OPERATIONS:
            raise ValueError(f"unknown CRUD operation: {operation!r}")
        state: MappingState = "generated" if operation in self.generated_operations else "curated"
        overrides = dict(self.operation_ids)
        curated = self.curated_tool_ids
        return RouteToolMetadata(
            mapping_state=state,
            resource_id=self.resource_id,
            tool_id=overrides.get(operation, operation),
            read_only=operation in {"get", "list", "find"},
            curated_tool_ids=(
                tuple(curated[operation]) if curated and operation in curated else None
            ),
        )


def attach_route_tool_metadata(endpoint: Callable[..., Any], metadata: RouteToolMetadata) -> None:
    """Attach factory-produced metadata without wrapping the endpoint."""

    existing = tuple(getattr(endpoint, _METADATA_ATTR, ()))
    setattr(endpoint, _METADATA_ATTR, (*existing, metadata))


def route_tool_metadata(endpoint: Callable[..., Any]) -> tuple[RouteToolMetadata, ...]:
    """Return endpoint declarations exactly as FastAPI route inspection sees them."""

    return tuple(getattr(endpoint, _METADATA_ATTR, ()))


def canonical_tool_id(value: str) -> str:
    """Canonical provider/tool spelling; deterministic and never lossy-by-suffix."""

    canonical = re.sub(r"[^a-z0-9]+", "_", value.strip().lower()).strip("_")
    if not canonical:
        raise ConfigError(f"route-tool id {value!r} canonicalizes to an empty id")
    return canonical


def _metadata_for(route: APIRoute, method: str) -> RouteToolMetadata | None:
    declarations = route_tool_metadata(route.endpoint)
    matches = [item for item in declarations if not item.methods or method in item.methods]
    if len(matches) > 1:
        raise ConfigError(f"route {method} {route.path} has multiple applicable route-tool declarations")
    return matches[0] if matches else None


def _rewrite_refs(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                item.replace("#/components/schemas/", "#/$defs/")
                if key == "$ref" and isinstance(item, str)
                else _rewrite_refs(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_rewrite_refs(item) for item in value]
    return value


def _tool_schema(value: Any) -> Any:
    """Translate OpenAPI schemas into self-contained Draft 2020-12 nodes."""

    rewritten = _rewrite_refs(value)
    if isinstance(rewritten, dict):
        mapped = {key: _tool_schema(item) for key, item in rewritten.items()}
        is_file = mapped.get("format") == "binary" or isinstance(
            mapped.get("contentMediaType"), str
        )
        if mapped.get("type") == "string" and is_file:
            mapped.setdefault("contentEncoding", "base64")
            mapped.setdefault("contentMediaType", "application/octet-stream")
        return mapped
    if isinstance(rewritten, list):
        return [_tool_schema(item) for item in rewritten]
    return rewritten


def _transitive_definitions(root: Any, definitions: Mapping[str, Any]) -> dict[str, Any]:
    pending: list[str] = []

    def find(node: Any) -> None:
        if isinstance(node, Mapping):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                pending.append(ref.removeprefix("#/$defs/"))
            for item in node.values():
                find(item)
        elif isinstance(node, list):
            for item in node:
                find(item)

    find(root)
    selected: dict[str, Any] = {}
    while pending:
        name = pending.pop()
        if name in selected:
            continue
        if name not in definitions:
            raise ConfigError(f"route-tool schema references missing component {name!r}")
        selected[name] = _tool_schema(definitions[name])
        find(selected[name])
    return {name: selected[name] for name in sorted(selected)}


@dataclass(frozen=True)
class _ArgumentBinding:
    argument: str
    wire_name: str
    location: Literal["path", "query", "header", "body"]
    media_type: str | None = None
    binary_fields: tuple[str, ...] = ()
    explode_query_object: bool = False


def _resolve_local_component_schema(
    value: Any,
    definitions: Mapping[str, Any],
) -> Mapping[str, Any]:
    """Resolve a local component-ref chain, to find which multipart fields need base64 decoding; the schema keeps its
    refs.
    """

    current = value
    seen: set[str] = set()
    for _depth in range(_MAX_LOCAL_REF_DEPTH):
        if not isinstance(current, Mapping):
            return {}
        ref = current.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#/components/schemas/"):
            return current
        name = ref.removeprefix("#/components/schemas/")
        if name in seen:
            raise ConfigError(
                f"route-tool schema has a component reference cycle at {name!r}"
            )
        seen.add(name)
        if name not in definitions:
            raise ConfigError(f"route-tool schema references missing component {name!r}")
        current = definitions[name]
    raise ConfigError(
        f"route-tool schema exceeds {_MAX_LOCAL_REF_DEPTH} local component references"
    )


def _is_multipart_binary_field(
    value: Any,
    definitions: Mapping[str, Any],
) -> bool:
    schema = _resolve_local_component_schema(value, definitions)
    return schema.get("type") == "string" and (
        schema.get("format") == "binary"
        or isinstance(schema.get("contentMediaType"), str)
    )


def derive_argument_schema(
    operation: Mapping[str, Any],
    components: Mapping[str, Any],
    metadata: RouteToolMetadata,
) -> tuple[dict[str, Any], tuple[_ArgumentBinding, ...]]:
    """Derive one self-contained tool schema and its request bindings."""

    overrides = dict(metadata.argument_overrides)
    properties: dict[str, Any] = {}
    required: list[str] = []
    bindings: list[_ArgumentBinding] = []
    definitions = components.get("schemas") or {}
    for parameter in operation.get("parameters") or ():
        location = parameter.get("in")
        if location not in {"path", "query", "header"}:
            continue
        wire_name = str(parameter["name"])
        argument = overrides.get(f"{location}.{wire_name}", overrides.get(wire_name, wire_name))
        if argument in properties:
            raise ConfigError(f"route-tool argument override collides at {argument!r}")
        properties[argument] = _tool_schema(parameter.get("schema") or {})
        if parameter.get("description"):
            properties[argument] = {**properties[argument], "description": parameter["description"]}
        if parameter.get("required"):
            required.append(argument)
        parameter_schema = _resolve_local_component_schema(parameter.get("schema") or {}, definitions)
        explode_query_object = (
            location == "query" and parameter_schema.get("type") == "object"
            and parameter.get("style", "form") == "form" and parameter.get("explode", True)
        )
        bindings.append(_ArgumentBinding(
            argument, wire_name, location, explode_query_object=explode_query_object,
        ))

    request_body = operation.get("requestBody") or {}
    content = request_body.get("content") or {}
    if content:
        preferred = next(
            (kind for kind in ("application/json", "multipart/form-data", "application/x-www-form-urlencoded", "application/octet-stream") if kind in content),
            sorted(content)[0],
        )
        argument = overrides.get("body", "body")
        if argument in properties:
            raise ConfigError(f"route-tool body argument collides at {argument!r}")
        body_schema = (content[preferred] or {}).get("schema") or {}
        properties[argument] = _tool_schema(body_schema)
        if request_body.get("description"):
            properties[argument] = {**properties[argument], "description": request_body["description"]}
        if request_body.get("required"):
            required.append(argument)
        resolved_body_schema = _resolve_local_component_schema(
            body_schema, definitions
        )
        binary_fields = tuple(
            sorted(
                str(name)
                for name, field_schema in (
                    resolved_body_schema.get("properties") or {}
                ).items()
                if _is_multipart_binary_field(field_schema, definitions)
            )
        )
        bindings.append(_ArgumentBinding(argument, "body", "body", preferred, binary_fields))

    schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = sorted(set(required))
    selected = _transitive_definitions(schema, definitions)
    if selected:
        schema["$defs"] = selected
    return schema, tuple(bindings)


def _dependant_names(dependant: Any) -> set[str]:
    names: set[str] = set()

    def walk(dependant: Any) -> None:
        call = getattr(dependant, "call", None)
        if call is not None:
            names.add(getattr(call, "__name__", repr(call)))
        for child in getattr(dependant, "dependencies", ()):
            walk(child)

    walk(dependant)
    return names


def _dependency_names(route: APIRoute) -> set[str]:
    return _dependant_names(route.dependant)


def _required_role(
    route: APIRoute,
    metadata: RouteToolMetadata,
    inherited_dependencies: Sequence[Any] = (),
) -> str:
    if metadata.required_role is not None:
        return metadata.required_role
    names = _dependency_names(route)
    names.update(
        getattr(getattr(dependency, "dependency", None), "__name__", "")
        for dependency in inherited_dependencies
    )
    return "admin" if "require_admin" in names else "user"


def _purpose(route: APIRoute, metadata: RouteToolMetadata) -> str:
    summary = (route.summary or route.name or "Call REST operation").rstrip(".")
    return metadata.purpose or f"{summary}."


def _use_when(route: APIRoute, metadata: RouteToolMetadata) -> str:
    return metadata.use_when or f"Use when the matching {route.path} REST operation is needed."


def _scoped_id(
    route: APIRoute,
    operation: Mapping[str, Any],
    metadata: RouteToolMetadata,
    full_path: str,
) -> tuple[str, str]:
    if metadata.scoped_id is not None:
        return tuple(metadata.scoped_id.split("__", 1))  # type: ignore[return-value]
    if metadata.resource_id is None or metadata.tool_id is None:
        raise ConfigError(
            f"generated route {full_path!r} lacks an explicit scoped_id or resource_id+tool_id"
        )
    return canonical_tool_id(metadata.resource_id), canonical_tool_id(metadata.tool_id)


def _multi_segment_path_params(path: str) -> set[str]:
    """Wire names with Starlette's ``{param:path}`` convertor, whose values may contain ``/``."""
    return {
        name
        for name, convertor in re.findall(r"\{(\w+)(?::(\w+))?\}", path)
        if convertor == "path"
    }


def _format_path(
    path: str,
    bindings: Sequence[_ArgumentBinding],
    arguments: Mapping[str, Any],
    multi_segment: frozenset[str] = frozenset(),
) -> str:
    rendered = path
    for binding in bindings:
        if binding.location == "path":
            value = str(arguments[binding.argument])
            # quote(safe="") leaves ``.``/``..`` and URLs are normalized before routing, so such a value would run a
            # DIFFERENT operation. A ``{param:path}`` value may span segments, but none may be empty, ``.`` or ``..``.
            if binding.wire_name in multi_segment:
                if any(seg in ("", ".", "..") for seg in value.split("/")):
                    raise _InvalidPathArgument(
                        f"path argument {binding.argument!r} may not contain "
                        f"an empty, '.' or '..' segment"
                    )
            elif value in ("", ".", "..") or "/" in value:
                raise _InvalidPathArgument(
                    f"path argument {binding.argument!r} must be a single path segment"
                )
            rendered = rendered.replace("{" + binding.wire_name + "}", quote(value, safe=""))
    return rendered


def _request_parts(
    bindings: Sequence[_ArgumentBinding], arguments: Mapping[str, Any]
) -> tuple[list[tuple[str, str]], dict[str, str], dict[str, Any]]:
    query: list[tuple[str, str]] = []
    headers: dict[str, str] = {}
    body: dict[str, Any] = {}
    # Ordinary query bindings own their wire names even when omitted or aliased.
    # Exploded maps may only supply otherwise unclaimed query keys.
    named_query_keys = {
        binding.wire_name for binding in bindings
        if binding.location == "query" and not binding.explode_query_object
    }
    exploded_query_keys: set[str] = set()
    for binding in bindings:
        if binding.argument not in arguments:
            continue
        value = arguments[binding.argument]
        if binding.location == "query" and binding.explode_query_object:
            # OpenAPI form+explode objects serialize properties as independent
            # query keys, not a Python dict repr under the parameter's name.
            if not isinstance(value, Mapping) or any(
                not isinstance(key, str) or not isinstance(item, (str, int, float, bool))
                for key, item in value.items()
            ):
                raise ConfigError("exploded query parameter must be an object of scalar values")
            if value.keys() & (named_query_keys | exploded_query_keys):
                raise ConfigError("exploded query property collides with another query parameter")
            exploded_query_keys.update(value)
            query.extend((key, str(item).lower() if isinstance(item, bool) else str(item)) for key, item in value.items())
        elif binding.location == "query":
            values = value if isinstance(value, list) else [value]
            query.extend((binding.wire_name, str(item).lower() if isinstance(item, bool) else str(item)) for item in values)
        elif binding.location == "header":
            headers[binding.wire_name] = str(value)
        elif binding.location == "body":
            body = {
                "media_type": binding.media_type,
                "value": value,
                "binary_fields": binding.binary_fields,
            }
    return query, headers, body


def _header_wire_bytes(value: str) -> bytes:
    """Header bytes without HTTPX's ASCII-only encoding: latin-1, as ASGI decodes, else left non-ASCII (never
    ASCII-replaced).
    """
    try:
        return value.encode("latin-1")
    except UnicodeEncodeError:
        return value.encode("utf-8", errors="surrogatepass")


def _body_kwargs(body: Mapping[str, Any]) -> dict[str, Any]:
    if not body:
        return {}
    media_type = body["media_type"]
    value = body["value"]
    if media_type == "application/json":
        return {"json": value}
    if media_type == "multipart/form-data":
        if not isinstance(value, Mapping):
            raise ConfigError("multipart/form-data body must be an object")
        binary_fields = set(body.get("binary_fields") or ())
        data: dict[str, str] = {}
        files: dict[str, tuple[str, bytes, str]] = {}
        for key, item in value.items():
            if key in binary_fields:
                if not isinstance(item, str):
                    raise ConfigError(f"multipart binary field {key!r} must be base64 text")
                try:
                    content = base64.b64decode(item, validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ConfigError(f"multipart binary field {key!r} must be base64 text") from exc
                files[key] = (f"{key}.bin", content, "application/octet-stream")
            else:
                data[key] = item if isinstance(item, str) else json.dumps(item, separators=(",", ":"))
        return {"data": data, "files": files}
    if media_type == "application/x-www-form-urlencoded":
        return {"data": value}
    if media_type == "application/octet-stream":
        if isinstance(value, str):
            try:
                value = base64.b64decode(value, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ConfigError("application/octet-stream body must be base64") from exc
        return {"content": value, "headers": {"content-type": media_type}}
    return {"content": value if isinstance(value, (bytes, str)) else json.dumps(value), "headers": {"content-type": media_type}}


class _TrustedAsgiApp:
    def __init__(self, app: FastAPI, person: Person, *, session_id: str | None = None,
                 turn_no: int | None = None,
                 originating_credential: str | None = None,
                 originating_ref: PrincipalRef | None = None) -> None:
        self._app = app
        self._person = person
        self._session_id = session_id
        self._turn_no = turn_no
        self._originating_credential = originating_credential
        self._originating_ref = originating_ref

    async def __call__(self, scope, receive, send) -> None:
        trusted_scope = dict(scope)
        trusted_scope[_TRUST_SCOPE_KEY] = _TRUST_OBJECT
        trusted_scope[_TRUST_PERSON_SCOPE_KEY] = self._person
        trusted_scope[_TRUST_SESSION_SCOPE_KEY] = self._session_id
        trusted_scope[_TRUST_TURN_SCOPE_KEY] = self._turn_no
        trusted_scope[_TRUST_ORIGIN_SCOPE_KEY] = self._originating_credential
        trusted_scope[_TRUST_ORIGIN_REF_SCOPE_KEY] = self._originating_ref
        await self._app(trusted_scope, receive, send)


class _ResponseLimitExceeded(BaseException):
    """Private control flow that bypasses application exception handlers."""

    def __init__(self, status_code: int | None) -> None:
        self.status_code = status_code


class _ResponseEncodingRejected(BaseException):
    """Non-identity response encoding refused before the first body byte."""

    def __init__(self, status_code: int | None, content_encoding: str) -> None:
        self.status_code = status_code
        self.content_encoding = content_encoding


class _RouteStreamFailed(Exception):
    """A private, fixed-text boundary; provider exception text is never public."""

    def __init__(self, status_code: int | None) -> None:
        super().__init__("generated REST response stream failed")
        self.status_code = status_code


class _InvalidPathArgument(Exception):
    """A path argument that would change which REST route the request lands on:
    empty, a ``.``/``..`` dot segment, or carrying a path separator."""


async def _wait_cleanup_owner(task: asyncio.Task[Any]) -> asyncio.CancelledError | None:
    """Drain a bounded cleanup owner without forwarding caller cancellation."""

    cancelled = None
    with anyio.CancelScope(shield=True):
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
    task.result()
    return cancelled


async def _finish_iterator_close(aclose: Callable[[], Awaitable[None]]) -> BaseException | None:
    """Close with a bound and return the failure instead of raising, so a caller's recorded cancel is not lost behind
    it.
    """
    async def close() -> None:
        with anyio.fail_after(_STREAM_CLEANUP_TIMEOUT_S, shield=True):
            await aclose()

    close_task = asyncio.create_task(close())
    try:
        await run_in_background(
            close_task, what="generated route tool", verb="iterator close",
            wait_s=_STREAM_CLEANUP_TIMEOUT_S,
        )
        if not close_task.done():
            close_task.cancel()
            # Give cooperative cancellation its own bounded settlement. A
            # hostile iterator may suppress it; the shared helper retains it.
            await asyncio.wait({close_task}, timeout=_STREAM_CLEANUP_TIMEOUT_S)
            return TimeoutError("generated iterator close timed out")
        close_task.result()
    except BaseException as exc:
        return exc
    return None


def _contains_response_limit(exc: BaseException) -> bool:
    if isinstance(exc, _ResponseLimitExceeded):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(_contains_response_limit(item) for item in exc.exceptions)
    return False


def _find_response_encoding_rejection(
    exc: BaseException,
) -> _ResponseEncodingRejected | None:
    if isinstance(exc, _ResponseEncodingRejected):
        return exc
    if isinstance(exc, BaseExceptionGroup):
        for item in exc.exceptions:
            found = _find_response_encoding_rejection(item)
            if found is not None:
                return found
    return None


def _non_identity_content_encoding(
    headers: Sequence[tuple[bytes, bytes]],
) -> str | None:
    codings = [
        coding.strip()
        for key, value in headers
        if key.lower() == b"content-encoding"
        for coding in value.decode("latin-1").split(",")
        if coding.strip() and coding.strip().lower() != "identity"
    ]
    return ", ".join(codings) or None


class _ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks: Sequence[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class _BoundedAsgiTransport(httpx.AsyncBaseTransport):
    """ASGI transport that stops the producer at the response byte limit."""

    def __init__(self, app: _TrustedAsgiApp, *, max_response_bytes: int) -> None:
        self._app = app
        self._max_response_bytes = max_response_bytes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if not isinstance(request.stream, httpx.AsyncByteStream):
            raise TypeError("bounded ASGI transport requires an async request stream")

        scope = {
            "type": "http",
            # HTTP spec 2.4: older specs make Starlette use an AnyIO disconnect group whose cancel can interrupt a
            # finalizer.
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": request.method,
            "headers": [(key.lower(), value) for key, value in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "server": (request.url.host, request.url.port),
            "client": ("127.0.0.1", 0),
            "root_path": "",
        }
        request_chunks = request.stream.__aiter__()
        request_complete = False
        response_complete = asyncio.Event()
        response_started = False
        status_code: int | None = None
        response_headers: list[tuple[bytes, bytes]] | None = None
        response_chunks: list[bytes] = []
        response_size = 0
        abort: asyncio.Future[
            _ResponseLimitExceeded | _ResponseEncodingRejected
        ] = asyncio.get_running_loop().create_future()
        abort_hold = asyncio.Event()
        connection_closed = False

        async def receive() -> dict[str, Any]:
            nonlocal request_complete
            if request_complete:
                await response_complete.wait()
                return {"type": "http.disconnect"}
            try:
                chunk = await request_chunks.__anext__()
            except StopAsyncIteration:
                request_complete = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.request", "body": chunk, "more_body": True}

        async def send(message: Mapping[str, Any]) -> None:
            nonlocal response_headers, response_size, response_started, status_code
            if response_complete.is_set():
                return
            if connection_closed or abort.done():
                raise OSError("generated response connection is closed")
            if message["type"] == "http.response.start":
                if response_started:
                    raise RuntimeError("ASGI response started more than once")
                status_code = int(message["status"])
                response_headers = list(message.get("headers", ()))
                response_started = True
                content_encoding = _non_identity_content_encoding(response_headers)
                if content_encoding is not None:
                    abort.set_result(
                        _ResponseEncodingRejected(status_code, content_encoding)
                    )
                    await abort_hold.wait()
                return
            if message["type"] != "http.response.body":
                return
            chunk = message.get("body", b"")
            if chunk and request.method != "HEAD":
                if response_size + len(chunk) > self._max_response_bytes:
                    abort.set_result(_ResponseLimitExceeded(status_code))
                    await abort_hold.wait()
                response_chunks.append(chunk)
                response_size += len(chunk)
            if not message.get("more_body", False):
                response_complete.set()

        # The app task inherits this per-dispatch list; restoring the parent
        # context immediately keeps concurrent dispatches and REST separate.
        cleanup_owners: list[asyncio.Task[BaseException | None]] = []
        token = _STREAM_CLEANUP_OWNERS.set(cleanup_owners)
        try:
            app_task = asyncio.create_task(self._app(scope, receive, send))
        finally:
            _STREAM_CLEANUP_OWNERS.reset(token)
        drain_owner: asyncio.Task[None] | None = None

        async def cancel_app_task() -> None:
            nonlocal connection_closed, drain_owner
            connection_closed = True
            if drain_owner is None:
                async def drain() -> None:
                    # This owner sends exactly one cancellation, regardless
                    # of a provider's historical Task.cancelling() counter.
                    app_task.cancel()
                    await asyncio.wait({app_task})
                    if not app_task.cancelled():
                        app_task.exception()

                async def finish_shutdown() -> None:
                    await run_in_background(
                        drain(), what="generated route tool", verb="producer shutdown",
                        wait_s=_STREAM_CLEANUP_TIMEOUT_S,
                    )
                    # Its deadline can precede the inner close's, so await the bounded owners instead of returning
                    # early.
                    for owner in cleanup_owners:
                        await _wait_cleanup_owner(owner)

                drain_owner = asyncio.create_task(finish_shutdown())
            cancelled = await _wait_cleanup_owner(drain_owner)
            if cancelled is not None:
                raise cancelled

        try:
            done, _pending = await asyncio.wait(
                (app_task, abort),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort in done:
                await cancel_app_task()
                raise abort.result() from None

            try:
                app_task.result()
            except BaseException as exc:
                encoding_rejection = _find_response_encoding_rejection(exc)
                if encoding_rejection is not None:
                    raise _ResponseEncodingRejected(
                        status_code,
                        encoding_rejection.content_encoding,
                    ) from None
                if _contains_response_limit(exc):
                    raise _ResponseLimitExceeded(status_code) from None
                if not isinstance(exc, Exception):
                    raise
                # ServerErrorMiddleware re-raises after a complete error response; a partial 200 then a raise is still a
                # failure.
                if response_started and (
                    status_code < 400 or not response_complete.is_set()
                ):
                    raise _RouteStreamFailed(status_code) from exc
                response_complete.set()
                if status_code is None:
                    status_code = 500
                if response_headers is None:
                    response_headers = []
        finally:
            if not app_task.done():
                await cancel_app_task()

        if not response_complete.is_set():
            raise _RouteStreamFailed(status_code)
        if status_code is None or response_headers is None:
            raise _RouteStreamFailed(status_code)
        return httpx.Response(
            status_code,
            headers=response_headers,
            stream=_ChunkStream(tuple(response_chunks)),
        )


def is_trusted_route_tool_scope(scope: Mapping[str, Any]) -> bool:
    """True only for a scope constructed by this process's private wrapper."""

    return scope.get(_TRUST_SCOPE_KEY) is _TRUST_OBJECT


def trusted_route_tool_person(scope: Mapping[str, Any]) -> Person | None:
    """Return the exact in-process tool person, never a serialized identity."""

    if not is_trusted_route_tool_scope(scope):
        return None
    person = scope.get(_TRUST_PERSON_SCOPE_KEY)
    return person if isinstance(person, Person) else None


def trusted_route_tool_originating_credential(scope: Mapping[str, Any]) -> str | None:
    """The initiating credential's kind for a trusted route-tool scope (``api_token`` for a bearer call), None when
    unknown.
    """

    if not is_trusted_route_tool_scope(scope):
        return None
    return scope.get(_TRUST_ORIGIN_SCOPE_KEY)


def trusted_route_tool_origin_ref(scope: Mapping[str, Any]) -> PrincipalRef | None:
    """The originating :class:`PrincipalRef` of a trusted scope, so the actor is rebuilt with the initiator's real
    kind.
    """

    if not is_trusted_route_tool_scope(scope):
        return None
    ref = scope.get(_TRUST_ORIGIN_REF_SCOPE_KEY)
    return ref if isinstance(ref, PrincipalRef) else None


def _originating_principal_ref(ctx: "ToolContext | None") -> PrincipalRef | None:
    """The run's persisted initiator, else the MCP request's actor as a saved creator would be; None when neither."""
    if ctx is not None and ctx.initiated_by is not None:
        return ctx.initiated_by
    from primer.mcp.server import current_actor  # lazy: the MCP server module is heavy and optional on this path

    actor = current_actor.get()
    return PrincipalRef.from_principal(actor) if actor is not None else None


def calling_session_id(request: Request) -> str | None:
    """The enclosing tool call's session id: provenance only, not authorization, and never from the request."""
    if not is_trusted_route_tool_scope(request.scope):
        return None
    session_id = request.scope.get(_TRUST_SESSION_SCOPE_KEY)
    return session_id if isinstance(session_id, str) else None


def calling_turn_no(request: Request) -> int | None:
    """The generation a session-bound tool ran in, when its server context carries one."""
    if calling_session_id(request) is None:
        return None
    turn = request.scope.get(_TRUST_TURN_SCOPE_KEY)
    return turn if type(turn) is int else None


def _install_stream_cleanup(route: APIRoute) -> bool:
    """Close a trusted route's streaming body when dispatch is aborted."""

    if getattr(route, "_primer_route_tool_stream_cleanup", False):
        return False
    original_get_route_handler = route.get_route_handler

    def get_route_handler() -> Callable[[Request], Awaitable[Response]]:
        original_handler = original_get_route_handler()

        async def close_trusted_stream(request: Request) -> Response:
            response = await original_handler(request)
            if not is_trusted_route_tool_scope(request.scope) or not isinstance(
                response, StreamingResponse
            ):
                return response
            original_stream_response = response.stream_response
            body_iterator = response.body_iterator

            async def stream_response(send: Send) -> None:
                primary: BaseException | None = None
                try:
                    await original_stream_response(send)
                except BaseException as exc:
                    primary = exc
                aclose = getattr(body_iterator, "aclose", None)
                if aclose is not None:
                    # An own task protects closure from raw repeated Task.cancel
                    # as well as AnyIO level cancellation in surrounding scopes.
                    owner = asyncio.create_task(_finish_iterator_close(aclose))
                    owners = _STREAM_CLEANUP_OWNERS.get()
                    if owners is not None:
                        owners.append(owner)
                    cancelled = await _wait_cleanup_owner(owner)
                    primary = primary or cancelled or owner.result()
                if primary is not None:
                    raise primary

            response.stream_response = stream_response
            return response

        return close_trusted_stream

    route.get_route_handler = get_route_handler
    route.app = request_response(get_route_handler())
    route._primer_route_tool_stream_cleanup = True
    return True


def _install_generated_stream_cleanup(routes: Sequence[Any]) -> bool:
    changed = False
    for route in routes:
        if isinstance(route, _IncludedRouter):
            child_changed = _install_generated_stream_cleanup(
                route.original_router.routes
            )
            if child_changed:
                route.original_router._mark_routes_changed()  # noqa: SLF001
            changed = changed or child_changed
        elif isinstance(route, APIRoute) and any(
            metadata.mapping_state == "generated"
            for metadata in route_tool_metadata(route.endpoint)
        ):
            changed = _install_stream_cleanup(route) or changed
    return changed


def _response_result(
    *, status_code: int, headers: Mapping[str, str], content: bytes
) -> ToolCallResult:
    content_type = headers.get("content-type", "").split(";", 1)[0]
    if not content:
        payload: Any = None
    elif content_type in {"application/json", "application/problem+json"} or content_type.endswith("+json"):
        payload = json.loads(content)
    else:
        payload = {
            "content_type": content_type or "application/octet-stream",
            "body_base64": base64.b64encode(content).decode("ascii"),
        }
    return ToolCallResult(
        output=json.dumps(payload, separators=(",", ":"), default=str),
        is_error=status_code >= 400,
    )


@dataclass(frozen=True)
class GeneratedRouteTool:
    operation_id: str
    method: str
    path: str
    metadata: RouteToolMetadata
    bindings: tuple[_ArgumentBinding, ...]
    tool: Tool
    tags: frozenset[str]
    multi_segment_path_params: frozenset[str] = frozenset()


@dataclass(frozen=True)
class GeneratedRouteToolSnapshot:
    """One deterministic, immutable application build of generated providers."""

    operations: tuple[GeneratedRouteTool, ...]
    providers: Mapping[str, InternalToolsetProvider]


# The latest build, for inventory readers; handlers hold the app weakly, so this does not extend its life.
_LATEST_SNAPSHOT: GeneratedRouteToolSnapshot | None = None


@dataclass(frozen=True)
class OperationCoverage:
    """One OpenAPI operation's coverage; ``gap`` means no generated declaration, curated annotation or skip (pinned
    empty).
    """

    operation_id: str
    method: str
    path: str
    state: Literal["generated", "curated", "skip", "gap"]
    tool_ids: tuple[str, ...]
    aggregation_id: str | None
    skip_code: str | None
    route_source: str


def _openapi_path(path: str) -> str:
    """Normalize Starlette converters to their OpenAPI path spelling."""

    return re.sub(r"\{([^}:]+):[^}]+\}", r"{\1}", path)


def coverage_projection(app: FastAPI) -> tuple[OperationCoverage, ...]:
    """Classify every OpenAPI operation from the routes' metadata: deterministic, read-only, cached with the
    snapshot.
    """

    snapshot = getattr(app.state, "generated_route_toolsets", None)
    if not isinstance(snapshot, GeneratedRouteToolSnapshot):
        raise ConfigError(
            "coverage_projection requires the built generated snapshot "
            "(app.state.generated_route_toolsets)"
        )
    cached = getattr(app.state, "tools_universal_coverage", None)
    if cached is not None and cached[0] is snapshot:
        return cached[1]

    declared_generated = {
        item.operation_id: item
        for item in snapshot.operations
    }
    metadata_by: dict[tuple[str, str], RouteToolMetadata | None] = {}
    source_by: dict[tuple[str, str], str] = {}
    for full_path, route, _deps in _walk_api_routes(app.routes):
        for method in sorted((route.methods or set()) & _HTTP_METHODS):
            key = (method, _openapi_path(full_path))
            metadata_by.setdefault(key, _metadata_for(route, method))
            source_by.setdefault(
                key, f"{route.endpoint.__module__}:{route.endpoint.__name__}"
            )

    rows: list[OperationCoverage] = []
    for path, item in app.openapi()["paths"].items():
        for method, operation in item.items():
            if method.upper() not in _HTTP_METHODS | frozenset({"OPTIONS"}):
                continue
            operation_id = operation.get("operationId")
            if not isinstance(operation_id, str) or not operation_id:
                raise ConfigError(
                    f"operation lacks operationId: {method.upper()} {path}"
                )
            key = (method.upper(), path)
            metadata = metadata_by.get(key)
            source = source_by.get(key, "unknown")
            generated = declared_generated.get(operation_id)
            if generated is not None:
                rows.append(
                    OperationCoverage(
                        operation_id,
                        method.upper(),
                        path,
                        "generated",
                        (f"{generated.tool.toolset_id}__{generated.tool.id}",),
                        generated.metadata.aggregation_id,
                        None,
                        source,
                    )
                )
            elif metadata is not None and metadata.mapping_state == "curated":
                rows.append(
                    OperationCoverage(
                        operation_id,
                        method.upper(),
                        path,
                        "curated",
                        tuple(sorted(metadata.curated_tool_ids or ())),
                        metadata.aggregation_id,
                        None,
                        source,
                    )
                )
            elif metadata is not None and metadata.mapping_state == "skip":
                rows.append(
                    OperationCoverage(
                        operation_id,
                        method.upper(),
                        path,
                        "skip",
                        (),
                        metadata.aggregation_id,
                        metadata.skip_code,
                        source,
                    )
                )
            else:
                rows.append(
                    OperationCoverage(
                        operation_id,
                        method.upper(),
                        path,
                        "gap",
                        (),
                        None,
                        None,
                        source,
                    )
                )
    rows.sort(key=lambda row: (row.operation_id, row.method, row.path))
    result = tuple(rows)
    app.state.tools_universal_coverage = (snapshot, result)
    return result


def admin_operation_keys(app: FastAPI) -> frozenset[tuple[str, str]]:
    """REST operations behind require_admin: a curated tool may be stricter than its read, so the mounted routes are
    read.
    """
    snapshot = app.state.generated_route_toolsets
    cached = getattr(app.state, "tools_universal_admin_operations", None)
    if cached is not None and cached[0] is snapshot:
        return cached[1]
    keys: set[tuple[str, str]] = set()
    for path, route, inherited in _walk_api_routes(app.routes):
        names = _dependency_names(route)
        for dep in inherited:
            names.update(_dependant_names(get_dependant(path=path, call=dep.dependency)))
        if any("require_admin" in name for name in names):
            keys.update((method, _openapi_path(path)) for method in route.methods or ())
    result = frozenset(keys)
    app.state.tools_universal_admin_operations = (snapshot, result)
    return result


async def validate_curated_route_declarations(app: FastAPI) -> None:
    """Refuse (:class:`ConfigError`) a curated id naming no live tool; call after every built-in provider is installed.

    The registry's canonical map is read, so a switched-off toolset still validates.
    """

    registry = getattr(app.state, "provider_registry", None)
    if registry is None:
        raise ConfigError(
            "curated route declarations cannot be validated: "
            "app.state.provider_registry is not set"
        )
    declared: set[str] = set()
    for _full_path, route, _deps in _walk_api_routes(app.routes):
        for method in sorted((route.methods or set()) & _HTTP_METHODS):
            metadata = _metadata_for(route, method)
            if metadata is not None and metadata.mapping_state == "curated":
                declared.update(metadata.curated_tool_ids or ())
    live: set[str] = set()
    for provider in registry.builtin_toolset_providers().values():
        async for tool in provider.list_tools(principal=None):
            live.add(f"{tool.toolset_id}__{tool.id}")
    unknown = sorted(declared - live)
    if unknown:
        raise ConfigError(
            f"route metadata declares unknown curated tools: {unknown}"
        )


def _walk_api_routes(
    routes: Sequence[Any],
    *,
    prefix: str = "",
    inherited_dependencies: tuple[Any, ...] = (),
) -> Sequence[tuple[str, APIRoute, tuple[Any, ...]]]:
    walked: list[tuple[str, APIRoute, tuple[Any, ...]]] = []
    for route in routes:
        if isinstance(route, _IncludedRouter):
            context = route.include_context
            walked.extend(
                _walk_api_routes(
                    route.original_router.routes,
                    prefix=prefix + context.prefix,
                    inherited_dependencies=(*inherited_dependencies, *context.dependencies),
                )
            )
        elif isinstance(route, APIRoute):
            walked.append((prefix + route.path, route, inherited_dependencies))
    return walked


class _IdentityKey:
    """Hash an otherwise mutable contract object strictly by identity."""

    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value

    def __hash__(self) -> int:
        return id(self.value)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _IdentityKey) and self.value is other.value


@dataclass(frozen=True)
class _RouteCompilationKey:
    """The source-route contract behind the generated descriptors; identity wrappers keep ids from being reused while
    cached.
    """

    routes: tuple[tuple[Any, ...], ...]
    webhook_routes: tuple[_IdentityKey, ...]
    openapi_function: tuple[_IdentityKey, ...]
    openapi_schema: _IdentityKey | None
    openapi_version: str
    separate_input_output_schemas: bool
    unique_id_function: _IdentityKey


@dataclass(frozen=True)
class _StableRoutePartKey:
    """Identity guard for one immutable source route declaration."""

    full_path: str
    endpoint: _IdentityKey
    inherited_dependencies: tuple[tuple[Any, ...], ...]


@dataclass(frozen=True)
class _GeneratedRouteToolBlueprint:
    """App-independent descriptor data with its mutable schema serialized."""

    operation_id: str
    method: str
    path: str
    metadata: RouteToolMetadata
    bindings: tuple[_ArgumentBinding, ...]
    tool_id: str
    toolset_id: str
    description: str
    args_schema_encoded: bytes
    yields: bool
    requires_workspace: bool
    required_role: str | None
    tool_class: Literal["standard", "notifying"]
    interruptible: bool
    read_only: bool
    preview_args: tuple[str, ...] | None
    preview_lead: tuple[str, ...] | None
    tags: frozenset[str]
    # Wire names with the ``{param:path}`` convertor, read from the Starlette template as OpenAPI drops it.
    multi_segment_path_params: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _CompiledRouteSchema:
    """App-free schema and optional immutable generated-tool blueprints."""

    encoded: bytes
    blueprints: tuple[_GeneratedRouteToolBlueprint, ...] | None = None


_COMPILED_ROUTE_CONTRACTS: OrderedDict[
    _RouteCompilationKey, _CompiledRouteSchema
] = OrderedDict()
_STABLE_ROUTE_CONTRACT_PARTS: OrderedDict[
    int,
    tuple[
        weakref.ReferenceType[APIRoute],
        dict[_StableRoutePartKey, tuple[Any, ...]],
    ],
] = OrderedDict()
# A weak-route cleanup can run during an allocation made under this lock.
_COMPILED_ROUTE_CONTRACTS_LOCK = threading.RLock()


def _openapi_callable_contract(app: FastAPI) -> tuple[_IdentityKey, ...]:
    value = app.openapi
    owner = getattr(value, "__self__", None)
    function = getattr(value, "__func__", None)
    if owner is app and function is FastAPI.openapi:
        return (_IdentityKey(function),)
    return (
        _IdentityKey(app),
        _IdentityKey(function if function is not None else value),
    )


def _callable_contract(value: Callable[..., Any] | None) -> _IdentityKey:
    function = getattr(value, "__func__", value)
    code = getattr(function, "__code__", None)
    return _IdentityKey(code if code is not None else function)


def _callable_name_contract(value: Callable[..., Any] | None) -> tuple[Any, ...]:
    """Capture callable names consumed by dependency-derived tool policy."""

    function = getattr(value, "__func__", value)
    return (
        getattr(function, "__module__", None),
        getattr(function, "__name__", None),
        getattr(function, "__qualname__", None),
    )


def _dependency_contract(dependency: Any) -> tuple[Any, ...]:
    call = getattr(dependency, "dependency", None)
    scopes = getattr(dependency, "scopes", ()) or ()
    return (
        _callable_contract(call),
        _callable_name_contract(call),
        bool(getattr(dependency, "use_cache", True)),
        getattr(dependency, "scope", None),
        tuple(scopes),
    )


def _type_contract(value: Any) -> Any:
    origin = get_origin(value)
    if origin is not None:
        return (
            _IdentityKey(origin),
            tuple(_type_contract(argument) for argument in get_args(value)),
        )
    if isinstance(value, type):
        return _IdentityKey(value)
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    return repr(value)


def _value_contract(value: Any) -> Any:
    if isinstance(value, Mapping):
        return tuple(
            (str(key), _value_contract(item))
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        )
    if isinstance(value, (list, tuple)):
        return tuple(_value_contract(item) for item in value)
    if get_origin(value) is not None or isinstance(value, type):
        return _type_contract(value)
    if callable(value):
        return _callable_contract(value)
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return value
    return repr(value)


def _field_contract(field: Any) -> tuple[str, str | None, Any, str]:
    adapter = getattr(field, "_type_adapter", None)
    return (
        str(getattr(field, "name", "")),
        getattr(field, "mode", None),
        _type_contract(getattr(adapter, "_type", None)),
        repr(adapter),
    )


def _dependant_contract(dependant: Any) -> tuple[Any, ...]:
    fields = tuple(
        (
            location,
            *(_field_contract(field)),
        )
        for location in (
            "path_params",
            "query_params",
            "header_params",
            "cookie_params",
            "body_params",
        )
        for field in getattr(dependant, location, ())
    )
    return (
        _callable_contract(getattr(dependant, "call", None)),
        _callable_name_contract(getattr(dependant, "call", None)),
        fields,
        _value_contract(getattr(dependant, "own_oauth_scopes", None)),
        _value_contract(getattr(dependant, "parent_oauth_scopes", None)),
        _value_contract(getattr(dependant, "security_scopes", None)),
        _value_contract(getattr(dependant, "security_requirements", None)),
        getattr(dependant, "security_scopes_param_name", None),
        bool(getattr(dependant, "use_cache", True)),
        getattr(dependant, "scope", None),
        tuple(
            _dependant_contract(child)
            for child in getattr(dependant, "dependencies", ())
        ),
    )


def _route_contract_part(
    full_path: str,
    route: APIRoute,
    inherited_dependency_contracts: tuple[tuple[Any, ...], ...],
) -> tuple[Any, ...]:
    return (
        full_path,
        route.path,
        route.include_in_schema,
        tuple(sorted((route.methods or set()) & _HTTP_METHODS)),
        route.unique_id,
        _callable_contract(route.endpoint),
        route.operation_id,
        route.name,
        route.summary,
        route.description,
        route.response_description,
        route.status_code,
        _type_contract(route.response_model),
        route.response_model_by_alias,
        _value_contract(route.response_model_include),
        _value_contract(route.response_model_exclude),
        route.response_model_exclude_unset,
        route.response_model_exclude_defaults,
        route.response_model_exclude_none,
        _value_contract(route.response_class),
        tuple(route.tags or ()),
        _value_contract(route.responses),
        tuple(_IdentityKey(callback) for callback in route.callbacks),
        route.deprecated,
        _value_contract(route.openapi_extra),
        _dependant_contract(route.dependant),
        route_tool_metadata(route.endpoint),
        inherited_dependency_contracts,
    )


def _stable_route_contract_part(
    full_path: str,
    route: APIRoute,
    inherited_dependencies: tuple[Any, ...],
) -> tuple[Any, ...]:
    """Reuse a route part only for the exact source route and endpoint objects."""

    inherited_contracts = tuple(
        _dependency_contract(dependency)
        for dependency in inherited_dependencies
    )
    key = _StableRoutePartKey(
        full_path=full_path,
        endpoint=_IdentityKey(route.endpoint),
        inherited_dependencies=inherited_contracts,
    )
    route_id = id(route)
    with _COMPILED_ROUTE_CONTRACTS_LOCK:
        bucket = _STABLE_ROUTE_CONTRACT_PARTS.get(route_id)
        if bucket is not None and bucket[0]() is route:
            cached = bucket[1].get(key)
            if cached is not None:
                _STABLE_ROUTE_CONTRACT_PARTS.move_to_end(route_id)
                return cached
        elif bucket is not None:
            _STABLE_ROUTE_CONTRACT_PARTS.pop(route_id, None)

    compiled = _route_contract_part(full_path, route, inherited_contracts)

    def discard(dead_ref: weakref.ReferenceType[APIRoute]) -> None:
        with _COMPILED_ROUTE_CONTRACTS_LOCK:
            current = _STABLE_ROUTE_CONTRACT_PARTS.get(route_id)
            if current is not None and current[0] is dead_ref:
                _STABLE_ROUTE_CONTRACT_PARTS.pop(route_id, None)

    with _COMPILED_ROUTE_CONTRACTS_LOCK:
        bucket = _STABLE_ROUTE_CONTRACT_PARTS.get(route_id)
        if bucket is not None and bucket[0]() is route:
            route_parts = bucket[1]
        else:
            route_parts = {}
            _STABLE_ROUTE_CONTRACT_PARTS[route_id] = (
                weakref.ref(route, discard),
                route_parts,
            )
        existing = route_parts.get(key)
        if existing is not None:
            _STABLE_ROUTE_CONTRACT_PARTS.move_to_end(route_id)
            return existing
        route_parts[key] = compiled
        _STABLE_ROUTE_CONTRACT_PARTS.move_to_end(route_id)
        while len(_STABLE_ROUTE_CONTRACT_PARTS) > _STABLE_ROUTE_PART_CACHE_SIZE:
            _STABLE_ROUTE_CONTRACT_PARTS.popitem(last=False)
    return compiled


def _route_compilation_key_uncached(
    app: FastAPI,
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
    *,
    stable_route_graph: bool = False,
) -> _RouteCompilationKey:
    route_contracts = tuple(
        (
            _stable_route_contract_part(
                full_path,
                route,
                inherited_dependencies,
            )
            if stable_route_graph
            else _route_contract_part(
                full_path,
                route,
                tuple(
                    _dependency_contract(dependency)
                    for dependency in inherited_dependencies
                ),
            )
        )
        for full_path, route, inherited_dependencies in walked_routes
        if route.include_in_schema
    )
    openapi_schema = getattr(app, "openapi_schema", None)
    unique_id_function = getattr(
        app.router,
        "generate_unique_id_function",
        None,
    )
    return _RouteCompilationKey(
        routes=route_contracts,
        webhook_routes=tuple(
            _IdentityKey(route)
            for route in getattr(app.webhooks, "routes", ())
            if getattr(route, "include_in_schema", True)
        ),
        openapi_function=_openapi_callable_contract(app),
        openapi_schema=(
            _IdentityKey(openapi_schema) if openapi_schema is not None else None
        ),
        openapi_version=str(app.openapi_version),
        separate_input_output_schemas=bool(app.separate_input_output_schemas),
        unique_id_function=_IdentityKey(unique_id_function),
    )


def _route_compilation_key(
    app: FastAPI,
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
    *,
    stable_route_graph: bool = False,
) -> _RouteCompilationKey:
    """The structural route key; identity-cached only for the house apps' immutable module-level route declarations."""

    return _route_compilation_key_uncached(
        app,
        walked_routes,
        stable_route_graph=stable_route_graph,
    )


def _compile_route_schema(
    app: FastAPI,
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
) -> _CompiledRouteSchema:
    del walked_routes  # The already-derived key owns the route contract.
    schema = app.openapi()
    return _CompiledRouteSchema(
        encoded=json.dumps(
            {
                "components": schema.get("components") or {},
                "paths": schema.get("paths") or {},
            },
            separators=(",", ":"),
        ).encode(),
    )


def _compiled_route_schema(
    app: FastAPI,
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
) -> dict[str, Any]:
    key = _route_compilation_key(app, walked_routes)
    compiled = _compiled_route_schema_entry(app, walked_routes, key)
    return json.loads(compiled.encoded)


def _compiled_route_schema_entry(
    app: FastAPI,
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
    key: _RouteCompilationKey,
) -> _CompiledRouteSchema:
    """Return the one published app-free cache entry for ``key``."""

    with _COMPILED_ROUTE_CONTRACTS_LOCK:
        cached = _COMPILED_ROUTE_CONTRACTS.get(key)
        if cached is not None:
            _COMPILED_ROUTE_CONTRACTS.move_to_end(key)
            return cached

    compiled = _compile_route_schema(app, walked_routes)
    with _COMPILED_ROUTE_CONTRACTS_LOCK:
        existing = _COMPILED_ROUTE_CONTRACTS.get(key)
        if existing is not None:
            _COMPILED_ROUTE_CONTRACTS.move_to_end(key)
            published = existing
        else:
            _COMPILED_ROUTE_CONTRACTS[key] = compiled
            while len(_COMPILED_ROUTE_CONTRACTS) > _COMPILED_ROUTE_CONTRACT_CACHE_SIZE:
                _COMPILED_ROUTE_CONTRACTS.popitem(last=False)
            published = compiled
    return published


def _clear_compiled_route_tool_cache() -> None:
    """Reset the bounded process cache for focused cache-contract tests."""

    with _COMPILED_ROUTE_CONTRACTS_LOCK:
        _COMPILED_ROUTE_CONTRACTS.clear()
        _STABLE_ROUTE_CONTRACT_PARTS.clear()


def _compile_route_tool_blueprints(
    schema: Mapping[str, Any],
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
) -> tuple[_GeneratedRouteToolBlueprint, ...]:
    """Derive and validate the app-independent half of generated tools."""

    components = schema.get("components") or {}
    by_path_method = {
        (path, method.upper()): operation
        for path, path_item in (schema.get("paths") or {}).items()
        for method, operation in path_item.items()
        if method.upper() in _HTTP_METHODS
    }
    generated: list[_GeneratedRouteToolBlueprint] = []
    curated_ids: set[str] = set()
    seen_operations: set[str] = set()
    seen_tools: dict[tuple[str, str], str] = {}

    for full_path, route, inherited_dependencies in walked_routes:
        if not route.include_in_schema:
            continue
        for method in sorted((route.methods or set()) & _HTTP_METHODS):
            normalized_path = re.sub(r"\{([^}:]+):[^}]+\}", r"{\1}", full_path)
            operation = by_path_method.get((normalized_path, method))
            # Starlette's implicit HEAD is not an OpenAPI operation.
            if operation is None:
                continue
            metadata = _metadata_for(route, method)
            if metadata is None or metadata.mapping_state != "generated":
                # Curated ids, for the disjointness guard below.
                if metadata is not None and metadata.mapping_state == "curated":
                    curated_ids.update(metadata.curated_tool_ids or ())
                continue
            operation_id = operation.get("operationId")
            if not isinstance(operation_id, str) or not operation_id:
                raise ConfigError(
                    "declared route tool lacks operationId: "
                    f"{method} {route.path_format}"
                )
            if operation_id in seen_operations:
                raise ConfigError(f"duplicate generated operation id {operation_id!r}")
            seen_operations.add(operation_id)
            toolset_id, tool_id = _scoped_id(
                route,
                operation,
                metadata,
                normalized_path,
            )
            args_schema, bindings = derive_argument_schema(
                operation,
                components,
                metadata,
            )
            read_only = (
                metadata.read_only
                if metadata.read_only is not None
                else method in {"GET", "HEAD"}
            )
            doc = doc_for(toolset_id, tool_id)
            if doc is not None and (
                metadata.purpose is not None or metadata.use_when is not None
            ):
                raise ConfigError(
                    f"tool {toolset_id}__{tool_id}: has a registry doc and inline text; keep one"
                )
            tool = make_tool(
                id=tool_id,
                toolset_id=toolset_id,
                purpose=None if doc is not None else _purpose(route, metadata),
                when=None if doc is not None else _use_when(route, metadata),
                args_schema=args_schema,
                examples=None,
                yields=metadata.yields,
                requires_workspace=metadata.requires_workspace,
                required_role=_required_role(
                    route,
                    metadata,
                    inherited_dependencies,
                ),
                interruptible=(
                    metadata.interruptible
                    if metadata.interruptible is not None
                    else read_only
                ),
                read_only=read_only,
                # make_tool validates the preview paths against the live argument schema.
                preview_args=metadata.preview_args,
            )
            if metadata.preview_lead:
                gone = missing_paths(tool.args_schema, metadata.preview_lead)
                if gone:
                    raise ConfigError(
                        f"generated route tool {toolset_id}__{tool_id}: preview "
                        f"lead paths {gone} name no argument of its schema"
                    )
            # Derived from the route, never parsed from prose, so the blueprint round-trips the tool.
            tool = tool.model_copy(
                update=_generated_descriptor_fields(
                    method,
                    normalized_path,
                    operation_id,
                    metadata,
                ),
            )
            scoped_id = (toolset_id, tool_id)
            previous = seen_tools.get(scoped_id)
            if previous is not None:
                raise ConfigError(
                    f"generated scoped id collision {toolset_id}__{tool_id}: "
                    f"{previous!r} and {operation_id!r}; declare an explicit override"
                )
            seen_tools[scoped_id] = operation_id
            blueprint = _GeneratedRouteToolBlueprint(
                operation_id=operation_id,
                method=method,
                path=normalized_path,
                metadata=metadata,
                bindings=bindings,
                tool_id=tool.id,
                toolset_id=tool.toolset_id,
                description=tool.description,
                args_schema_encoded=json.dumps(
                    tool.args_schema,
                    separators=(",", ":"),
                ).encode(),
                yields=tool.yields,
                requires_workspace=tool.requires_workspace,
                required_role=tool.required_role,
                tool_class=tool.tool_class,
                interruptible=tool.interruptible,
                read_only=tool.read_only,
                preview_args=tool.preview_args,
                preview_lead=tool.preview_lead,
                tags=frozenset(operation.get("tags") or ()),
                multi_segment_path_params=frozenset(_multi_segment_path_params(full_path)),
            )
            if _tool_from_blueprint(blueprint) != tool:
                raise ConfigError(
                    f"generated tool blueprint lost fields for {toolset_id}__{tool_id}"
                )
            generated.append(blueprint)

    # A curated declaration must never name a generated id; the lifespan guard checks liveness.
    overlap = curated_ids & {
        f"{toolset}__{tool}" for toolset, tool in seen_tools
    }
    if overlap:
        raise ConfigError(
            f"curated route declarations name generated scoped ids: {sorted(overlap)}"
        )
    return tuple(generated)


def _compiled_route_tool_blueprints(
    key: _RouteCompilationKey,
    compiled: _CompiledRouteSchema,
    walked_routes: Sequence[tuple[str, APIRoute, tuple[Any, ...]]],
) -> tuple[_GeneratedRouteToolBlueprint, ...]:
    """Return the one published immutable blueprint tuple for ``key``."""

    if compiled.blueprints is not None:
        return compiled.blueprints

    candidate = _compile_route_tool_blueprints(
        json.loads(compiled.encoded),
        walked_routes,
    )
    with _COMPILED_ROUTE_CONTRACTS_LOCK:
        current = _COMPILED_ROUTE_CONTRACTS.get(key)
        if current is not None and current.blueprints is not None:
            _COMPILED_ROUTE_CONTRACTS.move_to_end(key)
            return current.blueprints
        encoded = current.encoded if current is not None else compiled.encoded
        published = _CompiledRouteSchema(
            encoded=encoded,
            blueprints=candidate,
        )
        _COMPILED_ROUTE_CONTRACTS[key] = published
        _COMPILED_ROUTE_CONTRACTS.move_to_end(key)
        while len(_COMPILED_ROUTE_CONTRACTS) > _COMPILED_ROUTE_CONTRACT_CACHE_SIZE:
            _COMPILED_ROUTE_CONTRACTS.popitem(last=False)
    return candidate


def _generated_descriptor_fields(
    method: str, path: str, operation_id: str, metadata: RouteToolMetadata,
) -> dict[str, str | tuple[str, ...] | None]:
    """The documentation and approval-card fields of a generated tool, derived deterministically from the route."""
    origin = f"{method} {path}"
    return {
        "purpose": metadata.purpose,
        "use_when": metadata.use_when,
        "origin": origin,
        "operation": operation_id,
        "result_contract": f"the {origin} response body (JSON parsed; non-JSON base64)",
        "error_contract": (
            "a 4xx/5xx answer is an error result carrying the route's body "
            "(RFC 7807 problem+json where the route maps errors)"
        ),
        "preview_args": metadata.preview_args,
        "preview_lead": metadata.preview_lead,
    }


def _registry_examples(toolset_id: str, tool_id: str) -> list:
    """The registry doc's examples for a generated tool, or ``[]``; re-derived as the blueprint keeps only rendered
    text.
    """

    doc = doc_for(toolset_id, tool_id)
    return list(doc.examples) if doc is not None else []


def _tool_from_blueprint(blueprint: _GeneratedRouteToolBlueprint) -> Tool:
    """A fresh mutable Tool for one app snapshot, derived from the blueprint."""

    return Tool(
        id=blueprint.tool_id,
        toolset_id=blueprint.toolset_id,
        description=blueprint.description,
        args_schema=json.loads(blueprint.args_schema_encoded),
        examples=_registry_examples(blueprint.toolset_id, blueprint.tool_id),
        yields=blueprint.yields,
        requires_workspace=blueprint.requires_workspace,
        required_role=blueprint.required_role,
        tool_class=blueprint.tool_class,
        interruptible=blueprint.interruptible,
        read_only=blueprint.read_only,
        **_generated_descriptor_fields(
            blueprint.method,
            blueprint.path,
            blueprint.operation_id,
            blueprint.metadata,
        ),
    )


def build_generated_route_toolsets(
    app: FastAPI,
    *,
    publish_default_gates: bool = False,
    _stable_route_graph: bool = False,
) -> GeneratedRouteToolSnapshot:
    """Build every declared generated provider exactly once for ``app``."""

    cached = getattr(app.state, "generated_route_toolsets", None)
    if isinstance(cached, GeneratedRouteToolSnapshot):
        if publish_default_gates:
            _publish_generated_default_gates(cached)
        return cached

    _install_generated_stream_cleanup(app.routes)
    walked_routes = tuple(_walk_api_routes(app.routes))
    compilation_key = _route_compilation_key(
        app,
        walked_routes,
        stable_route_graph=_stable_route_graph,
    )
    compiled = _compiled_route_schema_entry(
        app,
        walked_routes,
        compilation_key,
    )
    blueprints = _compiled_route_tool_blueprints(
        compilation_key,
        compiled,
        walked_routes,
    )
    generated: list[GeneratedRouteTool] = []
    provider_registries: dict[str, dict[str, tuple[Tool, Callable[..., Any]]]] = {}
    owning_app_ref = weakref.ref(app)
    blueprints_by_provider: dict[str, list[_GeneratedRouteToolBlueprint]] = {}
    for blueprint in blueprints:
        blueprints_by_provider.setdefault(blueprint.toolset_id, []).append(blueprint)

    for toolset_id, provider_blueprints in sorted(blueprints_by_provider.items()):
        registry = provider_registries.setdefault(toolset_id, {})
        for blueprint in provider_blueprints:
            tool = _tool_from_blueprint(blueprint)
            descriptor = GeneratedRouteTool(
                operation_id=blueprint.operation_id,
                method=blueprint.method,
                path=blueprint.path,
                metadata=blueprint.metadata,
                bindings=blueprint.bindings,
                tool=tool,
                tags=blueprint.tags,
                multi_segment_path_params=blueprint.multi_segment_path_params,
            )
            tool_id = tool.id

            async def handler(arguments: dict[str, Any], *, ctx: ToolContext | None = None, _descriptor=descriptor) -> ToolCallResult:
                owning_app = owning_app_ref()
                if owning_app is None:
                    return ToolCallResult(
                        output=json.dumps(
                            {
                                "type": "route-tool-app-unavailable",
                                "message": "the generated REST tool's application is no longer running",
                            }
                        ),
                        is_error=True,
                    )
                if _DISPATCH_DEPTH.get() >= 1:
                    return ToolCallResult(
                        output=json.dumps({"type": "route-tool-recursion", "message": "generated route tools cannot recursively dispatch"}),
                        is_error=True,
                    )
                person = person_for_tool(ctx)
                # The whole originating PrincipalRef (kind AND id), so the middleware rebuilds the actor a direct call
                # would carry.
                originating_ref = _originating_principal_ref(ctx)
                originating_credential = originating_ref.type if originating_ref is not None else None
                token = _DISPATCH_DEPTH.set(_DISPATCH_DEPTH.get() + 1)
                started = time.monotonic()
                status_code: int | None = None
                outcome = "dispatch_failed"
                try:
                    path = _format_path(
                        _descriptor.path, _descriptor.bindings, arguments,
                        multi_segment=_descriptor.multi_segment_path_params,
                    )
                    query, headers, body = _request_parts(_descriptor.bindings, arguments)
                    kwargs = _body_kwargs(body)
                    merged_headers = {
                        key: value
                        for key, value in {
                            **headers,
                            **kwargs.pop("headers", {}),
                        }.items()
                        if key.lower() != "accept-encoding"
                    }
                    # The byte cap counts what the app sends: identity encoding stops gzip from expanding past it after
                    # the counter.
                    merged_headers["accept-encoding"] = "identity"
                    transport = _BoundedAsgiTransport(
                        app=_TrustedAsgiApp(
                            owning_app, person, session_id=ctx.session_id if ctx else None,
                            turn_no=ctx.turn_no if ctx else None,
                            originating_credential=originating_credential,
                            originating_ref=originating_ref,
                        ),
                        max_response_bytes=_MAX_RESPONSE_BYTES,
                    )
                    async with httpx.AsyncClient(transport=transport, base_url="http://primer.internal") as client:
                        async with asyncio.timeout(_DISPATCH_TIMEOUT_S):
                            async with client.stream(
                                _descriptor.method,
                                path,
                                params=query,
                                headers={key: _header_wire_bytes(value) for key, value in merged_headers.items()},
                                **kwargs,
                            ) as response:
                                status_code = response.status_code
                                content = bytearray()
                                async for chunk in response.aiter_bytes():
                                    content.extend(chunk)
                                result = _response_result(
                                    status_code=response.status_code,
                                    headers=response.headers,
                                    content=bytes(content),
                                )
                    outcome = "ok" if status_code < 400 else "http_error"
                    logger.info(
                        "generated route tool dispatched",
                        extra={
                            "tool_scoped_id": f"{_descriptor.tool.toolset_id}__{_descriptor.tool.id}",
                            "operation_id": _descriptor.operation_id,
                            "status_code": status_code,
                            "actor_user_id": person.user_id,
                            "actor_role": person.role,
                        },
                    )
                    return result
                except _InvalidPathArgument as exc:
                    outcome = "invalid_path_argument"
                    return ToolCallResult(
                        output=json.dumps(
                            {"type": "route-tool-invalid-path-argument", "message": str(exc)},
                            separators=(",", ":"),
                        ),
                        is_error=True,
                    )
                except _ResponseEncodingRejected as exc:
                    status_code = exc.status_code
                    outcome = "response_encoding_rejected"
                    return ToolCallResult(
                        output=json.dumps(
                            {
                                "type": "route-tool-response-encoding-rejected",
                                "message": (
                                    "generated REST response uses an unsupported "
                                    "content encoding"
                                ),
                                "content_encoding": exc.content_encoding,
                            },
                            separators=(",", ":"),
                        ),
                        is_error=True,
                    )
                except _ResponseLimitExceeded as exc:
                    status_code = exc.status_code
                    outcome = "response_too_large"
                    return ToolCallResult(
                        output=json.dumps(
                            {
                                "type": "route-tool-response-too-large",
                                "message": "generated REST response exceeds the tool limit",
                                "limit_bytes": _MAX_RESPONSE_BYTES,
                            },
                            separators=(",", ":"),
                        ),
                        is_error=True,
                    )
                except _RouteStreamFailed as exc:
                    status_code = exc.status_code
                    outcome = "stream_failed"
                    return ToolCallResult(
                        output=json.dumps({
                            "type": "route-tool-stream-failed",
                            "message": "generated REST response stream failed",
                        }, separators=(",", ":")),
                        is_error=True,
                    )
                except TimeoutError:
                    outcome = "timeout"
                    logger.warning("generated route tool timed out", extra={"operation_id": _descriptor.operation_id})
                    return ToolCallResult(
                        output=json.dumps({"type": "route-tool-timeout", "message": "generated REST dispatch timed out"}),
                        is_error=True,
                    )
                finally:
                    audit_logger.info(
                        "route_tool.invoke",
                        extra={
                            "tool_scoped_id": f"{_descriptor.tool.toolset_id}__{_descriptor.tool.id}",
                            "operation_id": _descriptor.operation_id,
                            "actor_user_id": person.user_id,
                            "actor_role": person.role,
                            "status_code": status_code,
                            "outcome": outcome,
                            "duration_ms": round((time.monotonic() - started) * 1000, 2),
                        },
                    )
                    _DISPATCH_DEPTH.reset(token)

            registry[tool_id] = (tool, handler)
            generated.append(descriptor)

    providers = {
        provider_id: InternalToolsetProvider(provider_id, registry)
        for provider_id, registry in sorted(provider_registries.items())
    }
    snapshot = GeneratedRouteToolSnapshot(
        operations=tuple(sorted(generated, key=lambda item: item.operation_id)),
        providers=MappingProxyType(providers),
    )
    if publish_default_gates:
        _publish_generated_default_gates(snapshot)
    app.state.generated_route_toolsets = snapshot
    global _LATEST_SNAPSHOT
    _LATEST_SNAPSHOT = snapshot
    return snapshot


def _publish_generated_default_gates(snapshot: GeneratedRouteToolSnapshot) -> None:
    """Publish production mutators into the existing shipped-gate source."""

    from primer.toolset.crud import register_generated_default_gates

    register_generated_default_gates(
        frozenset(
            (item.tool.toolset_id, item.tool.id)
            for item in snapshot.operations
            if not item.tool.read_only
        )
    )


def generated_route_tool(toolset_id: str, name: str) -> GeneratedRouteTool | None:
    """The route behind a tool of the most recent app build, or None for a tool that no route made."""

    made = _LATEST_SNAPSHOT.operations if _LATEST_SNAPSHOT is not None else ()
    return next((item for item in made if (item.tool.toolset_id, item.tool.id) == (toolset_id, name)), None)


def generated_route_toolset_providers() -> Mapping[str, InternalToolsetProvider]:
    """Return the providers from the most recent deterministic app build."""

    if _LATEST_SNAPSHOT is None:
        raise ConfigError("generated route tools have not been built")
    return _LATEST_SNAPSHOT.providers


__all__ = [
    "CrudToolDeclaration",
    "GeneratedRouteTool",
    "GeneratedRouteToolSnapshot",
    "OperationCoverage",
    "RouteToolMetadata",
    "attach_route_tool_metadata",
    "build_generated_route_toolsets",
    "calling_session_id",
    "calling_turn_no",
    "canonical_tool_id",
    "coverage_projection",
    "derive_argument_schema",
    "generated_route_tool",
    "generated_route_toolset_providers",
    "is_trusted_route_tool_scope",
    "route_tool",
    "route_tool_metadata",
    "trusted_route_tool_person",
    "validate_curated_route_declarations",
]
