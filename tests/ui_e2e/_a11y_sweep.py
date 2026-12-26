"""The accessibility sweep's recorder: what it waits for, notes and counts on one page.

``arrive`` waits for a surface's own marker, ``at`` waits for requests and loading and records a look, ``reach`` opens a
page. A missing marker, an error banner or a failed request is a note, not a failure, so one broken page does not stop
the sweep. ``Budget`` bounds every wait and raises past the deadline.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import Page, expect

from tests.ui_e2e._a11y import AxProbe, Budget, Look, api_problem, is_event_stream, page_state
from tests.ui_e2e._a11y_surfaces import CHROME, ready_selectors

READY_TIMEOUT_MS = 15_000      # a surface has this long to show a marker
LOADED_TIMEOUT_S = 10          # ... and to stop saying it is loading
IDLE_TIMEOUT_S = 10            # ... and its /v1 requests to answer
PLAYWRIGHT_DEFAULT_MS = 30_000  # a page's own default timeout, which a call without one of its own takes


class Sweep:
    def __init__(self, page: Page, *, ready_timeout_ms: int = READY_TIMEOUT_MS, loaded_timeout_s: float = LOADED_TIMEOUT_S, idle_timeout_s: float = IDLE_TIMEOUT_S,
                 budget: Budget | None = None) -> None:
        self.page = page
        self.probe = AxProbe(page)
        self.ready_timeout_ms = ready_timeout_ms
        self.loaded_timeout_s = loaded_timeout_s
        self.idle_timeout_s = idle_timeout_s
        self.budget = budget or Budget()
        self.found: dict[str, list[str]] = {}
        self.visited: list[str] = []
        self.looks: dict[str, Look] = {}
        self.notes: list[str] = []
        self.network: list[str] = []
        self._reported = 0
        self._inflight: set = set()
        self._closed = False
        self._listeners = [("request", self._on_request), ("response", self._on_response), ("requestfinished", self._on_done), ("requestfailed", self._on_failed)]
        for event, handler in self._listeners:
            page.on(event, handler)


    @staticmethod
    def _api(request) -> bool:
        return "/v1/" in request.url and request.resource_type != "eventsource"

    @property
    def in_flight(self) -> list:
        """The ``/v1`` requests the page has made and not had an answer to (an event stream is not one)."""
        return list(self._inflight)

    def _on_request(self, request) -> None:
        # Forget requests when the navigation starts, not at domcontentloaded, which would drop the new document's own.
        if request.is_navigation_request() and request.frame.parent_frame is None:
            self._inflight.clear()
        if self._api(request):
            self._inflight.add(request)

    def _on_response(self, response) -> None:
        request = response.request
        if request.is_navigation_request() and request.frame.parent_frame is None:
            # Committed: what is in flight now is the new document's, since the old one's requests never finish.
            self._inflight.clear()
        if is_event_stream(request.resource_type, response.headers.get("content-type")):
            self._inflight.discard(request)
            return
        problem = api_problem(method=request.method, url=request.url, resource_type=request.resource_type, status=response.status)
        if problem:
            self.network.append(problem)

    def _on_done(self, request) -> None:
        self._inflight.discard(request)

    def _on_failed(self, request) -> None:
        self._inflight.discard(request)
        problem = api_problem(method=request.method, url=request.url, resource_type=request.resource_type, failure=request.failure or "failed")
        if problem:
            self.network.append(problem)

    def close(self) -> None:
        """Note what the page's last moments did to the network (they belong to a note too), stop listening and detach the probe. Safe to call twice."""
        if self._closed:
            return
        self._closed = True
        self.note_network("after the last look")
        for event, handler in self._listeners:
            self.page.remove_listener(event, handler)
        # Give teardown Playwright's default timeout back, not what was left of the budget.
        self.page.set_default_timeout(PLAYWRIGHT_DEFAULT_MS)
        self.page.set_default_navigation_timeout(PLAYWRIGHT_DEFAULT_MS)
        self.probe.close()


    def arrive(self, kind: str, name: str, surface: str | None = None) -> bool:
        """Wait for the page of ``kind``/``name`` to show every marker of ``ready_selectors``. ``False`` (and a note) when one never shows."""
        label = surface or f"{kind} {name}"
        self.budget.check(label)
        self.bound_defaults()
        for marker in ready_selectors(kind, name):
            try:
                expect(self.page.locator(marker).first).to_be_visible(timeout=self.budget.wait_ms(self.ready_timeout_ms))
            except AssertionError:
                self.budget.spent()
                self.notes.append(f"{label}: never showed {marker}")
                return False
        return True

    def bound_defaults(self) -> None:
        """Make what the budget has left the page's default timeout, for calls that pass none (``goto``,
        ``get_attribute``).

        A call handed a timeout keeps it, and a helper may spend it twice; the thread timeout leaves room. Raises
        ``SweepDeadlineExceeded`` past the deadline.
        """
        left = self.budget.wait_ms(PLAYWRIGHT_DEFAULT_MS)
        self.page.set_default_timeout(left)
        self.page.set_default_navigation_timeout(left)

    def reach(self, surface: str, open_it: Callable[[], None]) -> bool:
        """Run ``open_it`` and say whether it worked: a navigation timeout is a note and False, only the deadline goes
        through.
        """
        self.bound_defaults()
        try:
            open_it()
        except (AssertionError, BrowserError) as exc:
            self.budget.spent()
            self.skip(surface, f"it could not be opened ({type(exc).__name__}: {str(exc).splitlines()[0][:120] if str(exc) else ''})")
            return False
        return True

    def _wait_until_idle(self, surface: str) -> None:
        """Wait until no ``/v1`` request is in flight, within the budget.

        A round trip to the page first reports requests just started. The set must then be empty twice, a quarter second
        apart.
        """
        deadline = time.monotonic() + self.budget.wait_ms(int(self.idle_timeout_s * 1000)) / 1000
        quiet = 0
        while True:
            self.page.evaluate("1")
            quiet = 0 if self._inflight else quiet + 1
            if quiet >= 2 or time.monotonic() >= deadline:
                break
            self.page.wait_for_timeout(100 if self._inflight else 250)
        if self._inflight:
            self.budget.spent()
            self.notes.append(f"{surface}: still waiting for " + ", ".join(sorted(f"{r.method} {r.url.split('?', 1)[0].split('/v1/', 1)[-1]}" for r in self._inflight)))


    def at(self, surface: str, root: str | None = None, *, ready: list[str] | None = None, check_page: bool = True) -> None:
        """Record the unnamed controls under ``root`` (a selector for a visible element, else the whole page).

        First every ``ready`` marker, the requests and, with ``check_page``, loading; a failure is a note and the look
        is still taken.
        """
        self.budget.check(surface)
        self.bound_defaults()
        self.visited.append(surface)
        for marker in ready or []:
            try:
                expect(self.page.locator(marker).first).to_be_visible(timeout=self.budget.wait_ms(self.ready_timeout_ms))
            except AssertionError:
                self.budget.spent()
                self.notes.append(f"{surface}: never showed {marker}")
        self._wait_until_idle(surface)
        state = page_state(self.page, root)
        if check_page:
            deadline = time.monotonic() + self.budget.wait_ms(int(self.loaded_timeout_s * 1000)) / 1000
            while state.loading and time.monotonic() < deadline:
                self.page.wait_for_timeout(250)
                state = page_state(self.page, root)
            if state.loading:
                self.budget.spent()
                self.notes.append(f"{surface}: still loading after {self.loaded_timeout_s} s: {state.loading}")
            if state.errors:
                self.notes.append(f"{surface}: an error banner under it: {state.errors}")
        self.page.wait_for_timeout(250)  # let a just-opened surface finish painting
        try:
            result = self.probe.examine(root, chrome=CHROME)
        except AssertionError as exc:   # the page kept changing under the probe, even after its retry: this surface is noted and empty, the sweep goes on
            self.notes.append(f"{surface}: could not be looked at: {exc}")
            self.looks[surface] = Look()
            self.note_network(surface)
            return
        self.looks[surface] = Look(examined=result.examined, body=result.body, skipped=result.skipped)
        for item in result.unnamed:
            self.found.setdefault(item["html"], []).append(surface)
        self.note_network(surface)

    def note_network(self, surface: str) -> None:
        """The requests that failed or answered 500 or more since the last look are this surface's notes (each once)."""
        for problem in dict.fromkeys(self.network[self._reported:]):
            self.notes.append(f"{surface}: {problem}")
        self._reported = len(self.network)

    def skip(self, surface: str, why: str) -> None:
        """A surface that could not be reached: visited, with nothing in its body, and the reason noted (the floor then reports it too)."""
        self.visited.append(surface)
        self.looks[surface] = Look()
        self.notes.append(f"{surface}: not looked at, {why}")
        self.note_network(surface)
