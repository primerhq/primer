"""The standing a11y sweep visits every page the shell has, every form says how it opens, and every surface says how it knows it got there (console review C-003, review of #668).

``tests/ui_e2e/_a11y_surfaces.py`` is the list of what ``tests/ui_e2e/test_console_controls_have_names_sweep.py`` opens. A browser run can only find unnamed controls on a page it opens, so the list is
held here to the console's own: a Platform or System view added to ``ui/foundation/shell-url.js`` without a row fails this file, a row for a view that no longer exists fails it, every page
with no create form says why in ``NO_FORM``, and every Platform create button the console draws has a form entry (the old sweep opened only the legacy overlays and 9 of 24 create forms, never the
views the Platform nav opens, clicked a dropdown toggle where it meant to open the provider form, and passed on a page that was only its own chrome).
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.ui_e2e import _a11y_surfaces as surfaces
from tests.ui_e2e._shell_helpers import overlay_target

ROOT = Path(__file__).resolve().parents[2]
SHELL_URL = (ROOT / "ui" / "foundation" / "shell-url.js").read_text(encoding="utf-8")
PLATFORM_JSX = (ROOT / "ui" / "components" / "console" / "nv-platform.jsx").read_text(encoding="utf-8")
KIT_JSX = (ROOT / "ui" / "components" / "shared" / "platform-kit.jsx").read_text(encoding="utf-8")
SYSTEM_JSX = (ROOT / "ui" / "components" / "console" / "nv-system.jsx").read_text(encoding="utf-8")
OVERLAYS_JSX = (ROOT / "ui" / "components" / "console" / "nv-overlays.jsx").read_text(encoding="utf-8")
MOBILE_JSX = (ROOT / "ui" / "components" / "console" / "nv-mobile-shell.jsx").read_text(encoding="utf-8")
CATALOG_JSX = (ROOT / "ui" / "components" / "provider-catalog.jsx").read_text(encoding="utf-8")
COMMON_JSX = (ROOT / "ui" / "components" / "providers" / "register-common.jsx").read_text(encoding="utf-8")


def _grammar(name: str, source: str | None = None) -> list[str]:
    text = SHELL_URL if source is None else source
    block = re.search(rf"\b{name}:\s*\[([^\]]*)\]", text[text.index("var SH_VIEWS"):])
    assert block, f"SH_VIEWS.{name} not found in shell-url.js"
    return re.findall(r'"([^"]+)"', block.group(1))


def _plat_pages() -> dict[str, str]:
    """``NV_PLAT_PAGES``: the source of each page's entry, by id."""
    body = PLATFORM_JSX[PLATFORM_JSX.index("var NV_PLAT_PAGES = {"):]
    body = body[: body.index("\n};")]
    keys = list(re.finditer(r"^  (\w+): \{$", body, re.M))
    assert keys, "NV_PLAT_PAGES has no entries"
    return {m.group(1): body[m.end(): keys[i + 1].start() if i + 1 < len(keys) else len(body)] for i, m in enumerate(keys)}


def _custom_pages() -> dict[str, str]:
    """``NV_PLAT_CUSTOM_PAGES``: the component each custom nav id is drawn by."""
    block = re.search(r"var NV_PLAT_CUSTOM_PAGES = \{([^}]*)\};", PLATFORM_JSX)
    assert block, "NV_PLAT_CUSTOM_PAGES not found in nv-platform.jsx"
    return dict(re.findall(r'(\w+): "(\w+)"', block.group(1)))


def _titles(name: str) -> dict[str, str]:
    block = re.search(rf"var {name} = \{{(.*?)\n\}};", OVERLAYS_JSX, re.S)
    assert block, f"{name} not found in nv-overlays.jsx"
    return {key.strip('"'): value for key, value in re.findall(r'^\s*("?[\w:-]+"?):\s*"([^"]+)"', block.group(1), re.M)}


def test_the_grammar_is_read_as_the_shell_defines_it() -> None:
    assert "providers" in _grammar("platform") and "dashboard" in _grammar("system")


