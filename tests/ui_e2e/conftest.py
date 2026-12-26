"""Shared fixtures for the browser e2e tests, which drive a live server's console at ``/console/``.

The server is started by ``scripts/e2e/ui-bringup.sh``, not here. Without ``PRIMER_RUN_UI_E2E=1`` every module is
ignored at collection, so a plain ``pytest`` does not pull in the browser stack. ``client`` seeds and cleans up over
``/v1``; ``page`` collects console errors; ``artifact_dir`` (``.state/artifacts/<test_id>/``) holds failure dumps.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from playwright.sync_api import Browser, BrowserContext, ConsoleMessage, Page


if os.environ.get("PRIMER_RUN_UI_E2E") != "1":
    collect_ignore_glob = ["test_*.py"]


def _base_url() -> str:
    """Where the server listens; ``PRIMER_UI_E2E_BASE_URL`` overrides the ``ui-bringup.sh`` default."""
    explicit = os.environ.get("PRIMER_UI_E2E_BASE_URL")
    if explicit:
        return explicit.rstrip("/")
    port = os.environ.get("PRIMER_E2E_PORT", "8765")
    return f"http://127.0.0.1:{port}"


@pytest.fixture(scope="session")
def base_url() -> str:
    return _base_url()


@pytest.fixture(scope="session")
def console_url(base_url: str) -> str:
    """Operator-console root URL — what a real user opens."""
    return f"{base_url}/console/"


_SETUP_PROVIDER_ID = "uie2e-setup-llm"
_SETUP_MODEL = "fake-model"


@pytest.fixture(scope="session", autouse=True)
def install_is_set_up(base_url: str) -> None:
    """Set the install past the setup gate before any journey runs.

    A fresh bring-up shows the setup wizard instead of the shell until an LLMProvider and a ModelProfile exist, and
    every journey would time out on it. So a provider is seeded, then the reserved agents can be created.
    """
    import httpx as _httpx

    from tests._support.model_profiles import seed_llm_provider_with

    with _httpx.Client(base_url=base_url, timeout=60.0) as c:
        status = c.get("/v1/auth/status")
        if status.status_code == 200 and status.json().get("setup_complete"):
            return

        r = seed_llm_provider_with(c, {
            "id": _SETUP_PROVIDER_ID,
            "provider": "ollama",
            "config": {"url": "http://127.0.0.1:9999"},
            "models": [{"name": _SETUP_MODEL, "context_length": 4096}],
            "limits": {"max_concurrency": 1},
        })
        assert r.status_code in (200, 201, 409), (
            f"could not seed the setup provider: {r.status_code} {r.text}"
        )
        # Re-run the ensure pass now that a profile exists: the reserved
        # agents are stamped with the default profile and cannot be
        # created before one is there.
        seeded = c.post("/v1/setup/seed")
        assert seeded.status_code == 200, (
            f"ensure pass failed: {seeded.status_code} {seeded.text}"
        )

        status = c.get("/v1/auth/status")
        body = status.json() if status.status_code == 200 else {}
        assert body.get("setup_complete"), (
            "the console will serve the setup wizard to every journey; "
            f"still missing: {body.get('setup_missing')!r}"
        )


@pytest.fixture(scope="session", autouse=True)
def main_session_exists(base_url: str, install_is_set_up: None) -> None:
    """Make the test user's main session before any journey loads the console.

    A user's first load of the default workspace opens a new main session as a tab (full screen on a phone). Auth is
    off, so every journey is that user; creating it first over REST makes each load answer ``created: false``.
    """
    import httpx as _httpx

    from tests._support.default_workspace import default_workspace_id_sync

    wid = default_workspace_id_sync(base_url)
    with _httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.post(f"/v1/workspaces/{wid}/main_session")
    assert r.status_code in (200, 201), f"could not make the test user's main session in {wid}: {r.status_code} {r.text}"


@pytest.fixture(autouse=True)
def main_session_survives_the_test(base_url: str, main_session_exists: None, request: pytest.FixtureRequest) -> Iterator[None]:
    """After every journey, check that the test user's main session is still open and warn which journey ended it.

    A journey that ends or deletes it would make the next console load open a new one and fail a later, random test;
    asking again over REST restores it.
    """
    import warnings

    import httpx as _httpx

    from tests._support.default_workspace import default_workspace_id_sync

    yield
    wid = default_workspace_id_sync(base_url)
    with _httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.post(f"/v1/workspaces/{wid}/main_session")
    if r.status_code in (200, 201) and r.json().get("created") is True:
        warnings.warn(f"MAIN SESSION ENDED BY {request.node.nodeid}: restored as {r.json().get('id')}", stacklevel=1)


# A mock LLM reachable over the LAN: a container stack has its own network namespace and cannot reach a mock bound to
# 127.0.0.1 (see scripts/e2e/run_mock_llm.py).


def _guess_lan_ip() -> str | None:
    """This host's LAN IP, so a container can reach the test process; falls back to loopback and never raises."""
    import socket as _socket

    try:
        s = _socket.socket(_socket.AF_INET, _socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except OSError:
        return None


@pytest.fixture(scope="session")
def mock_llm_lan():
    """A session-wide mock OpenAI server on 0.0.0.0, advertised at the LAN IP for the container stack."""
    import socket
    import threading
    import time

    import uvicorn

    from tests._support.mock_llm import ScriptRegistry, build_app

    registry = ScriptRegistry()
    s = socket.socket()
    s.bind(("0.0.0.0", 0))
    port = s.getsockname()[1]
    s.close()
    config = uvicorn.Config(
        build_app(registry), host="0.0.0.0", port=port, log_level="warning",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    else:  # pragma: no cover - startup failure
        raise RuntimeError("mock LLM server did not start")
    host = _guess_lan_ip() or "127.0.0.1"
    yield registry, f"http://{host}:{port}/v1"
    server.should_exit = True
    thread.join(timeout=5)


@pytest_asyncio.fixture
async def client(base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client on ``/v1`` for seeding and cleanup, not for the behaviour under test."""
    async with httpx.AsyncClient(
        base_url=base_url, timeout=httpx.Timeout(30.0, connect=10.0),
    ) as c:
        yield c


@pytest.fixture
def unique_suffix() -> str:
    """Short randomised suffix so concurrent tests in the same iteration
    cannot collide on unique constraints."""
    return uuid.uuid4().hex[:12]


@pytest.fixture
def delegation_session(base_url: str, tmp_path: Path, unique_suffix: str) -> Iterator:
    """An agent session for a journey that writes its own transcript (``_session_seed.py``), deleted afterwards.

    A row that cannot be deleted fails the teardown, so leftovers on a shared install are not silent.
    """
    from tests.ui_e2e._session_seed import delete_seeded, seed_session

    rows = seed_session(base_url, tmp_path, unique_suffix, description="delegation nesting probe")
    try:
        yield rows
    finally:
        left = delete_seeded(base_url, rows)
        assert not left, f"seeded rows that could not be deleted: {left}"


_ARTIFACTS_ROOT = Path(__file__).parent / ".state" / "artifacts"


def _safe_test_id(nodeid: str) -> str:
    """Turn ``tests/ui_e2e/test_foo.py::test_bar[ws-1]`` into a
    filesystem-safe slug. Strips the path, keeps the function + params."""
    leaf = nodeid.rsplit("::", 1)[-1]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", leaf)[:120]


@pytest.fixture
def artifact_dir(request: pytest.FixtureRequest) -> Path:
    """A per-test directory under ``.state/artifacts/``, kept after teardown."""
    d = _ARTIFACTS_ROOT / _safe_test_id(request.node.nodeid)
    d.mkdir(parents=True, exist_ok=True)
    return d


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict) -> dict:
    """1366x768 (small enough to test short modals), ``ignore_https_errors`` for a proxied https, and a user agent that
    server logs can grep for.
    """
    return {
        **browser_context_args,
        "viewport": {"width": 1366, "height": 768},
        "ignore_https_errors": True,
        "user_agent": "Mozilla/5.0 (primer-ui-e2e) Playwright",
    }


@pytest.fixture
def console_messages() -> list[dict]:
    """Every console message the ``page`` fixture sees."""
    return []


@pytest.fixture
def failed_requests() -> list[dict]:
    """Every failed request (network error or status 400 and up): the console's own 404 message does not carry the URL.
    """
    return []


@pytest.fixture
def context(context: "BrowserContext") -> "BrowserContext":
    """Clear the persisted ``?force-desktop=1`` flag for this context.

    The console stores it in localStorage and then shows the desktop shell at phone width, so a mobile journey would
    wait forever. An init script removes it before every document; the try covers about:blank, where localStorage
    throws.
    """
    context.add_init_script(
        "try { localStorage.removeItem('primer.force-desktop'); } catch {}"
    )
    return context


@pytest.fixture
def page(
    page: "Page",
    console_messages: list[dict],
    failed_requests: list[dict],
    console_url: str,
    artifact_dir: Path,
    request: pytest.FixtureRequest,
) -> "Page":
    """The Playwright page: console errors are collected, it opens the console root first, and a failed test dumps
    artifacts.
    """

    def _on_console(msg: "ConsoleMessage") -> None:
        # pytest-playwright exposes ConsoleMessage with .type, .text, .location
        console_messages.append({
            "level": msg.type,
            "text": msg.text,
            "location": dict(msg.location) if msg.location else None,
        })

    def _on_pageerror(err: BaseException) -> None:
        # An uncaught exception is an error. The stack shows where it was thrown; it is cut so a runaway one does not
        # bloat the artifact.
        stack = getattr(err, "stack", None)
        console_messages.append({
            "level": "pageerror",
            "text": str(err),
            "location": None,
            "stack": stack[:4000] if isinstance(stack, str) else None,
        })

    def _on_requestfailed(req) -> None:
        failure = req.failure or "unknown"
        # ``net::ERR_ABORTED`` is a fetch cancelled by navigation, never a server failure, so it is dropped at capture.
        if "ERR_ABORTED" in failure:
            return
        failed_requests.append({
            "url": req.url,
            "method": req.method,
            "failure": failure,
            "status": None,
        })

    def _on_response(resp) -> None:
        if resp.status >= 400:
            failed_requests.append({
                "url": resp.url,
                "method": resp.request.method,
                "failure": None,
                "status": resp.status,
            })

    page.on("console", _on_console)
    page.on("pageerror", _on_pageerror)
    page.on("requestfailed", _on_requestfailed)
    page.on("response", _on_response)
    page.goto(console_url, wait_until="domcontentloaded")
    # Stash on request.node so the post-call hook can find it.
    request.node._primer_page = page
    request.node._primer_console = console_messages
    request.node._primer_failed_requests = failed_requests
    request.node._primer_artifacts = artifact_dir
    return page


@pytest.fixture
def drained_routes(page: "Page") -> Iterator[list]:
    """Opt in when page callbacks call ``route.fetch`` or defer a response; it runs before the context closes.

    Append deferred routes to the yielded list and remove them when answered.
    """
    from tests.ui_e2e._route_lifecycle import draining_page_routes

    with draining_page_routes(page) as pending:
        yield pending


def assert_no_console_errors(
    console_messages: list[dict],
    *,
    ignore_patterns: list[str] | None = None,
) -> None:
    """Fail on any console ``error`` or ``pageerror`` whose text matches none of the ``ignore_patterns`` regexes."""
    ignored = [re.compile(p) for p in (ignore_patterns or [])]
    errors = [
        m for m in console_messages
        if m["level"] in ("error", "pageerror")
        and not any(pat.search(m["text"]) for pat in ignored)
    ]
    assert not errors, (
        f"Expected no console errors, got {len(errors)}:\n"
        + "\n".join(f"  [{m['level']}] {m['text']}" for m in errors)
    )


# Exported as a fixture for ergonomic test code.
@pytest.fixture
def assert_no_console_errors_fn():
    """Returns the ``assert_no_console_errors`` callable so tests can
    call it without re-importing."""
    return assert_no_console_errors


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo,
) -> Iterator[None]:
    """Dump artifacts when the ``call`` phase fails; a wrapper so the report is readable."""
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed:
        return
    page = getattr(item, "_primer_page", None)
    console = getattr(item, "_primer_console", None)
    artifacts = getattr(item, "_primer_artifacts", None)
    if page is None or artifacts is None:
        return
    try:
        page.screenshot(path=str(artifacts / "failure.png"), full_page=True)
    except Exception:  # noqa: BLE001 — best-effort
        pass
    if console is not None:
        (artifacts / "console.log").write_text(
            "\n".join(
                f"[{m['level']}] {m['text']}"
                + (f"\n{m['stack']}" if m.get("stack") else "")
                for m in console
            ),
            encoding="utf-8",
        )
    failed = getattr(item, "_primer_failed_requests", None)
    if failed is not None:
        (artifacts / "failed-requests.log").write_text(
            "\n".join(
                f"[{r.get('status') or r.get('failure')}] {r['method']} {r['url']}"
                for r in failed
            ),
            encoding="utf-8",
        )


@pytest.fixture(scope="module")
def console_root_url(base_url: str) -> str:
    """The SPA root, or a clean skip when the server has no build to serve."""
    url = f"{base_url}/console/"
    try:
        with httpx.Client(timeout=10.0) as c:
            resp = c.get(url)
    except httpx.HTTPError as exc:
        pytest.skip(f"server at {base_url} not reachable: {exc}")
    if resp.status_code != 200:
        pytest.skip(
            f"{url} answered {resp.status_code}: the server has no "
            "console build (run pnpm build inside web/)"
        )
    return url.rstrip("/")
