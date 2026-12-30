"""Cookie and bearer auth, as pure ASGI middleware so ``http`` and ``websocket`` scopes share one path.

A page's pass is read before anything else, and one that is not good ends as nobody, whatever cookie came along. Then
the cookie is tried, then ``Authorization: Bearer`` (hashed, looked up in :class:`ApiToken`); only bearer auth sets
``state.api_token``. The user is re-read on every request, so a disabled or deleted account stops at once; open
connections are re-checked by :mod:`primer.api.middleware.revalidate`.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie

from starlette.datastructures import State

from primer.access.acting import acting_as
from primer.access.person import Person
from primer.artifacts.passes import PASS_PREFIX, holder_of, read_pass
from primer.auth.api_tokens import PLAINTEXT_PREFIX, hash_token
from primer.auth.tokens import verify_session
from primer.canvas.files import canvas_file_secret
from primer.model.principal import Principal
from primer.model.user import User
from primer.api.route_tools import (
    is_trusted_route_tool_scope,
    trusted_route_tool_origin_ref,
    trusted_route_tool_originating_credential,
    trusted_route_tool_person,
)


logger = logging.getLogger(__name__)


# The operator injected when auth is off, so ``require_auth`` passes; its password hash cannot verify.
_AUTH_DISABLED_USER = User(
    id="system",
    username="system",
    password_hash="!auth-disabled",
    created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
    role="admin",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# At most one last_used_at write per token per interval.
_LAST_USED_STALE_SECONDS = 60.0
# Throttle records are capped: evicting a live one costs at most one duplicate stamp write or WARNING.
_TOUCH_RECORD_MAX = 1024


def _should_touch_last_used(api_token) -> bool:
    """True when the token's last_used_at is older than the interval or unset; a naive stamp is UTC."""
    last_used = getattr(api_token, "last_used_at", None)
    if last_used is None:
        return True
    if last_used.tzinfo is None:
        last_used = last_used.replace(tzinfo=timezone.utc)
    return (_utcnow() - last_used).total_seconds() >= _LAST_USED_STALE_SECONDS