def test_the_grammar_reads_any_quoted_id_not_only_lowercase_words() -> None:
    """N4: the function the tables are held by, on a source of its own (the old test ran a copy of its regex)."""
    source = 'var SH_VIEWS = { platform: ["x-y", "Z9", "model_profile"], system: ["dashboard"] };'
    assert _grammar("platform", source) == ["x-y", "Z9", "model_profile"]
    assert _grammar("system", source) == ["dashboard"]


def test_every_platform_view_of_the_shell_is_swept_and_none_that_does_not_exist() -> None:
    """A custom page whose component is not shipped has no nav row to open (seam I-2), so it waits in ``PENDING_CUSTOM_PAGES`` until the plan that ships it adds its rows (Plans 04 and 08)."""
    assert sorted(surfaces.PLATFORM_FORMS) == sorted(set(_grammar("platform")) - surfaces.PENDING_CUSTOM_PAGES)
    assert surfaces.PENDING_CUSTOM_PAGES <= set(_grammar("platform")), "a pending page that the grammar does not admit"
    assert not surfaces.PENDING_CUSTOM_PAGES & set(surfaces.PLATFORM_FORMS), "a page is either pending or swept"


def test_the_retired_views_are_no_longer_swept() -> None:
    """Workspaces left the Platform view and Setup left the grammar (Platform revamp Plan 01 Task 7): a sweep that visited them by address would land on the studio and the dashboard."""
    assert "workspaces" not in surfaces.PLATFORM_FORMS and "setup" not in surfaces.SYSTEM_VIEWS
    # (Workspace templates was pending until Plan 08 shipped its page; it is swept now: test_the_workspace_templates_page_is_swept_through_its_plus_template.)
    assert not [name for name in surfaces.FLOORS if name.startswith(("platform-view workspaces", "system-view setup"))]
    # Plan 08 Task 15 removed the old template list: its bare address (overlay=workspaces:templates) is a moved notice with no list or form to sweep.
    assert "workspaces/templates" not in surfaces.LEGACY_FORMS and "workspaces/templates" not in surfaces.LEGACY_TITLES
    assert not [name for name in surfaces.FLOORS if name.startswith("overlay-page workspaces/templates")]
    assert "system-view setup" not in surfaces.NO_FORM


def test_every_system_view_of_the_shell_is_swept() -> None:
    assert sorted(surfaces.SYSTEM_VIEWS) == sorted(_grammar("system"))
    assert sorted(surfaces.SYSTEM_FORMS) == sorted(set(surfaces.SYSTEM_FORMS) & set(surfaces.SYSTEM_VIEWS)), "a form entry for a view that does not exist"


def test_a_page_with_no_form_says_why() -> None:
    no_form = {f"overlay-page {name}" for name, forms in surfaces.LEGACY_FORMS.items() if not forms}
    no_form |= {f"platform-view {name}" for name, forms in surfaces.PLATFORM_FORMS.items() if not forms}
    no_form |= {f"system-view {name}" for name in surfaces.SYSTEM_VIEWS if not surfaces.SYSTEM_FORMS.get(name)}
    assert no_form == set(surfaces.NO_FORM), (sorted(no_form), sorted(surfaces.NO_FORM))
    for name, why in surfaces.NO_FORM.items():
        assert len(why.split()) >= 4, f"{name}: say why it has no create form"


def test_the_system_views_that_open_a_create_form_are_swept_through_it() -> None:
    """The reviewer's list (B2'): Create user, + API key (API keys), Add provider (SSO) and, through the embedded token page, + API key."""
    assert surfaces.SYSTEM_FORMS == {
        "users": [surfaces.Form("Create user", surfaces.MODAL)],
        "apikeys": [surfaces.Form("+ API key", surfaces.MODAL)],
        "sso": [surfaces.Form("Add provider", surfaces.MODAL)],
        "profile": [surfaces.Form("+ API key", surfaces.MODAL)],
    }
    for view, button in (("users", "Create user"), ("apikeys", "+ API key"), ("sso", "Add provider"), ("profile", "+ API key")):
        page = {"users": "admin_users.jsx", "apikeys": "api_tokens.jsx", "sso": "sso_admin.jsx", "profile": "api_tokens.jsx"}[view]
        assert button in (ROOT / "ui" / "components" / page).read_text(encoding="utf-8"), (view, button)


