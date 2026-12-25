"""Shared fixtures for the UI e2e test suite.

These tests run against a live ``primer-app`` container (or ``primer api
--run-worker``) serving the operator console at ``/console/``. The
fixtures here do NOT start the server — that is the harness's
responsibility (see ``scripts/e2e/ui-bringup.sh``).

Three fixture families:

* ``client`` — ``httpx.AsyncClient`` bound to ``/v1``. Used for **test
  data setup + cleanup**, not for the behavior under test. The UI is
  exercised via Playwright; the API is the fast path for seeding
  fixtures (providers, agents, workspaces) and tearing them down.
* ``page`` — fresh Playwright page in a fresh browser context per test.
  Console-error and CSP-violation tracking is wired up automatically;
  ``assert_no_console_errors`` lets a test assert clean state at any
  point.
* ``artifact_dir`` — per-test directory under
  ``tests/ui_e2e/.state/artifacts/<test_id>/``. Failure hooks dump a
  screenshot + console log + network log here automatically.

Default-skip mechanism mirrors ``tests/e2e/conftest.py``: unless
``PRIMER_RUN_UI_E2E=1`` is set, every test module in this directory is
collected-then-ignored so a casual ``uv run pytest`` from the root
doesn't drag the browser stack in.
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


# ---------------------------------------------------------------------------
# Default-skip gate
# ---------------------------------------------------------------------------


if os.environ.get("PRIMER_RUN_UI_E2E") != "1":
    collect_ignore_glob = ["test_*.py"]


# ---------------------------------------------------------------------------
# Base URL + paths
# ---------------------------------------------------------------------------


def _base_url() -> str:
    """Where the primer server is listening.

    Defaults match ``scripts/e2e/ui-bringup.sh`` (and the production
    docker-compose). Override with ``PRIMER_UI_E2E_BASE_URL`` for
    non-standard setups.
    """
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


# ---------------------------------------------------------------------------
# Getting past the setup gate
# ---------------------------------------------------------------------------


_SETUP_PROVIDER_ID = "uie2e-setup-llm"
_SETUP_MODEL = "fake-model"


@pytest.fixture(scope="session", autouse=True)
def install_is_set_up(base_url: str) -> None:
    """Leave the install past the S5 setup gate before any journey runs.

    The console refuses to render its shell until setup is complete and
    shows the wizard instead: "Configure this install". Completeness
    needs an LLMProvider and a ModelProfile, and those come from the
    wizard, not from the startup seed pass, so a fresh bring-up serves
    the wizard to every journey. Each one then waits out its Playwright
    timeout on a shell element that is never coming, which is what left
    this whole lane red and, at 30 minutes of timeouts, unable to even
    report why.

    Seeding a provider is what a first-run operator does in the wizard.
    The seed pass then has the profile it needs to create the reserved
    agents, which are the remaining predicates.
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
    """Make the test user's main operator session before any journey loads the console (pivot P2 Task 14, lead ruling).

    The console opens a user's main session in the default workspace on their first login only: an empty-address load asks
    ``POST /v1/workspaces/{id}/main_session``, and opens the answer as a tab only when it says ``created: true``. This server runs
    with auth disabled, so every journey is the same user, and the first journey of a run would otherwise meet that open (a session
    tab in its studio, a full-screen session on a phone). Asking here first, over REST, makes every console load answer
    ``created: false``. Once per run on each xdist worker; the route answers the same row every time.
    ``tests/ui_e2e/test_prime_workspace_journey.py`` plays a first login on purpose.
    """
    import httpx as _httpx

    from tests._support.default_workspace import default_workspace_id_sync

    wid = default_workspace_id_sync(base_url)
    with _httpx.Client(base_url=base_url, timeout=60.0) as c:
        r = c.post(f"/v1/workspaces/{wid}/main_session")
    assert r.status_code in (200, 201), f"could not make the test user's main session in {wid}: {r.status_code} {r.text}"


