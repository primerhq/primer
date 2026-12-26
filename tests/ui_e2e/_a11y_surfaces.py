"""What the a11y sweep visits, as data: pages, how each create form opens and each surface proves it is itself. No
browser here. ``expected_surfaces`` is exactly what a complete sweep records, so a form that fails to open fails it.
``Form(button, root, then)`` presses ``button`` and expects ``root``, never the page's own and absent before; an empty
list means no form (``NO_FORM`` says why). Only a provider class's first kind is swept. ``FLOORS`` is the fewest
controls in a surface's body (``CHROME`` does not count): about half of what an install with the sweep's seeds draws."""

from __future__ import annotations

from typing import NamedTuple

MODAL = ".modal"
OVERLAY = '[data-testid^="nv-overlay:"]'
PLATFORM = '[data-testid="nv-platform"]'
SYSTEM = '[data-testid="nv-view:system"]'
NEW_WORKSPACE_OVERLAY = '[data-testid="nv-overlay:new-workspace"]'

# Provider classes whose page is its own panel: no card grid and no ``pc-empty:<key>``.
PANEL_CLASSES = {"ssp", "workspace", "channel"}

PAGE_ROOTS = {OVERLAY, PLATFORM, SYSTEM}
FORM_ROOTS = {MODAL, NEW_WORKSPACE_OVERLAY}

REGISTER_TYPE = '[data-testid="pc-register-type"]'

# Fixed furniture (modal title and footer, overlay head and foot, kit header, phone tab bar, builder top bar):
# examined for names, not counted toward a floor.
CHROME = '.modal-h, .modal-f, .sheet-h, .sheet-f, .nv-overlay-head, .nv-overlay-foot, .pk-header, [role="tablist"], [data-testid="gb-topbar"]'


class Form(NamedTuple):
    button: str
    root: str
    then: str | None = None


def _register() -> Form:
    """The page's '+ Register' button opens its provider form directly."""
    return Form("+ Register", MODAL)


# The Platform pages that are overlays, opened by their legacy route.
LEGACY_FORMS: dict[str, list[Form]] = {
    "agents": [Form("New agent", MODAL)],
    "graphs": [Form("New graph", MODAL)],
    "triggers": [Form("Create trigger", MODAL)],
    "toolsets": [Form("New toolset", MODAL)],
    "approvals": [],
    "workspaces/providers": [_register()],
    "channels": [Form("New channel", MODAL)],          # enabled only while a channel provider exists: the sweep seeds one
    "channels/rules": [Form("New rule", MODAL)],        # its toolbar draws only while a channel provider exists
    "channels/providers": [_register()],
    "knowledge/collections": [Form("New collection", MODAL)],
    "subsystems/internal-collections": [Form("Configure", MODAL)],
    "providers/llm": [_register()],
    "providers/agent_runtime": [_register()],
    "providers/embedding": [_register()],
    "providers/cross_encoder": [_register()],
    "providers/stt": [_register()],
    "providers/tts": [_register()],
    "providers/web_search": [_register()],
    "providers/artifact_storage": [_register()],  # The first kind, db, is the one built.
    "ssp": [_register()],  # Same overlay shell, its own panel form.
}

# Each overlay's title (nv-overlay-title) tells "channels:rules" from "channels" under one testid.
LEGACY_TITLES: dict[str, str] = {
    "agents": "Agents",
    "graphs": "Graphs",
    "triggers": "Triggers",
    "toolsets": "Toolsets",
    "approvals": "Approvals",
    "workspaces/providers": "Providers",
    "channels": "Channels",
    "channels/rules": "Channel rules",
    "channels/providers": "Providers",
    "knowledge/collections": "Collections",
    "subsystems/internal-collections": "Internal collections",
    "providers/llm": "Providers",
    "providers/agent_runtime": "Providers",
    "providers/embedding": "Providers",
    "providers/cross_encoder": "Providers",
    "providers/stt": "Providers",
    "providers/tts": "Providers",
    "providers/web_search": "Providers",
    "providers/artifact_storage": "Providers",
    "ssp": "Providers",
}

# Custom Platform pages whose component is not shipped: the nav row exists only once it loads, so there is nothing
# to open. A page that ships moves to CUSTOM_PAGES and gets its ``PLATFORM_FORMS`` and ``FLOORS`` rows.
PENDING_CUSTOM_PAGES: set[str] = set()

# Shipped custom Platform pages: their own page, not an ``NV_PLAT_PAGES`` entry.
CUSTOM_PAGES: set[str] = {"web", "templates"}