def test_a_form_is_never_rooted_at_its_page_so_the_sweep_cannot_record_the_page_as_the_form() -> None:
    """B1': the provider entries named the overlay as their root, which was already on screen when the button was pressed, so the sweep recorded an open menu and never the form."""
    for table in (surfaces.LEGACY_FORMS, surfaces.PLATFORM_FORMS, surfaces.SYSTEM_FORMS):
        for page, forms in table.items():
            for form in forms:
                assert form.button.strip() and form.root.strip(), (page, form)
                assert form.root not in surfaces.PAGE_ROOTS, f"{page} / {form.button}: the form's root is the page's own root, present before the click"
                assert form.root in surfaces.FORM_ROOTS, (page, form.root)


def test_a_provider_form_opens_directly_in_the_register_overlay() -> None:
    """The page chooses the provider type before '+ Register' opens the overlay."""
    assert 'testid: "pc-register-open"' in CATALOG_JSX or 'data-testid="pc-register-open"' in CATALOG_JSX
    assert 'testid: "pc-register-type"' in (ROOT / "ui" / "components" / "providers" / "register-overlay.jsx").read_text(encoding="utf-8")
    registers = [(route, form) for route, forms in surfaces.LEGACY_FORMS.items() for form in forms if form.button == "+ Register"]
    registers += [(nav, form) for nav, forms in surfaces.PLATFORM_FORMS.items() for form in forms if form.button == "+ Register"]
    assert len(registers) == 12, [route for route, _ in registers]   # eleven provider type pages and the Platform page
    for route, form in registers:
        assert form.root == surfaces.MODAL, (route, form)
        assert form.then is None, (route, form)
    for table in (surfaces.LEGACY_FORMS, surfaces.PLATFORM_FORMS, surfaces.SYSTEM_FORMS):
        for page, forms in table.items():
            for form in forms:
                assert form.then is None or form.button == "+ Register", (page, form)


def test_the_artifact_storage_page_is_swept_through_its_register_overlay_and_no_page_is_excused() -> None:
    """Round 6 of #668: GET /v1/artifact_storage_providers/_types is served since #706 (ticket 01a1214c)."""
    assert not hasattr(surfaces, "DEAD_REGISTER_MENUS") and not hasattr(surfaces, "DEAD_MENU_TEXT"), "nothing is excused from its register overlay"
    assert surfaces.LEGACY_FORMS["providers/artifact_storage"] == [surfaces.Form("+ Register", surfaces.MODAL)]
    assert "overlay-page providers/artifact_storage" not in surfaces.NO_FORM
    assert "overlay-page providers/artifact_storage / + Register" in surfaces.expected_surfaces(7)
    # 100, then the Web page and its "+ Fetcher" form (Plan 04), the Workspace templates page and its "+ Template" form (Plan 08), less the Workspaces
    # page and its "New workspace" form, which Plan 08 Task 14 removed (the dialog is swept as the new-workspace overlay), less the old template list
    # and its "New template" form, which Task 15 removed (the templates are swept on their Platform page), and less the Services page and its
    # "New service" / "+ Service" forms plus the five harness surfaces, which the services and harness feature removals deleted (the pages are gone from the shell),
    # plus the secrets page and its "+ Secret" form (task 1.3)
    assert len(surfaces.expected_surfaces(7)) == 96


def test_every_platform_create_button_the_console_draws_has_a_form_entry() -> None:
    """N4: the buttons come from NV_PLAT_PAGES (``createLabel`` and ``extraNav``), not from this table's memory of them."""
    pages = _plat_pages()
    assert set(pages) | {"providers"} | surfaces.CUSTOM_PAGES == set(surfaces.PLATFORM_FORMS), "NV_PLAT_PAGES, the shipped custom pages and the table list different pages"
    for nav, source in pages.items():
        buttons = [form.button for form in surfaces.PLATFORM_FORMS[nav]]
        create = re.search(r'createLabel: "([^"]+)"', source)
        if create:
            assert create.group(1) in buttons, f"{nav}: the console draws {create.group(1)!r}"
        extra = re.search(r'extraNav: \{\s*label: "([^"]+)",\s*run: function \(con(?:, setModal)?\) \{ ?([^}]*)', source)
        if extra:
            opens_form = "setModal(" in extra.group(2)
            assert (extra.group(1) in buttons) == opens_form, f"{nav}: {extra.group(1)!r} {'opens a form' if opens_form else 'opens an overlay'}"
        if not create and not extra:
            assert not buttons, f"{nav}: the console draws no create button"
            assert f"platform-view {nav}" in surfaces.NO_FORM
    assert [form.button for form in surfaces.PLATFORM_FORMS["providers"]] == ["+ Register"]


