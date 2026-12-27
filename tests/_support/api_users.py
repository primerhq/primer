"""Signed-in users for API tests."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
from httpx import ASGITransport, AsyncClient

from primer.auth.tokens import sign_session
from primer.model.user import User


def as_user(uid: str, role: str = "user") -> dict[str, str]:
    return {"X-Test-User": f"{uid}:{role}"}


_PW = {
    "alice": "alicepassword",
    "bob": "bobpassword",
    "ada": "adapassword",
}


async def second_user(
    admin: AsyncClient, app, username: str, role: str = "user"
) -> tuple[AsyncClient, str]:
    """Create a user (and log in a client as it) and return (client, user id)."""
    r = await admin.post(
        "/v1/admin/users",
        json={"username": username, "password": _PW[username], "role": role},
    )
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    c = AsyncClient(transport=ASGITransport(app=app), base_url="http://t")
    login = await c.post(
        "/v1/auth/login", json={"username": username, "password": _PW[username]}
    )
    assert login.status_code == 200, login.text
    return c, uid


async def user_client(app, uid: str, role: str = "user") -> httpx.AsyncClient:
    user = await app.state.storage_provider.get_storage(User).create(
        User(id=uid, username=uid, password_hash=None, created_at=datetime.now(timezone.utc), role=role)
    )
    c = httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    c.cookies.set(app.state.config.auth.cookie_name, sign_session(
        user_id=user.id, username=user.username, secret=app.state.session_secret, src="local", epoch=user.session_epoch))
    return c