class AuthMiddleware:
    """Populates scope state from cookie or bearer; never short-circuits, routers and WS handlers do."""

    def __init__(self, app) -> None:
        self.app = app
        # Referenced so a fire-and-forget task is not garbage-collected mid-write.
        self._touch_tasks: set[asyncio.Task] = set()
        # The row's stamp moves only when a write completes, so these records hold writes back: one per token per
        # window.
        self._touch_inflight: dict[str, asyncio.Task] = {}
        self._touch_last_attempt: dict[str, float] = {}
        # A failing store answers every request, so the failure WARNING +
        # traceback is logged at most once per token per window.
        self._touch_last_failure: dict[str, float] = {}

    def _touch_window_open(self, token_id: str) -> bool:
        """True when no write attempt for this token finished within the
        interval (the row cannot show an in-flight or just-finished write)."""
        last_attempt = self._touch_last_attempt.get(token_id)
        return (
            last_attempt is None
            or time.monotonic() - last_attempt >= _LAST_USED_STALE_SECONDS
        )

    def _on_touch_done(self, token_id: str) -> None:
        """Drop the write from the in-flight record and stamp the attempt
        window so the next requests within the interval start nothing new."""
        self._touch_inflight.pop(token_id, None)
        self._touch_last_attempt[token_id] = time.monotonic()

    def _prune_touch_records(self) -> None:
        """Bound the per-token touch records before adding one: closed windows go first, then the oldest.

        A pending in-flight record goes only once its task is done, or a second write for that token could start.
        """
        now = time.monotonic()
        stale_before = now - _LAST_USED_STALE_SECONDS
        for name in ("_touch_last_attempt", "_touch_last_failure"):
            records = getattr(self, name)
            # Evict to one under the cap: this request's record fills the last slot.
            if len(records) >= _TOUCH_RECORD_MAX:
                for token_id, stamp in list(records.items()):
                    if stamp < stale_before:
                        records.pop(token_id, None)
            if len(records) > _TOUCH_RECORD_MAX - 1:
                overflow = len(records) - (_TOUCH_RECORD_MAX - 1)
                for token_id, _ in sorted(
                    records.items(), key=lambda kv: kv[1]
                )[:overflow]:
                    records.pop(token_id, None)
        inflight = self._touch_inflight
        if len(inflight) > _TOUCH_RECORD_MAX:
            for token_id, task in list(inflight.items()):
                if task.done():
                    inflight.pop(token_id, None)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            with acting_as(None):
                await self.app(scope, receive, send)
            return

        # Starlette's State, so request.state.x and websocket.state.x read the same scope object.
        state = scope.get("state")
        if not isinstance(state, State):
            state = State()
            scope["state"] = state
        state.user = None
        state.principal = None
        state.api_token = None
        state.actor = None
        state.originating_credential = None
        state.page_pass = None
        state.bad_page_pass = False

        app_state = scope.get("app").state if scope.get("app") is not None else None

        # Generated route tools enter through the root app with a Person behind an identity marker.
        if scope["type"] == "http" and is_trusted_route_tool_scope(scope):
            await self._run_route_tool(scope, receive, send, app_state)
            return

        if app_state is None:
            await self.app(scope, receive, send)
            return

        config = getattr(app_state, "config", None)
        if (_read_bearer(scope.get("headers", ())) or "").startswith(PASS_PREFIX):
            await self._run_with_pass(scope, receive, send, app_state, config)
            return
        if config is None or not config.auth.enabled:
            # Auth off: the synthetic system user, and a system Principal as actor so RBAC gates see full authority.
            state.user = _AUTH_DISABLED_USER
            state.actor = Principal(
                type="system",
                id=_AUTH_DISABLED_USER.id,
                display=_AUTH_DISABLED_USER.username,
                role=None,
                source="internal",
                # No user behind the system principal: access decisions
                # treat it as admin, never as a user row.
                user_id=None,
            )
            # The acting person: the OAuth token pick and the event writers read it.
            with acting_as(Person(None, "system")):
                await self.app(scope, receive, send)
            return

        storage_provider = getattr(app_state, "storage_provider", None)
        if storage_provider is None:
            await self.app(scope, receive, send)
            return

        # 1. Cookie path (primary).
        user, session_src, session_expires_at = await self._try_cookie_auth(
            scope, app_state, config, storage_provider,
        )
        api_token = None

        # 2. Bearer fallback — only when cookie didn't authenticate.
        if user is None:
            user, api_token = await self._try_bearer_auth(scope, storage_provider)

        # A disabled account is unauthenticated, so deactivation applies to the next request on REST, WebSocket and MCP.
        if user is not None and user.disabled:
            user = None
            api_token = None

        if user is not None:
            state.user = user
            state.principal = user.username
            state.api_token = api_token
            if api_token is not None:
                # Bearer path: the resolved ``user`` is the token OWNER, so
                # the actor carries the owner's role but is typed api_token.
                state.actor = Principal(
                    type="api_token",
                    id=api_token.id,
                    display=api_token.name,
                    role=user.role,
                    source="internal",
                    # The actor is the token, the person is its owner:
                    # access decisions run as the owner's user row.
                    user_id=user.id,
                )
            else:
                # Full user authority; source is "local" or the OIDC provider id that minted the session.
                state.actor = Principal(
                    type="user",
                    id=user.id,
                    display=user.username,
                    role=user.role,
                    source=session_src or "local",
                    user_id=user.id,
                )

        # The user was read once at open, so a longer-lived connection is re-checked at ``auth.revalidate_interval_s``.
        interval_s = float(getattr(config.auth, "revalidate_interval_s", 0) or 0)
        if user is None:
            await self.app(scope, receive, send)        # nobody authenticated: nobody acts
            return
        # The acting person is the user (a bearer token's owner), never the token.
        with acting_as(Person(user.id, user.role)):
            if interval_s > 0:
                from primer.api.middleware.revalidate import AuthSnapshot, run_with_revalidation

                await run_with_revalidation(
                    self.app, scope, receive, send,
                    storage_provider=storage_provider,
                    snapshot=AuthSnapshot.of(user, api_token, session_expires_at),
                    interval_s=interval_s,
                )
                return
            await self.app(scope, receive, send)

    async def _run_route_tool(self, scope, receive, send, app_state) -> None:
        """A generated route tool, called from inside this process: the user is re-read, so a deleted, disabled or demoted
        initiator is not kept.
        """
        state = scope["state"]
        # The trusted request carries no token, so cookie-only rules learn the initiating credential's kind from the
        # dispatch.
        state.originating_credential = trusted_route_tool_originating_credential(scope)
        person = trusted_route_tool_person(scope)
        # The originating PrincipalRef, to rebuild state.actor with the initiator's real kind.
        origin_ref = trusted_route_tool_origin_ref(scope)
        # A run a page started stays that page's, also through a tool: its limits and what it creates hang on it.
        artifact_id = origin_ref.artifact_id if origin_ref is not None else None
        config = getattr(app_state, "config", None) if app_state is not None else None
        if person is not None and person.user_id is not None and app_state is not None:
            storage_provider = getattr(app_state, "storage_provider", None)
            user = None
            if storage_provider is not None:
                try:
                    user = await storage_provider.get_storage(User).get(person.user_id)
                except Exception:  # noqa: BLE001
                    logger.exception("auth middleware: trusted route-tool user lookup failed")
            # A role change invalidates the durable tool occurrence instead of silently changing its authority.
            if user is not None and not user.disabled and user.role == person.role:
                state.user = user
                state.principal = user.username
                # A call that originated from an api_token is an api_token actor, or it would be saved as a user
                # creator and could mint tokens.
                if origin_ref is not None and origin_ref.type == "api_token":
                    state.actor = Principal(
                        type="api_token",
                        id=origin_ref.id,
                        display=origin_ref.display,
                        role=user.role,
                        source=origin_ref.source or "internal",
                        # The actor is the token; access decisions run as its owner.
                        user_id=user.id,
                        artifact_id=artifact_id,
                    )
                else:
                    state.actor = Principal(
                        type="user",
                        id=user.id,
                        display=user.username,
                        role=user.role,
                        source="internal",
                        user_id=user.id,
                        artifact_id=artifact_id,
                    )
                with acting_as(person):
                    interval_s = float(
                        getattr(getattr(config, "auth", None), "revalidate_interval_s", 0)
                        or 0
                    )
                    if interval_s > 0:
                        from primer.api.middleware.revalidate import (
                            AuthSnapshot,
                            run_with_revalidation,
                        )

                        await run_with_revalidation(
                            self.app,
                            scope,
                            receive,
                            send,
                            storage_provider=storage_provider,
                            snapshot=AuthSnapshot.of(user, None, None),
                            interval_s=interval_s,
                        )
                    else:
                        await self.app(scope, receive, send)
                return
        elif (
            person is not None
            and person.user_id is None
            and person.role == "system"
        ):
            state.user = _AUTH_DISABLED_USER
            state.actor = Principal(
                type="system",
                id="system",
                display="system",
                role=None,
                source="internal",
                user_id=None,
                artifact_id=artifact_id,
            )
            with acting_as(person):
                await self.app(scope, receive, send)
            return
        # Unattributed or invalid stays unauthenticated, so the route's own dependencies answer 401/403; no fallback
        # identity.
        await self.app(scope, receive, send)

    async def _run_with_pass(self, scope, receive, send, app_state, config) -> None:
        """A page's call: the viewer its pass stands for, or nobody. What they allowed is checked by the gate further in
        (:mod:`primer.api.middleware.artifact_gate`).
        """
        from primer.api.middleware.revalidate import AuthSnapshot, run_with_revalidation

        state = scope["state"]
        storage_provider = getattr(app_state, "storage_provider", None)
        claim = read_pass(canvas_file_secret(app_state), _read_bearer(scope["headers"]) or "")
        holder = None
        if claim is not None and config is not None and storage_provider is not None:
            try:
                holder = await holder_of(storage_provider, claim, auth_enabled=config.auth.enabled)
            except Exception:  # noqa: BLE001
                logger.exception("auth middleware: reading what a pass stands for failed")
        if holder is None:
            state.bad_page_pass = True
            await self.app(scope, receive, send)
            return
        user = holder.user or _AUTH_DISABLED_USER
        state.user = user
        state.principal = holder.user.username if holder.user is not None else None
        state.page_pass = holder
        state.actor = Principal(
            type="user" if holder.user is not None else "system",
            id=user.id,
            display=user.username,
            role=holder.user.role if holder.user is not None else None,
            source="internal",
            user_id=holder.person.user_id,
            artifact_id=holder.page_id,
        )
        with acting_as(holder.person):
            # A pass is short-lived, but what it opened may stream for hours: that ends when the permission does.
            interval_s = float(getattr(config.auth, "revalidate_interval_s", 0) or 0)
            if interval_s <= 0:
                await self.app(scope, receive, send)
                return
            await run_with_revalidation(
                self.app, scope, receive, send,
                storage_provider=storage_provider,
                snapshot=AuthSnapshot(user.id, holder.person.role, user.session_epoch, None, page_pass=claim),
                interval_s=interval_s,
            )

    async def _try_cookie_auth(self, scope, app_state, config, storage_provider):
        """Existing cookie path. Returns (User, session src, when the cookie's lifetime ends) or (None, None, None)."""
        secret = getattr(app_state, "session_secret", None)
        if not secret:
            return None, None, None

        token = _read_cookie(scope, config.auth.cookie_name)
        if not token or _is_a_posted_form(scope):
            return None, None, None

        max_age = config.auth.session_ttl_days * 86400
        payload = verify_session(
            token=token, secret=secret, max_age_seconds=max_age,
        )
        if payload is None:
            return None, None, None

        try:
            from primer.model.user import User
            user_storage = storage_provider.get_storage(User)
            user = await user_storage.get(payload.user_id)
        except Exception:  # noqa: BLE001
            logger.exception("auth middleware: user lookup failed")
            return None, None, None

        # The session epoch makes a password change, reset or sign-out-everywhere apply to the next request.
        if user is not None and payload.epoch != user.session_epoch:
            return None, None, None

        # An SSO cookie lives only as long as the provider that minted it: a disabled or deleted provider ends its sessions.
        if user is not None and payload.src != "local":
            try:
                from primer.model.oidc import OidcProvider
                provider = await storage_provider.get_storage(OidcProvider).get(payload.src)
            except Exception:  # noqa: BLE001
                logger.exception("auth middleware: provider lookup failed")
                return None, None, None
            if provider is None or not provider.enabled:
                return None, None, None

        expires_at = payload.issued_at + timedelta(seconds=max_age) if payload.issued_at is not None else None
        return user, payload.src, expires_at

    async def _try_bearer_auth(self, scope, storage_provider):
        """Bearer fallback. Returns (User, ApiToken) or (None, None)."""
        bearer = _read_bearer(scope.get("headers", ()))
        if not bearer or not bearer.startswith(PLAINTEXT_PREFIX):
            return None, None

        try:
            from primer.model.api_token import ApiToken
            from primer.model.user import User

            th = hash_token(bearer)
            api_token = await self._find_by_hash(storage_provider, th)
            if api_token is None:
                return None, None
            if api_token.revoked_at is not None:
                return None, None
            if (
                api_token.expires_at is not None
                and api_token.expires_at <= _utcnow()
            ):
                return None, None

            user_storage = storage_provider.get_storage(User)
            user = await user_storage.get(api_token.user_id)
            if user is None:
                return None, None
        except Exception:  # noqa: BLE001
            logger.exception("auth middleware: bearer lookup failed")
            return None, None

        # At most one UPDATE per token per window; see the records above.
        if _should_touch_last_used(api_token) and self._touch_window_open(
            api_token.id
        ):
            self._prune_touch_records()
            existing = self._touch_inflight.get(api_token.id)
            if existing is None or existing.done():
                # In-flight records evict only on completion, so at the cap a token with no write of its own starts
                # none.
                if (
                    existing is not None
                    or len(self._touch_inflight) < _TOUCH_RECORD_MAX
                ):
                    try:
                        task = asyncio.create_task(
                            self._touch_last_used(storage_provider, api_token)
                        )
                    except RuntimeError:
                        # No running loop -- extremely rare in ASGI; silently skip.
                        logger.debug(
                            "touch_last_used skipped: no running event loop",
                        )
                    else:
                        self._touch_inflight[api_token.id] = task
                        self._touch_tasks.add(task)
                        task.add_done_callback(self._touch_tasks.discard)
                        task.add_done_callback(
                            lambda _t, tid=api_token.id: self._on_touch_done(tid)
                        )

        return user, api_token

    async def _find_by_hash(self, storage_provider, token_hash: str):
        """Look up an ApiToken by its sha256 hash. Returns the row or None."""
        from primer.model.api_token import ApiToken
        from primer.model.storage import CursorPage, Op
        from primer.storage.q import Q

        storage = storage_provider.get_storage(ApiToken)
        predicate = Q(ApiToken).where_op("token_hash", Op.EQ, token_hash).build()
        # CursorPage: the offset path costs a COUNT(*) on every bearer request.
        page = await storage.find(predicate, CursorPage(length=1))
        items = list(page.items)
        return items[0] if items else None

    async def _touch_last_used(self, storage_provider, api_token) -> None:
        """Best-effort update of api_token.last_used_at. Never raises."""
        from primer.model.api_token import ApiToken

        try:
            # last_used_at only, and only while not revoked: a whole-row write would put back a revoke that landed
            # since.
            storage = storage_provider.get_storage(ApiToken)
            await storage.patch_if(
                api_token.id, {"last_used_at": _utcnow().isoformat()}, where={"revoked_at": [None]},
            )
        except Exception:  # noqa: BLE001
            # A failing store answers every request, so one WARNING and traceback per token per window.
            token_id = getattr(api_token, "id", "?")
            now = time.monotonic()
            last_failure = self._touch_last_failure.get(token_id)
            if last_failure is None or now - last_failure >= _LAST_USED_STALE_SECONDS:
                self._touch_last_failure[token_id] = now
                logger.warning(
                    "touch_last_used failed for %s", token_id, exc_info=True,
                )
            else:
                logger.debug(
                    "touch_last_used still failing for %s (suppressed)",
                    token_id,
                )


def _is_a_posted_form(scope) -> bool:
    """Whether a browser says that no script sent this changing request. A form in a PDF, for one, posts with the session of whoever has it
    open. The console only uses scripts, which browsers mark as ``empty``.
    """
    return scope.get("method") not in (None, "GET", "HEAD", "OPTIONS") and any(
        name == b"sec-fetch-dest" and value != b"empty" for name, value in scope.get("headers", ())
    )


def _read_cookie(scope, name: str) -> str | None:
    """Pull a single cookie value out of the raw ASGI scope headers."""
    for k, v in scope.get("headers", ()):
        if k == b"cookie":
            jar: SimpleCookie = SimpleCookie()
            try:
                jar.load(v.decode("latin-1"))
            except Exception:
                return None
            morsel = jar.get(name)
            return morsel.value if morsel is not None else None
    return None


def _read_bearer(headers) -> str | None:
    """The token of ``Authorization: Bearer <token>`` in ASGI headers (http or websocket), or None."""
    for k, v in headers:
        if k == b"authorization":
            try:
                decoded = v.decode("latin-1")
            except Exception:
                return None
            parts = decoded.split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                token = parts[1].strip()
                return token or None
            return None
    return None