def test_a_shipped_custom_page_is_swept_and_draws_what_the_sweep_waits_for() -> None:
    """Plan 04 shipped the Web page (``window.WEB_SettingsPage``), so ``web`` left ``PENDING_CUSTOM_PAGES``: the sweep opens ``view=platform:web``, waits for the custom page's frame and a
    kit card (the built-in ``local`` fetcher is always listed), and presses "+ Fetcher", the page header's action that opens the Register overlay."""
    assert surfaces.CUSTOM_PAGES == {"web", "templates"} and not surfaces.CUSTOM_PAGES & surfaces.PENDING_CUSTOM_PAGES
    assert set(_custom_pages()) == surfaces.CUSTOM_PAGES | surfaces.PENDING_CUSTOM_PAGES, "every custom page of the sidebar is either swept or pending"
    web = (ROOT / "ui" / "components" / "web-settings.jsx").read_text(encoding="utf-8")
    assert "window.WEB_SettingsPage = WEB_SettingsPage;" in web
    assert surfaces.PLATFORM_FORMS["web"] == [surfaces.Form("+ Fetcher", surfaces.MODAL)]
    assert 'label: "+ Fetcher"' in web and "<PK_PageHeader" in web and "<PK_Card" in web
    assert 'data-testid={"nv-plat-page:" + props.nav}' in PLATFORM_JSX, "the frame a custom page is mounted in"
    assert surfaces.ready_selectors("platform-view", "web") == ['[data-testid="nv-plat-page:web"]', '[data-testid="nv-plat-empty"], [data-testid^="pk-card:"]']
    assert {"platform-view web", "platform-view web / + Fetcher"} <= set(surfaces.FLOORS)


def test_the_workspace_templates_page_is_swept_through_its_plus_template() -> None:
    """Plan 08 shipped the Workspace templates page (``window.WT_TemplatesPage``): the sweep opens ``view=platform:templates``, waits for the frame and a kit card (the built-in
    ``local-default`` template is always listed) and presses "+ Template", the page header's action that opens the template overlay (a kit Modal)."""
    assert _custom_pages()["templates"] == "WT_TemplatesPage"
    templates = (ROOT / "ui" / "components" / "workspaces" / "templates.jsx").read_text(encoding="utf-8")
    assert "window.WT_TemplatesPage = WT_TemplatesPage;" in templates
    assert 'label: "+ Template"' in templates and "<PK_PageHeader" in templates and "<PK_Card" in templates
    assert surfaces.PLATFORM_FORMS["templates"] == [surfaces.Form("+ Template", surfaces.MODAL)]
    assert surfaces.ready_selectors("platform-view", "templates") == ['[data-testid="nv-plat-page:templates"]', '[data-testid="nv-plat-empty"], [data-testid^="pk-card:"]']
    assert {"platform-view templates", "platform-view templates / + Template"} <= set(surfaces.FLOORS)


def test_the_legacy_routes_are_the_ones_the_shell_helper_opens() -> None:
    for route in surfaces.LEGACY_FORMS:
        assert overlay_target(route), route


def test_the_overlay_grammar_is_swept_section_by_section() -> None:
    """N5: every provider class with a Providers entry is an overlay section."""
    class_source = COMMON_JSX[COMMON_JSX.index("const PC_CLASSES"):COMMON_JSX.index("function PC_classByKey")]
    classes = re.findall(r'\{ key: "(\w+)",[^}]*\bnav: true\b', class_source, re.S)
    assert len(classes) == 11, classes
    swept = {overlay_target(route) for route in surfaces.LEGACY_FORMS}
    for key in classes:
        assert f"providers:{key}" in swept, f"the provider class {key!r} is not swept"
    assert {"providers:ssp"} <= swept
    assert "providers:web_fetch" not in swept