# The Platform views, one per id of the shell's grammar that is not pending.
PLATFORM_FORMS: dict[str, list[Form]] = {
    "providers": [_register()],
    "profiles": [Form("+ Aggregate", MODAL)],
    "toolsets": [Form("+ Toolset", MODAL)],
    "tools": [],
    "collections": [Form("+ Collection", MODAL)],
    "agents": [Form("+ Agent", MODAL)],
    "graphs": [Form("+ Graph", MODAL)],
    "templates": [Form("+ Template", MODAL)],  # "+ Template" opens the template overlay.
    "triggers": [Form("+ Trigger", MODAL)],
    "channels": [Form("+ Channel", MODAL)],
    "approvals": [Form("+ Policy", MODAL)],
    "secrets": [Form("+ Secret", MODAL)],  # A write-only value, never pre-filled.
    "web": [Form("+ Fetcher", MODAL)],  # "+ Fetcher" opens Register locked to Web Fetch.
}

# The System views, one per id of the shell's grammar, and the create forms three of them open.
SYSTEM_VIEWS: list[str] = ["dashboard", "users", "apikeys", "sso", "mcp", "internal", "activity", "selfrepair", "profile"]

SYSTEM_FORMS: dict[str, list[Form]] = {
    "users": [Form("Create user", MODAL)],
    "apikeys": [Form("+ API key", MODAL)],
    "sso": [Form("Add provider", MODAL)],
    "profile": [Form("+ API key", MODAL)],           # the Profile page embeds the personal token page
}

NO_FORM: dict[str, str] = {
    "overlay-page approvals": "its policies are created on the Platform view (platform-view approvals, + Policy)",
    "platform-view tools": "the tool catalogue is read-only",
    "system-view dashboard": "the dashboard shows the install's state; nothing is created from it",
    "system-view mcp": "the MCP page lists the install's MCP servers and their tools; nothing is created from it",
    "system-view internal": "its Configure form is swept through the overlay-page of the internal collections",
    "system-view activity": "the activity feed is read only",
    "system-view selfrepair": "the preference saves on change and the Revert asks in a confirm dialog; nothing is created from it",
}

PHONE_TABS = ["Inbox", "Spaces", "Files", "More"]
OVERLAYS = ["new-session", "new-workspace", "activity"]


def overlay_ready(name: str) -> list[str]:
    """What shows once an overlay has drawn: a panel's body, or for new-workspace its template list or empty state."""
    root = f'[data-testid="nv-overlay:{name}"]'
    if name == "new-workspace":
        return [f'{root} [data-testid="nv-nw-template"], {root} [data-testid="nv-nw-empty"]']
    return [f'{root} [data-testid="nv-overlay-body"]']


def form_surface(kind: str, page: str, button: str) -> str:
    return f"{kind} {page} / {button}"


def overlay_title_selector(title: str) -> str:
    return f'[data-testid="nv-overlay-title"]:text-is("{title}")'


def ready_selectors(kind: str, name: str) -> list[str]:
    """Selectors visible before a look: the page's own, and proof it has loaded. ``phone`` takes a tab label."""
    if kind == "platform-view":
        page = f'[data-testid="nv-plat-page:{name}"]'
        if name == "providers":
            return [page, '[data-testid="provider-body-all"]', _providers_loaded("all")]
        return [page, '[data-testid="nv-plat-empty"], [data-testid^="pk-card:"]']
    if kind == "system-view":
        return [f'[data-testid="nv-sys-page:{name}"]']
    if kind == "overlay-page":
        markers = [overlay_title_selector(LEGACY_TITLES[name])]
        if LEGACY_TITLES[name] == "Providers":
            key = _provider_class(name)
            markers.append(f'[data-testid="provider-body-{key}"]')
            if key not in PANEL_CLASSES:
                markers.append(_providers_loaded(key))
        return markers
    if kind == "phone":
        return [f'[data-testid="nv-mobile-panel:{name.lower()}"]']
    raise KeyError(kind)


def _providers_loaded(key: str) -> str:
    """A provider class has loaded when it shows a card or says it has none."""
    return f'[data-testid="pc-empty:{key}"], [data-testid="provider-body-{key}"] [data-testid^="pk-card:"]'


def _provider_class(route: str) -> str:
    """The provider class of an overlay route: ``providers/llm`` -> ``llm``, ``ssp`` -> ``ssp``."""
    if route == "ssp":
        return "ssp"
    if route.endswith("/providers"):
        return route.split("/")[0].rstrip("s")
    return route.split("/")[1]


def expected_surfaces(builder_steps: int) -> list[str]:
    """Every surface a complete sweep records, in order; ``builder_steps`` counts the seeded graph's outline rows."""
    names = ["studio", "session document"]
    names += [f"overlay {name}" for name in OVERLAYS]
    for route, forms in LEGACY_FORMS.items():
        names.append(f"overlay-page {route}")
        names += [form_surface("overlay-page", route, form.button) for form in forms]
    for nav, forms in PLATFORM_FORMS.items():
        names.append(f"platform-view {nav}")
        names += [form_surface("platform-view", nav, form.button) for form in forms]
    for nav in SYSTEM_VIEWS:
        names.append(f"system-view {nav}")
        names += [form_surface("system-view", nav, form.button) for form in SYSTEM_FORMS.get(nav, [])]
    names += ["graph builder"] + [f"graph builder / step {i + 1}" for i in range(builder_steps)] + ["graph builder / JSON import", "graph builder / palette"]
    names += [f"phone / {tab}" for tab in PHONE_TABS]
    return names