@pytest.fixture(autouse=True)
def main_session_survives_the_test(base_url: str, main_session_exists: None, request: pytest.FixtureRequest) -> Iterator[None]:
    """After every journey, make sure the test user's main operator session is still open, and say which journey ended it if not.

    ``main_session_exists`` makes the session once per run so every console load answers ``created: false`` (the console opens the main session as
    a tab, full screen on a phone, only on ``created: true``). A journey that ends or deletes it (an End on the session it happens to have open, a
    cleanup that sweeps the workspace's sessions) makes the NEXT console load of the run answer ``created: true``: the open lands on whatever that
    journey was doing, a random later test fails on a view it never asked for. Asking again over REST after each journey restores the session (the
    route makes one when none is open), so the invariant the harness relies on holds for every journey, and the warning names the culprit.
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


# ---------------------------------------------------------------------------
# LAN-reachable mock LLM (container stacks sit in their own network
# namespace - a 127.0.0.1-bound mock, like tests/_support/mock_llm_
# fixtures.py's own session fixture, is unreachable from inside primer-
# app there; scripts/e2e/run_mock_llm.py documents the same constraint
# for the manual/diagnostic flow this fixture productionizes).
# ---------------------------------------------------------------------------


def _guess_lan_ip() -> str | None:
    """Best-effort LAN IP so a container on the host's compose network can
    reach this test process. Never raises - falls back to loopback (still
    correct for a host-process primer server, just not a container one)."""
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
    """Yield (registry, base_url) for a session-long mock OpenAI server
    bound to 0.0.0.0 and advertised at its LAN IP, so a primer-app
    CONTAINER (ui-bringup.sh's stack) can reach it - the plain 127.0.0.1
    tests/_support/mock_llm_fixtures.py fixture only works for a host-
    process server (tests/e2e's own suite)."""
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


# ---------------------------------------------------------------------------
# httpx client (for test data setup + cleanup, NOT for behavior under test)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """Per-test async HTTP client bound to ``/v1``.

    Mirrors ``tests/e2e/conftest.py:client`` so a test can hop between
    the two suites' style with no surprises. Use this for seeding
    rows (providers, agents, workspaces) and for cleanup DELETEs —
    NOT for the behavior the test is asserting (that's what Playwright
    is for).
    """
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
    """A local-workspace agent session for a journey that writes its own transcript (``tests/ui_e2e/_session_seed.py``), and its rows taken away again when the journey ends, whatever it did.

    A row that cannot be deleted fails the journey's teardown: a journey must not leave rows behind on a shared install, and not saying so is how they pile up.
    """
    from tests.ui_e2e._session_seed import delete_seeded, seed_session

    rows = seed_session(base_url, tmp_path, unique_suffix, description="delegation nesting probe")
    try:
        yield rows
    finally:
        left = delete_seeded(base_url, rows)
        assert not left, f"seeded rows that could not be deleted: {left}"


# ---------------------------------------------------------------------------
# Artifact directory (screenshots + logs land here on failure)
# ---------------------------------------------------------------------------


_ARTIFACTS_ROOT = Path(__file__).parent / ".state" / "artifacts"


def _safe_test_id(nodeid: str) -> str:
    """Turn ``tests/ui_e2e/test_foo.py::test_bar[ws-1]`` into a
    filesystem-safe slug. Strips the path, keeps the function + params."""
    leaf = nodeid.rsplit("::", 1)[-1]
    return re.sub(r"[^A-Za-z0-9._-]+", "_", leaf)[:120]


@pytest.fixture
def artifact_dir(request: pytest.FixtureRequest) -> Path:
    """Per-test directory under ``.state/artifacts/``.

    Created lazily on first access. Anything written here survives
    teardown — the harness inspects it in Phase 5 of the UI loop.
    """
    d = _ARTIFACTS_ROOT / _safe_test_id(request.node.nodeid)
    d.mkdir(parents=True, exist_ok=True)
    return d


# ---------------------------------------------------------------------------
# Playwright wiring — chromium, fresh context per test, no-cache, console
# tracking, automatic artifact capture on failure
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict) -> dict:
    """Override pytest-playwright defaults.

    * ``viewport``: 1366x768 — large enough that modals don't trigger
      the just-fixed scroll-to-footer code path by accident; small
      enough that the "modal scroll under 600px" regression test still
      exercises the path explicitly.
    * ``ignore_https_errors``: True — the dev container is http-only
      today, but operators may proxy through https in the future.
    * ``user_agent``: marked so server logs can grep for ``primer-ui-e2e``.
    """
    return {
        **browser_context_args,
        "viewport": {"width": 1366, "height": 768},
        "ignore_https_errors": True,
        "user_agent": "Mozilla/5.0 (primer-ui-e2e) Playwright",
    }


@pytest.fixture
def console_messages() -> list[dict]:
    """Mutable list the ``page`` fixture appends every console message
    into. Tests can read it directly OR call ``assert_no_console_errors``
    to assert the list contains no ``error`` / ``warning`` levels and
    no CSP refusals.
    """
    return []


@pytest.fixture
def failed_requests() -> list[dict]:
    """Mutable list the ``page`` fixture appends every failed network
    request into. A failure is either ``requestfailed`` (network error)
    or a response with status >= 400. The 'Failed to load resource:
    status 404' console messages don't carry the URL, so this is the
    diagnostic channel for fetch failures.
    """
    return []


@pytest.fixture
def context(context: "BrowserContext") -> "BrowserContext":
    """Clear the persisted ?force-desktop=1 escape hatch for this test's context.

    viewport.js's forceDesktopActive() PERSISTS a ?force-desktop=1 visit into
    localStorage ("primer.force-desktop"), and while it is set the 390px band
    renders the desktop shell - a mobile journey then waits out its full
    timeout on nv-mobile-shell, which will never come (GHA runs 39346172295 /
    39352650049). Removed in an init script at context creation rather than
    once up front: it runs before each document's own scripts, so a
    same-context navigation that re-sets the flag mid-test cannot leak into
    the next document. The try/catch keeps it silent on about:blank, where
    localStorage access itself throws SecurityError.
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
    """Wraps pytest-playwright's ``page`` fixture to:

    * Subscribe to ``console`` and ``pageerror`` events; every message
      is appended to the test-scoped ``console_messages`` list.
    * Navigate to the console root before yielding. Tests can navigate
      further via ``page.goto(...)``; the initial nav guarantees React
      has bootstrapped (Babel runtime + foundation modules loaded).
    * On test failure, dump a screenshot + console log to
      ``artifact_dir/``. The hook is in
      ``pytest_runtest_makereport`` below.
    """

    def _on_console(msg: "ConsoleMessage") -> None:
        # pytest-playwright exposes ConsoleMessage with .type, .text, .location
        console_messages.append({
            "level": msg.type,
            "text": msg.text,
            "location": dict(msg.location) if msg.location else None,
        })

    def _on_pageerror(err: BaseException) -> None:
        # pageerror events fire on uncaught exceptions; treat as error.
        # Playwright's Error carries the JS stack on .stack — without it,
        # a bare "Cannot read properties of null" message is nearly
        # useless for tracking down the throw site (every pageerror
        # investigation used to re-derive this the hard way via static
        # grepping across the whole ui/ tree). Truncated defensively:
        # a pathological stack (recursion, minified bundle) should not
        # blow up the artifact.
        stack = getattr(err, "stack", None)
        console_messages.append({
            "level": "pageerror",
            "text": str(err),
            "location": None,
            "stack": stack[:4000] if isinstance(stack, str) else None,
        })

    def _on_requestfailed(req) -> None:
        failure = req.failure or "unknown"
        # net::ERR_ABORTED is a fetch cancelled by navigation / useResource
        # cleanup — a route change aborts the prior route's in-flight mount
        # fetches (sessions/workspaces/workers/find). It is never a
        # server/route failure, so it is universally benign for these console
        # smoke tests. Filter it at the capture point so no individual
        # route-nav test has to special-case it (several didn't, and flaked
        # the e2e job intermittently).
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
    """Opt in when page callbacks call route.fetch or defer a response.

    This finalizes before pytest-playwright closes the context. Deferred routes
    must be appended to the yielded list and removed when the test answers them.
    Other journeys may deliberately leave requests unresolved, so waiting is
    opt-in rather than imposed on every page fixture.
    """
    from tests.ui_e2e._route_lifecycle import draining_page_routes

    with draining_page_routes(page) as pending:
        yield pending


def assert_no_console_errors(
    console_messages: list[dict],
    *,
    ignore_patterns: list[str] | None = None,
) -> None:
    """Assert that no console message at ``error`` level (and no
    ``pageerror``) was recorded. ``ignore_patterns`` is a list of
    regex strings; messages whose ``.text`` matches any pattern are
    excluded from the assertion.

    Common ignores callers may pass:
    * ``r"net::ERR_ABORTED"`` — fetch abort on navigation, harmless.
    * ``r"Failed to load resource:.*favicon"`` — favicon racing.
    """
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


# ---------------------------------------------------------------------------
# Per-test failure capture: screenshot + console + network
# ---------------------------------------------------------------------------


@pytest.hookimpl(tryfirst=True, hookwrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo,
) -> Iterator[None]:
    """On any test failure during the ``call`` phase, dump artifacts.

    Runs as a wrapper so the report is available when we look at it.
    Only acts on failures so passing tests don't churn the filesystem.
    """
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