def test_every_legacy_page_names_the_title_the_console_gives_its_overlay() -> None:
    """The overlay's title is section specific ("Channel rules", "Health"): it is what tells 'channels:rules' from 'channels' when both sit under the same overlay testid."""
    titles, sections = _titles("NV_OVERLAY_TITLES"), _titles("NV_OVERLAY_SECTION_TITLES")
    assert sorted(surfaces.LEGACY_TITLES) == sorted(surfaces.LEGACY_FORMS)
    for route, title in surfaces.LEGACY_TITLES.items():
        name, _, rest = overlay_target(route).partition(":")
        section = rest.split(":")[0]
        assert title == sections.get(f"{name}:{section}") or (title == titles[name] and f"{name}:{section}" not in sections), (route, title)


def test_every_provider_route_waits_for_the_body_of_its_own_class() -> None:
    assert 'data-testid={`provider-body-${classKey}`}' in CATALOG_JSX
    for route in surfaces.LEGACY_FORMS:
        name, _, rest = overlay_target(route).partition(":")
        markers = surfaces.ready_selectors("overlay-page", route)
        if name == "providers":
            assert f'[data-testid="provider-body-{rest.split(":")[0]}"]' in markers, route
        assert f'[data-testid="nv-overlay-title"]:text-is("{surfaces.LEGACY_TITLES[route]}")' in markers, route


def test_a_platform_view_waits_for_its_own_page_and_for_its_list_to_load() -> None:
    assert '"nv-plat-page:" + nav' in PLATFORM_JSX and 'data-testid="nv-plat-page:providers"' in PLATFORM_JSX
    # a card is the platform kit's since Platform revamp Plan 01 Task 10: pk-card:<id>
    assert 'data-testid="nv-plat-empty"' in PLATFORM_JSX and 'data-testid={"pk-card:" + id}' in KIT_JSX
    for nav in surfaces.PLATFORM_FORMS:
        markers = surfaces.ready_selectors("platform-view", nav)
        assert markers[0] == f'[data-testid="nv-plat-page:{nav}"]', nav
        assert len(markers) == (3 if nav == "providers" else 2), f"{nav}: the page, and the proof that its list or body has loaded"
    assert surfaces.ready_selectors("platform-view", "providers")[1:] == ['[data-testid="provider-body-all"]', '[data-testid="pc-empty:all"], [data-testid="provider-body-all"] [data-testid^="pk-card:"]']
    assert surfaces.ready_selectors("platform-view", "agents")[1] == '[data-testid="nv-plat-empty"], [data-testid^="pk-card:"]'


def test_a_provider_route_waits_for_its_class_to_have_loaded_its_instances_or_said_it_has_none() -> None:
    """B2'': ``provider-body-<class>`` is drawn unconditionally (with "No providers match" while the list loads); a loaded crud class shows a card or its empty state. A panel class mounts its own page."""
    assert 'data-testid={`pc-empty:${classKey}`}' in CATALOG_JSX and 'PK_Card' in CATALOG_JSX
    panel = {key for key in re.findall(r'\{ key: "(\w+)", label: [^}]*form: "panel"', COMMON_JSX[COMMON_JSX.index("const PC_CLASSES"):COMMON_JSX.index("function PC_classByKey")])}
    assert panel == {"ssp", "workspace", "channel"}
    assert surfaces.PANEL_CLASSES == panel
    for route in surfaces.LEGACY_FORMS:
        if surfaces.LEGACY_TITLES[route] != "Providers":
            continue
        key = surfaces._provider_class(route)
        markers = surfaces.ready_selectors("overlay-page", route)
        loaded = f'[data-testid="pc-empty:{key}"], [data-testid="provider-body-{key}"] [data-testid^="pk-card:"]'
        assert (loaded in markers) == (key not in panel), (route, markers)