# Fewest body controls per surface, from a fresh install's counts; fewer means it did not draw.
FLOORS: dict[str, int] = {
    "studio": 8,
    "session document": 12,
    "overlay new-session": 2,
    "overlay new-workspace": 1,
    "overlay activity": 4,
    "overlay-page agents": 2,
    "overlay-page agents / New agent": 14,
    "overlay-page graphs": 2,
    "overlay-page graphs / New graph": 2,
    "overlay-page triggers": 1,
    "overlay-page triggers / Create trigger": 1,
    "overlay-page toolsets": 2,
    "overlay-page toolsets / New toolset": 2,
    "overlay-page approvals": 0,  # fresh install: an empty state with no control
    "overlay-page workspaces/providers": 2,
    "overlay-page workspaces/providers / + Register": 3,
    "overlay-page channels": 1,
    "overlay-page channels / New channel": 2,
    "overlay-page channels/rules": 2,
    "overlay-page channels/rules / New rule": 6,
    "overlay-page channels/providers": 2,
    "overlay-page channels/providers / + Register": 4,
    "overlay-page knowledge/collections": 1,
    "overlay-page knowledge/collections / New collection": 2,
    "overlay-page subsystems/internal-collections": 1,
    "overlay-page subsystems/internal-collections / Configure": 2,
    "overlay-page providers/llm": 4,
    "overlay-page providers/llm / + Register": 5,
    "overlay-page providers/agent_runtime": 0,  # fresh install: an empty card grid
    "overlay-page providers/agent_runtime / + Register": 4,  # estimate: type, binary path, max_concurrency, Public
    "overlay-page providers/embedding": 0,  # empty card grid; the loaded empty state proves the page
    "overlay-page providers/embedding / + Register": 5,
    "overlay-page providers/cross_encoder": 0,  # empty card grid; the loaded empty state proves the page
    "overlay-page providers/cross_encoder / + Register": 4,
    "overlay-page providers/stt": 1,
    "overlay-page providers/stt / + Register": 5,
    "overlay-page providers/tts": 2,
    "overlay-page providers/tts / + Register": 5,
    "overlay-page providers/web_search": 1,  # the built-in DuckDuckGo card's Open
    "overlay-page providers/web_search / + Register": 2,
    "overlay-page providers/artifact_storage": 1,
    "overlay-page providers/artifact_storage / + Register": 2,
    "overlay-page ssp": 1,
    "overlay-page ssp / + Register": 4,
    "platform-view providers": 6,
    "platform-view providers / + Register": 5,
    "platform-view profiles": 1,  # fresh install: "Open Providers › LLM"
    "platform-view profiles / + Aggregate": 2,
    "platform-view toolsets": 1,
    "platform-view toolsets / + Toolset": 2,
    "platform-view tools": 1,
    "platform-view collections": 0,  # fresh install: no control; loading is the check
    "platform-view collections / + Collection": 2,
    "platform-view agents": 3,
    "platform-view agents / + Agent": 14,
    "platform-view graphs": 1,
    "platform-view graphs / + Graph": 2,
    "platform-view templates": 1,  # estimate: the reserved local-default card's Open
    "platform-view templates / + Template": 3,  # estimate: selector, id, description, files, env, commands, Advanced
    "platform-view triggers": 1,
    "platform-view triggers / + Trigger": 1,
    "platform-view channels": 1,
    "platform-view channels / + Channel": 2,
    "platform-view approvals": 5,
    "platform-view approvals / + Policy": 8,
    "platform-view secrets": 1,  # fresh install: "+ Secret"
    "platform-view secrets / + Secret": 3,  # name, description, value; footer buttons are chrome
    "platform-view web": 4,  # estimate: half the eight a fresh install draws (two Mode switches,
                                                        # two selects, Providers, Open); the rest is header chrome.
    "platform-view web / + Fetcher": 2,  # estimate: as the Web Search register form (Id, Type, API key)
    "system-view dashboard": 1,
    "system-view users": 1,
    "system-view users / Create user": 3,
    "system-view apikeys": 1,
    "system-view sso": 2,
    "system-view sso / Add provider": 3,
    "system-view mcp": 10,
    "system-view internal": 1,
    "system-view activity": 4,
    "system-view selfrepair": 1,
    "system-view profile": 3,
    "system-view apikeys / + API key": 1,
    "system-view profile / + API key": 1,
    "graph builder": 3,
    "graph builder / step 1": 5,
    "graph builder / step 2": 13,
    "graph builder / step 3": 5,
    "graph builder / step 4": 5,
    "graph builder / step 5": 10,
    "graph builder / step 6": 4,
    "graph builder / step 7": 5,
    "graph builder / JSON import": 1,
    "graph builder / palette": 5,
    "phone / Inbox": 1,
    "phone / Spaces": 2,
    "phone / Files": 1,
    "phone / More": 8,
}
