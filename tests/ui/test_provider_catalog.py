"""The unified provider catalog is one standalone-mountable surface.

S4 section 6 plus amendments M11b (rail gains Web Fetch and Artifact
Storage) and M11d (props-only mount contract). Static source checks, the
same technique as tests/ui/test_capabilities_ui.py.
"""

from __future__ import annotations

import re
from pathlib import Path

UI = Path(__file__).resolve().parents[2] / "ui"


def _read(rel: str) -> str:
    return (UI / rel).read_text(encoding="utf-8")


def test_the_catalog_file_is_registered_in_index_html() -> None:
    assert 'src="components/provider-catalog.jsx"' in _read("index.html")


def test_the_catalog_exports_itself_on_window() -> None:
    src = _read("components/provider-catalog.jsx")
    assert "window.ProviderCatalog = ProviderCatalog;" in src
    assert "window.PROVIDER_CLASSES = PROVIDER_CLASSES;" in src


def test_every_spec_class_is_on_the_rail() -> None:
    src = _read("components/providers/register-common.jsx")
    for label in (
        "LLM",
        "Agent runtimes",
        "Embedding",
        "TTS",
        "ASR",
        "Semantic Search Storage",
        "Cross Encoding",
        "Workspace",
        "Web Search",
        "Web Fetch",
        "Channels",
        "Artifact Store",
    ):
        assert f'label: "{label}"' in src, f"provider classes missing {label}"


def test_each_crud_class_names_its_plural_path() -> None:
    src = _read("components/providers/register-common.jsx")
    for plural in (
        "llm_providers",
        "embedding_providers",
        "cross_encoder_providers",
        "stt_providers",
        "tts_providers",
        "web_search_providers",
        "web_fetch_providers",
        "artifact_storage_providers",
    ):
        assert f'plural: "{plural}"' in src, f"no plural wired for {plural}"


def test_the_catalog_filters_each_class_rows_with_class_accepts() -> None:
    """The LLM class and the agent runtimes class read one plural (/llm_providers): the catalog must filter each class's fetched rows with
    PC_classAccepts, or a claude_code row would draw under both classes."""
    src = _read("components/provider-catalog.jsx")
    assert "window.PC_classAccepts(c, row)" in src, "the fetched rows of every class are filtered with PC_classAccepts"


def test_profile_carrying_classes_drive_the_card_facts_and_badges() -> None:
    """The card's probe status, profile count, grant badge and the /model_profiles fetch follow the class's own ``profiles`` property (the claude_code plan,
    task 8 fix round 1): the agent runtimes class gets the same facts as the LLM class instead of a key === "llm" special case."""
    src = _read("components/provider-catalog.jsx")
    assert "if (klass.profiles && row.last_probe_at != null && !row.last_probe_ok)" in src, "the unreachable status is driven by the class's profiles property (the normal state says nothing, unslop task 3)"
    assert "if (klass.profiles) {" in src, "the card facts are driven by the class's profiles property"
    assert 'klass.key === "llm"' not in src, "no llm-keyed special case left in the card"
    assert "agent_runtime: 1" in src, "the agent runtimes class is grantable (its rows are granted like LLM rows)"
    assert "classesToFetch.some((c) => c.profiles)" in src, "the profile fetch follows the class, not the key"


def test_the_mount_contract_is_props_only() -> None:
    """M11d: {initialClass?, initialInstanceId?, onNavigate(ref)} and
    nothing else. S8 re-hosts this component as an overlay, so any
    dependence on the console chrome would have to be unpicked there."""
    src = _read("components/provider-catalog.jsx")
    signature = re.search(r"function ProviderCatalog\(\{([^}]*)\}\)", src, re.S)
    assert signature, "ProviderCatalog must destructure its props inline"
    props = {p.strip().split("=")[0].strip() for p in signature.group(1).split(",")}
    props.discard("")
    assert props == {"initialClass", "initialInstanceId", "onNavigate"}


def test_the_catalog_never_reaches_for_console_chrome() -> None:
    src = _read("components/provider-catalog.jsx")
    for forbidden in ("window.location", "useRouter", "ROUTES", "navigate("):
        assert forbidden not in src, (
            f"{forbidden} in provider-catalog.jsx breaks the standalone mount "
            "contract; route through onNavigate instead"
        )


def test_navigation_goes_through_the_onNavigate_callback() -> None:
    src = _read("components/provider-catalog.jsx")
    assert "onNavigate" in src
    assert re.search(r"onNavigate\(\{\s*kind:", src), (
        "onNavigate must be handed a structured ref, not a URL string"
    )


def test_the_console_mounts_the_catalog() -> None:
    """The overlay host is the console's only mount site."""
    assert "window.ProviderCatalog" in _read("components/console/nv-overlays.jsx")


def test_the_shell_can_address_the_catalog() -> None:
    """An overlay the URL cannot name is unreachable, so the catalog has
    to appear in the shell's overlay vocabulary as well as its host."""
    assert '"providers"' in _read("foundation/shell-url.js")
    assert "providers: {" in _read("components/console/nv-overlays.jsx")


def test_the_reused_class_panels_are_referenced_not_reimplemented() -> None:
    """The catalog opens window.SSPDetail, window.WorkspaceProviderDetail
    and window.ChannelProviderDetail for panel classes."""
    src = _read("components/provider-catalog.jsx")
    for component in (
        "window.SSPDetail",
        "window.WorkspaceProviderDetail",
        "window.ChannelProviderDetail",
    ):
        assert component in src


def test_every_panel_class_can_reach_its_own_detail_view() -> None:
    common = _read("components/providers/register-common.jsx")
    for key in ("ssp", "workspace", "channel"):
        block = common[common.index(f'key: "{key}"'):]
        block = block[:block.index("},")]
        assert "detail:" in block, f"the {key} class has no detail view"
    assert 'detailProp: "sspId"' in common, (
        "SSPDetail takes sspId, so the class has to say so"
    )
    assert 'detailProps[klass.detailProp || "providerId"]' in \
        _read("components/provider-catalog.jsx")


def test_creating_a_provider_refreshes_the_list_beside_the_form() -> None:
    """The overlay's onSaved triggers a refetch of the list."""
    src = _read("components/provider-catalog.jsx")
    assert "onSaved" in src
    assert "refetch()" in src


def test_the_catalog_follows_the_addressed_instance() -> None:
    """Regression: the vector-store detail never opened.

    initialInstanceId seeded local state once and was never looked at
    again. A page hosted inside the catalog that navigates on its own,
    which the vector-store list does to /ssp/<id>, therefore updated the
    url and the crumb while the catalog went on showing the list: its own
    state had not heard about it. The id slot is what says which instance
    is open, so the catalog has to follow it.
    """
    src = _read("components/provider-catalog.jsx")
    assert "setInstanceId(initialInstanceId || null);" in src
    assert "}, [initialInstanceId]);" in src, (
        "the effect has to depend on the prop it is following"
    )
    assert "}, [initialClass]);" in src, (
        "and the class, addressed the same way in the section slot"
    )