def test_a_system_view_waits_for_its_own_page_not_the_first_nav_row_it_falls_back_to() -> None:
    assert 'data-testid={"nv-sys-page:" + nav}' in SYSTEM_JSX and "  return navs[0];" in SYSTEM_JSX, "NV_System falls back to the first nav row (NV_sysNavFor)"
    for nav in surfaces.SYSTEM_VIEWS:
        assert surfaces.ready_selectors("system-view", nav) == [f'[data-testid="nv-sys-page:{nav}"]']


def test_a_phone_tab_waits_for_its_own_panel() -> None:
    for tab in surfaces.PHONE_TABS:
        assert f'data-testid="nv-mobile-panel:{tab.lower()}"' in MOBILE_JSX, tab
        assert surfaces.ready_selectors("phone", tab) == [f'[data-testid="nv-mobile-panel:{tab.lower()}"]']


def test_the_expected_visit_list_has_no_duplicates_and_covers_each_kind_of_surface() -> None:
    names = surfaces.expected_surfaces(7)
    assert len(names) == len(set(names)), "a surface is recorded under one name"
    kinds = {n.split(" ")[0] for n in names}
    assert {"studio", "session", "overlay", "overlay-page", "platform-view", "system-view", "graph", "phone"} <= kinds
    assert sum(n.startswith("graph builder / step ") for n in names) == 7
    assert names[:2] == ["studio", "session document"]


def test_every_form_is_in_the_visit_list_under_its_button() -> None:
    names = set(surfaces.expected_surfaces(1))
    for kind, table in (("overlay-page", surfaces.LEGACY_FORMS), ("platform-view", surfaces.PLATFORM_FORMS), ("system-view", surfaces.SYSTEM_FORMS)):
        for page, forms in table.items():
            for form in forms:
                assert surfaces.form_surface(kind, page, form.button) in names


def test_every_surface_has_a_floor_on_its_body_and_none_that_is_not_visited() -> None:
    """B3': the floor counts the controls of the BODY (the chrome of the overlay, the modal, the phone and the builder is not counted), per surface."""
    assert sorted(surfaces.FLOORS) == sorted(surfaces.expected_surfaces(7))
    for name, floor in surfaces.FLOORS.items():
        assert isinstance(floor, int) and floor >= 0, (name, floor)
    for modal in (n for n in surfaces.FLOORS if " / " in n and n.split(" ")[0] in {"overlay-page", "platform-view", "system-view"}):
        assert surfaces.FLOORS[modal] >= 1, f"{modal}: a form with no control in its body is the form that failed to draw"
    for bar in ('.modal-h', '.modal-f', '.nv-overlay-head', '.pk-header', '[role="tablist"]', '[data-testid="gb-topbar"]'):
        assert bar in surfaces.CHROME, bar
    assert '.nv-plat-head' not in surfaces.CHROME, "the Platform page's header is the kit's (.pk-header)"


def test_the_phone_has_its_four_tabs() -> None:
    assert surfaces.PHONE_TABS == ["Inbox", "Spaces", "Files", "More"]


def test_each_studio_overlay_waits_for_what_it_draws() -> None:
    """The new-workspace dialog is a kit form overlay since Plan 08 Task 13: it has no panel body (``nv-overlay-body``), so the sweep waits for its template
    dropdown (or, on an install with no template, its empty state); the other overlays are panels and wait for their body."""
    assert 'data-testid="nv-overlay-body"' in OVERLAYS_JSX
    assert 'testid: "nv-nw-template"' in OVERLAYS_JSX and 'data-testid="nv-nw-empty"' in OVERLAYS_JSX
    assert 'testid="nv-overlay:new-workspace"' in OVERLAYS_JSX
    for name in surfaces.OVERLAYS:
        root = f'[data-testid="nv-overlay:{name}"]'
        markers = surfaces.overlay_ready(name)
        assert markers and all(m.startswith(root) for m in markers), (name, markers)
    assert surfaces.overlay_ready("new-workspace") == [
        '[data-testid="nv-overlay:new-workspace"] [data-testid="nv-nw-template"], [data-testid="nv-overlay:new-workspace"] [data-testid="nv-nw-empty"]'
    ]
    assert surfaces.overlay_ready("activity") == ['[data-testid="nv-overlay:activity"] [data-testid="nv-overlay-body"]']
