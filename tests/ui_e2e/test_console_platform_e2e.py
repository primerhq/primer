"""Platform and System routes: providers, collections, and system dashboard.

This test exercises the platform and system navigation against a live server:
- verifying the providers page has LLM and Web Fetch tabs,
- opening the register provider drawer,
- navigating to each major platform/system route and verifying its heading renders.

The test skips when the server does not serve ``/console/``.
"""

from __future__ import annotations

import httpx
import pytest

_RENDER_TIMEOUT_MS = 30_000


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
    return url


def test_platform_providers_collections_and_system_routes(
    page,
    console_root_url: str,
    console_messages: list[dict],
    failed_requests: list[dict],
    assert_no_console_errors_fn,
) -> None:
    console_messages.clear()
    failed_requests.clear()

    base = console_root_url.rstrip("/")

    page.goto(f"{base}/platform/providers", wait_until="domcontentloaded")
    tablist = page.get_by_role("tablist")
    tablist.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)

    llm_tab = page.get_by_role("tab", name="LLM")
    llm_tab.wait_for(state="visible", timeout=10_000)
    web_fetch_tab = page.get_by_role("tab", name="Web Fetch")
    web_fetch_tab.wait_for(state="visible", timeout=10_000)

    new_llm_button = page.get_by_role("button", name="New llm")
    new_llm_button.wait_for(state="visible", timeout=10_000)
    new_llm_button.click()
    dialog = page.get_by_role("dialog")
    dialog.wait_for(state="visible", timeout=5_000)
    page.keyboard.press("Escape")
    dialog.wait_for(state="hidden", timeout=5_000)

    routes = [
        ("/platform/agents", "Agents"),
        ("/platform/toolsets", "Toolsets"),
        ("/platform/tools", "Tools"),
        ("/platform/collections", "Collections"),
        ("/platform/secrets", "Secrets"),
        ("/system/dashboard", "Dashboard"),
    ]
    for path, heading in routes:
        page.goto(f"{base}{path}", wait_until="domcontentloaded")
        heading_el = page.get_by_role("heading", name=heading, exact=True).first
        heading_el.wait_for(state="visible", timeout=_RENDER_TIMEOUT_MS)

    assert_no_console_errors_fn(console_messages)
    assert not failed_requests, (
        "the console made failing requests:\n"
        + "\n".join(f"  {r['status'] or r['failure']} {r['url']}" for r in failed_requests)
    )