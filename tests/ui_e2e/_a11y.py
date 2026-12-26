"""One definition of "a visible control with no accessible name", for the journeys and the sweep over the real page.

CHROMIUM names the controls (``Accessibility.getPartialAXTree`` over CDP): a DOM heuristic disagrees with it both
ways. The page only lists candidates (``CANDIDATES_JS``); ``verdict`` is the rule. Ignored nodes are skipped; an
empty or all-whitespace name is unnamed, and so is one that comes only from a ``placeholder``. A ``div`` with only
a click handler is not seen: ``docs/dev/subsystems/ui-pages.md``.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from playwright.sync_api import CDPSession, Page

# The sweep's allowlist: (a regex searched in the control's outer HTML, why it cannot be named). Empty on purpose;
# an entry that matches nothing fails the sweep.
ALLOWLIST: list[tuple[str, str]] = []

# Characters of a control's outer HTML that are reported and matched, so name a stable attribute near the start.
HTML_WINDOW = 220

PROBE_ATTRIBUTE = "data-a11y-probe"

CANDIDATES_JS = r"""(args) => {
  const { rootSel, window: win, attr, chrome } = args;
  const shown = e => { const s = getComputedStyle(e); return s.visibility !== 'hidden' && s.display !== 'none' && e.getClientRects().length > 0; };
  const roots = rootSel ? Array.from(document.querySelectorAll(rootSel)).filter(shown) : [document.documentElement];
  if (!roots.length) return { error: 'the root selector ' + JSON.stringify(rootSel) + ' matches no visible element', candidates: [] };
  const ROLES = ['button', 'link', 'textbox', 'searchbox', 'combobox', 'listbox', 'option', 'checkbox', 'radio', 'switch', 'slider', 'spinbutton', 'tab',
                 'menuitem', 'menuitemcheckbox', 'menuitemradio', 'treeitem'];
  const SELECTOR = 'input, select, textarea, button, summary, a[href], [contenteditable], [role]';
  const NATIVE = ['INPUT', 'SELECT', 'TEXTAREA', 'BUTTON', 'SUMMARY'];
  const seen = new Set();
  const found = [];
  for (const root of roots) {
    for (const e of root.querySelectorAll(SELECTOR)) {
      if (seen.has(e)) continue;
      seen.add(e);
      const role = (e.getAttribute('role') || '').trim().split(/\s+/)[0];
      const editable = e.isContentEditable && e.getAttribute('contenteditable') !== 'false' && !(e.parentElement && e.parentElement.isContentEditable);
      const native = NATIVE.includes(e.tagName) || (e.tagName === 'A' && e.hasAttribute('href'));
      if (!native && !editable && !ROLES.includes(role)) continue;
      if (e.tagName === 'INPUT' && e.type === 'hidden') continue;
      if (!shown(e) || e.closest('[aria-hidden="true"], [inert]')) continue;
      found.push({ e, editable });
    }
  }
  found.sort((a, b) => (a.e.compareDocumentPosition(b.e) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
  return {
    error: null,
    candidates: found.map(({ e, editable }, i) => {
      const html = e.outerHTML.replace(/\s+/g, ' ').slice(0, win);   // before the mark goes on: the report must be the page's own markup
      e.setAttribute(attr, String(i));
      return { html, testid: e.getAttribute('data-testid') || '', editable, body: !(chrome && e.closest(chrome)) };
    }),
  };
}"""

CLEAR_JS = "(attr) => document.querySelectorAll('[' + attr + ']').forEach(e => e.removeAttribute(attr))"

# What a surface says about itself, after ``api_problem`` (the network is the first guard, since no list of error
# shapes is complete): anything still loading, and the console's error banners. Not seen by shape, so left to the
# network guard: a red span in a table row, a stuck title, a list that reads "No providers match" while it loads.
ERROR_BANNER = '.nv-form-error, .banner-error, .nv-doc-problem, [role="alert"], .sh-file-conflict, .nv-bind-empty[style*="--red"]'
WARNING_HINT = ".field-help.warn"
FAILURE_WORDS = r"couldn.?t|could not|failed|unable"
LOADING_TEXT = r"^(loading|checking|reading)\b|^\u2026$"

PAGE_STATE_JS = r"""(args) => {
  const { rootSel, errorSel, warnSel, failureWords, loadingText } = args;
  const shown = e => { const s = getComputedStyle(e); return s.visibility !== 'hidden' && s.display !== 'none' && e.getClientRects().length > 0; };
  const roots = rootSel ? Array.from(document.querySelectorAll(rootSel)).filter(shown) : [document.documentElement];
  if (!roots.length) return { error: 'the root selector ' + JSON.stringify(rootSel) + ' matches no visible element', loading: [], errors: [] };
  const text = e => (e.textContent || '').replace(/\s+/g, ' ').trim();
  const own = e => Array.from(e.childNodes).filter(n => n.nodeType === Node.TEXT_NODE).map(n => n.textContent).join(' ').replace(/\s+/g, ' ').trim();
  const rx = new RegExp(loadingText, 'i');
  const failed = new RegExp(failureWords, 'i');
  const loading = [], errors = [];
  const seen = new Set();
  for (const root of roots) {
    for (const e of [root, ...root.querySelectorAll('*')]) {
      if (seen.has(e) || !shown(e)) continue;
      seen.add(e);
      if (e.classList.contains('spinner')) loading.push(e.tagName.toLowerCase() + '.spinner');
      else if (e.getAttribute('aria-busy') === 'true') loading.push(e.tagName.toLowerCase() + '[aria-busy=true]');
      else if (rx.test(own(e))) loading.push(own(e).slice(0, 80));
      if (e.matches(errorSel) && text(e) && !e.parentElement.closest(errorSel)) errors.push(text(e).slice(0, 120));
      else if (e.matches(warnSel) && failed.test(text(e))) errors.push(text(e).slice(0, 120));
    }
  }
  return { error: null, loading, errors };
}"""


_INVISIBLE = re.compile(r"[\s\u200b-\u200d\u2060\ufeff]+")


def effective_source_entry(sources: list[dict[str, Any]]) -> dict[str, Any]:
    """Per Chromium's source list: the first that produced a value and was not superseded."""
    for source in sources or []:
        value = (source.get("value") or {}).get("value")
        if value and not source.get("superseded") and not source.get("invalid"):
            return source
    return {}


def effective_source(sources: list[dict[str, Any]]) -> str:
    """The name's source (``attribute``, ``contents``, ``labelfor`` ...), or ``""`` when none produced one."""
    entry = effective_source_entry(sources)
    return str(entry.get("nativeSource") or entry.get("type") or "") if entry else ""


def _is_named_by_its_own_placeholder_through_itself(ax: dict[str, Any], sources: list[dict[str, Any]], name: str) -> bool:
    """``aria-labelledby`` pointing at the control itself makes Chromium read the placeholder as a label."""
    entry = effective_source_entry(sources)
    if entry.get("attribute") != "aria-labelledby" or ax.get("backendDOMNodeId") is None:
        return False
    related = [node for node in ((entry.get("attributeValue") or {}).get("relatedNodes") or []) if str(node.get("text") or "").strip()]
    if not related or any(node.get("backendDOMNodeId") != ax["backendDOMNodeId"] for node in related):
        return False
    placeholders = [(source.get("value") or {}).get("value") for source in sources if source.get("type") == "placeholder" and source.get("attribute") == "placeholder"]
    return name in [str(value) for value in placeholders if value]


def verdict(ax: dict[str, Any] | None) -> tuple[str, str]:
    """``(outcome, why)`` for one accessibility node; ``outcome`` is ``skipped``, ``named`` or ``unnamed``."""
    if not ax or ax.get("ignored"):
        return "skipped", "not in the accessibility tree"
    name_value = ax.get("name") or {}
    name = _INVISIBLE.sub("", str(name_value.get("value") or ""))
    if not name:
        return "unnamed", "no accessible name"
    sources = name_value.get("sources") or []
    source = effective_source(sources)
    if source == "placeholder":
        return "unnamed", "its only name is its placeholder"
    if _is_named_by_its_own_placeholder_through_itself(ax, sources, str(name_value.get("value") or "")):
        return "unnamed", "its only name is its placeholder (its aria-labelledby points at itself)"
    return "named", source or "name"


@dataclass
class Examination:
    """One look at a page: controls examined (none proves nothing), those in the body, those hidden, the unnamed."""

    examined: int = 0
    body: int = 0
    skipped: int = 0
    unnamed: list[dict[str, str]] = field(default_factory=list)

    @property
    def html(self) -> list[str]:
        return [item["html"] for item in self.unnamed]


class _Stale(Exception):
    """A candidate left the page before the browser was asked about it."""


class AxProbe:
    """Chromium's accessibility tree for the candidate controls of a page, over one CDP session."""

    def __init__(self, page: Page) -> None:
        self.page = page
        self.cdp: CDPSession = page.context.new_cdp_session(page)
        self.cdp.send("Accessibility.enable")

    def close(self) -> None:
        self.cdp.detach()

    def examine(self, root: str | None = None, *, chrome: str | None = None, _after_marking: Callable[[], None] | None = None) -> Examination:
        """Examine every candidate under ``root`` (the document when none); raises when nothing visible matches it.

        Controls under ``chrome`` (a modal's title and footer) are examined but not counted in ``body``. A page that
        changes under the probe is looked at once more; ``_after_marking`` is a seam to make it change.
        """
        try:
            return self._examine_once(root, chrome, _after_marking)
        except _Stale:
            pass
        try:
            return self._examine_once(root, chrome, _after_marking)
        except _Stale as exc:
            raise AssertionError(f"the page kept changing under the probe: {exc}") from exc

    def _examine_once(self, root: str | None, chrome: str | None, after_marking: Callable[[], None] | None) -> Examination:
        from playwright.sync_api import Error as BrowserError

        found = self.page.evaluate(CANDIDATES_JS, {"rootSel": root, "window": HTML_WINDOW, "attr": PROBE_ATTRIBUTE, "chrome": chrome})
        try:
            if found["error"]:
                raise AssertionError(found["error"])
            candidates = found["candidates"]
            out = Examination()
            if not candidates:
                return out
            if after_marking:
                after_marking()
            try:
                document = self.cdp.send("DOM.getDocument", {"depth": 0})["root"]["nodeId"]
                for index, candidate in enumerate(candidates):
                    # Found by its mark: a control added or removed meanwhile cannot shift answers onto its neighbours.
                    node_id = self.cdp.send("DOM.querySelector", {"nodeId": document, "selector": f'[{PROBE_ATTRIBUTE}="{index}"]'})["nodeId"]
                    if not node_id:
                        raise _Stale(f"candidate {index} ({candidate['html'][:60]!r}) left the page")
                    nodes = self.cdp.send("Accessibility.getPartialAXTree", {"nodeId": node_id, "fetchRelatives": False})["nodes"]
                    ax = nodes[0] if nodes else None
                    outcome, why = verdict(ax)
                    if outcome == "skipped":
                        out.skipped += 1
                        continue
                    out.examined += 1
                    out.body += 1 if candidate["body"] else 0
                    if outcome == "unnamed":
                        role = ((ax or {}).get("role") or {}).get("value") or ""
                        out.unnamed.append({"html": candidate["html"], "testid": candidate["testid"], "role": role, "why": why})
            except BrowserError as exc:
                raise _Stale(str(exc)) from exc
            return out
        finally:
            self.page.evaluate(CLEAR_JS, PROBE_ATTRIBUTE)


def unnamed_controls(page: Page, root: str | None = None) -> list[str]:
    """The outer HTML of every visible control under ``root`` that Chromium gives no name."""
    probe = AxProbe(page)
    try:
        return probe.examine(root).html
    finally:
        probe.close()


def classify(found: dict[str, list[str]], allowlist: list[tuple[str, str]]) -> tuple[dict[str, list[str]], list[str]]:
    """Split findings into the controls no allowlist entry excuses, and the entries that excused nothing.

    Every matching entry is credited, so one shadowed by a broader entry is not called stale.
    """
    allowed = [re.compile(pattern) for pattern, _reason in allowlist]
    used: set[int] = set()
    unnamed: dict[str, list[str]] = {}
    for html, surfaces in found.items():
        hits = [i for i, rx in enumerate(allowed) if rx.search(html)]
        used.update(hits)
        if not hits:
            unnamed[html] = sorted(set(surfaces))
    stale = [allowlist[i][0] for i in range(len(allowlist)) if i not in used]
    return unnamed, stale


def is_event_stream(resource_type: str, content_type: str | None) -> bool:
    """An event stream stays open as long as the page: neither in flight nor failed."""
    return resource_type == "eventsource" or "text/event-stream" in (content_type or "")


def api_problem(*, method: str, url: str, resource_type: str, status: int | None = None, failure: str | None = None) -> str | None:
    """A ``/v1`` answer of 500 or more, or a failed ``/v1`` request; else ``None``.

    A 4xx is often normal, ``net::ERR_ABORTED`` is a cancelled poll, and event streams do not count.
    """
    if "/v1/" not in url or resource_type == "eventsource":
        return None
    label = f"{method} /v1/" + url.split("/v1/", 1)[1].split("?", 1)[0]
    if failure is not None:
        return None if "ERR_ABORTED" in failure else f"{label} failed ({failure})"
    if status is not None and status >= 500:
        return f"{label} answered {status}"
    return None


class SweepDeadlineExceeded(Exception):
    """The sweep passed its wall-clock deadline.

    An ordinary exception, so the test's ``finally`` runs with a live browser. A signal timeout does not: raised
    inside Playwright's dispatcher, it leaves every later sync call spinning.
    """


class Budget:
    """The sweep-wide limit on waiting for stuck surfaces, which together could outlast the test's timeout.

    After ``limit`` used-up waits, later ones are ``short_ms``. With ``deadline_s`` the clock starts at the first
    ``wait_ms`` or ``check``, and past it both raise. ``wait_ms`` raises instead of returning 0: Playwright reads
    ``timeout=0`` as no timeout. ``clock`` is for a test.
    """

    def __init__(self, limit: int = 5, short_ms: int = 1000, deadline_s: float | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        if short_ms <= 0:
            raise ValueError(f"short_ms must be positive (Playwright treats a timeout of 0 as none), not {short_ms}")
        self.limit = limit
        self.short_ms = short_ms
        self.deadline_s = deadline_s
        self.clock = clock
        self.used = 0
        self._started: float | None = None

    @property
    def exhausted(self) -> bool:
        return self.used >= self.limit

    def _remaining_ms(self) -> int | None:
        if self.deadline_s is None:
            return None
        now = self.clock()
        if self._started is None:
            self._started = now
        return max(0, int((self._started + self.deadline_s - now) * 1000))

    @property
    def expired(self) -> bool:
        remaining = self._remaining_ms()
        return remaining is not None and remaining <= 0

    def spent(self) -> None:
        self.used += 1

    def wait_ms(self, normal_ms: int) -> int:
        if normal_ms <= 0:
            raise ValueError(f"a wait must be positive (Playwright treats a timeout of 0 as none), not {normal_ms}")
        wait = min(normal_ms, self.short_ms) if self.exhausted else normal_ms
        remaining = self._remaining_ms()
        if remaining is None:
            return wait
        if remaining <= 0:
            raise SweepDeadlineExceeded(f"the sweep ran past its {self.deadline_s} s deadline before a wait of {normal_ms} ms")
        return min(wait, remaining)

    def check(self, surface: str) -> None:
        if self.expired:
            raise SweepDeadlineExceeded(f"the sweep ran past its {self.deadline_s} s deadline before {surface!r}")


@dataclass
class PageState:
    """What under a surface is still loading, and the error banners it shows."""

    loading: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def page_state(page: Page, root: str | None = None) -> PageState:
    """Loading and error states under ``root`` (must match a visible element; the document when none)."""
    found = page.evaluate(PAGE_STATE_JS, {"rootSel": root, "errorSel": ERROR_BANNER, "warnSel": WARNING_HINT, "failureWords": FAILURE_WORDS, "loadingText": LOADING_TEXT})
    if found["error"]:
        raise AssertionError(found["error"])
    return PageState(loading=found["loading"], errors=found["errors"])


@dataclass
class Look:
    """One surface: controls examined, those in its body, those Chromium hid."""

    examined: int = 0
    body: int = 0
    skipped: int = 0


def counts_table(looks: dict[str, Look], floors: dict[str, int]) -> str:
    """One line per surface, printed every run: the floors are calibrated from it."""
    width = max([len(name) for name in looks] + [len("surface")])
    lines = [f"{'surface'.ljust(width)}  {'examined':>8}  {'body':>5}  {'floor':>5}  {'skipped':>7}"]
    for name, look in looks.items():
        floor = floors.get(name)
        lines.append(f"{name.ljust(width)}  {look.examined:>8}  {look.body:>5}  {'-' if floor is None else floor:>5}  {look.skipped:>7}")
    return "\n".join(lines)


def evaluate_sweep(*, found: dict[str, list[str]], allowlist: list[tuple[str, str]], visited: list[str], expected: list[str], looks: dict[str, Look], floors: dict[str, int],
                   notes: list[str], page_errors: list[str], left: list[str], completed: bool = True) -> list[str]:
    """Every guard at the end of the sweep, as a pure function: the problems found (empty is a pass).

    ``found`` is the unnamed controls, ``visited`` the surfaces looked at (against ``expected``), ``looks`` the counts
    (against the body ``floors``), ``notes`` what pages said of themselves, ``left`` seeded rows not deleted. A sweep
    that died (``completed`` false) is not also blamed for surfaces it never reached.
    """
    problems: list[str] = []
    unnamed, stale = classify(found, allowlist)
    if unnamed:
        report = "\n".join(f"  {', '.join(surfaces)}\n      {html}" for html, surfaces in unnamed.items())
        problems.append(f"{len(unnamed)} control(s) with no name, by surface:\n{report}")
    if completed and visited != expected:
        problems.append("the sweep did not visit exactly the surfaces it lists, difference: " + str(sorted(set(expected) ^ set(visited))) + f" ({len(visited)} visited, {len(expected)} listed)")
    thin = []
    for name, look in looks.items():
        if name not in floors:
            thin.append(f"{name}: no floor is set for it")
        elif look.body < floors[name]:
            thin.append(f"{name}: {look.body} control(s) in its body, at least {floors[name]} expected ({look.examined} examined with the chrome)")
    if thin:
        problems.append("surfaces that examined too few controls:\n  " + "\n  ".join(thin))
    if notes:
        problems.append("problems with the pages themselves:\n  " + "\n  ".join(notes))
    if page_errors:
        problems.append(f"page errors during the sweep: {page_errors}")
    if stale:
        problems.append(f"allowlist entries that match nothing in this run (remove them): {stale}")
    if left:
        problems.append(f"seeded rows that could not be deleted: {left}")
    return problems
