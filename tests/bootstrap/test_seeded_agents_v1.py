"""The freezes: every seeded definition a build of main shipped, and the current one.

``primer.bootstrap.seeded_agents_v1`` holds verbatim copies of the
definitions earlier builds seeded. Migrations 11 and 15 upgrade a stored
row only while it still equals one of them, so no copy may drift: a
reworded description, a changed tool set or a new prompt line changes the
digest and fails this file.

The last test pins the CURRENT definitions (audit G7-10). The ensure pass
never overwrites a row, so a change to a seeded definition reaches fresh
installs only; an install seeded before it keeps the old one unless the
old one is frozen here and a migration moves it.
"""
from __future__ import annotations

from primer.bootstrap.primer_defaults import SEEDED_AGENT_FACTORIES
from primer.bootstrap.seeded_agents_v1 import (
    PREVIOUS_SHIPPED,
    SEEDED_AGENTS_AUGUST,
    SEEDED_AGENTS_V1,
    SEEDED_AGENTS_V2,
    SEEDED_AGENTS_V3,
    SEEDED_AGENTS_V4,
    SEEDED_AGENTS_V5,
    SEEDED_AGENTS_V6,
    SEEDED_AGENTS_V7,
    SEEDED_AGENTS_V8,
    SEEDED_AGENTS_V9,
    SEEDED_AGENTS_V10,
    SEEDED_AGENTS_V11,
    SEEDED_AGENTS_V12,
    SEEDED_AGENTS_V13,
    SEEDED_AGENTS_V14,
    SeededDefinition,
    definition_digest,
)

#: The sha256 of the definition the current factory builds (primer is the
#: operator's successor: the eight-part prompt of the 2026-12-11 rewrite
#: with the report-back delegation wording, the pasted-credential rule, the
#: conciseness paragraph, the plainly-and-briefly done report, the waits
#: bullet, the principles part and the acting-for-the-person part (the
#: working principles spec 4.1), the wiki pointers in the knowledge and
#: runbooks parts (spec 4.4) and the reuse-first workspaces and sessions
#: guidance, rendered for every Primer, prime or not (workspaces-as-pets
#: spec 3.3), the core kit plus the discovery,
#: workspaces messaging and file and web grants, soft compaction at 0.8,
#: one finish check and no round cap). The four retired specialists are no
#: longer seeded, so they are no longer current.
CURRENT_DIGESTS = {
    "primer": "a234b2d2df9a6083c0dc6b960a8f5a950df7866abeb39fde56b1e7f583f37aa7",
}

#: The v5 freeze (wiki-first W6; the operator's last shipped definition before
#: it became Primer: migration 38 renames its row and moves an unedited one to
#: the primer definition). The other four were unchanged in v5.
_V5_DIGESTS = {
    "operator": "998bbb44c05873236e514963130b7b98169f0a810a90768c8957ced70856183f",
    "builder": "a8d2e0b2d4e0665917c5d082aa28518a8115fa8b814d25859d1a9d18f072fca1",
    "planner": "40f5bf20f0a6cc4e815ff50b626f5b465312ca5fdfa075f69daf3dabdb04b10b",
    "explorer": "50f932123849c0e47f83139fe7c8aeebdb5b7038606ac5954b1e5f1068f6413e",
    "tool-runner": "a9359ccaf4c26092159337cf3383b4cb4124f5209dd89909f59b6db772ab6d8c",
}

#: The v6 freeze (spec 10.1): the primer's own first freeze, the definition the
#: build before this one shipped (the spec 5 definition without the
#: self-repair sentence). The other four were unchanged in this build, so
#: only primer is frozen.
_V6_DIGESTS = {
    "primer": "13dec020c229fc04dc9941ca7b353eec324cc7012feb7c6be41fe15183f5d388",
}

#: The v7 freeze (removal spec 5.4): the definitions the previous build
#: shipped. Primer holds the post-migration-41 definition (the v6 text with
#: the self-repair sentence, before the delegation rewording): migration 42
#: re-stamps an unedited row from the v6 or the v7 shape. The four
#: specialists were unchanged in that build, so their entries ride the v5
#: freeze.
_V7_DIGESTS = {
    "primer": "569908a5c664e2940317d76f86c808a40c4aaafe6e0ccd5cb64fcaa2b5df0861",
    "builder": "a8d2e0b2d4e0665917c5d082aa28518a8115fa8b814d25859d1a9d18f072fca1",
    "planner": "40f5bf20f0a6cc4e815ff50b626f5b465312ca5fdfa075f69daf3dabdb04b10b",
    "explorer": "50f932123849c0e47f83139fe7c8aeebdb5b7038606ac5954b1e5f1068f6413e",
    "tool-runner": "a9359ccaf4c26092159337cf3383b4cb4124f5209dd89909f59b6db772ab6d8c",
}

#: The v9 freeze (prompt rewrite spec 4.2): the definition the build before
#: this one shipped, the ten-part long-horizon definition with the
#: self-repair sentence (the digest main's CURRENT_DIGESTS carried before
#: the rewrite; migration 44's before half, together with the v6 to v8
#: shapes). The four specialists were retired, so only primer is frozen.
_V9_DIGESTS = {
    "primer": "b46e23da7cf08224a29983570e368522816bfcdb73327eb3fb6d127ef933b1b9",
}

#: The v10 freeze (report-back spec 3.4): the definition the build before this
#: one shipped, the six-part prompt as the rewrite shipped it (the digest
#: main's CURRENT_DIGESTS carried before the report-back change; migration 45's
#: before half, together with the v6 to the v9 shapes).
_V10_DIGESTS = {
    "primer": "ff11091d56d76b676a3fb86041e83f1fa56ba49e052f84479900111a4ab20284",
}

#: The v11 freeze: the definition the build before this one shipped, the
#: six-part prompt with the report-back delegation (the digest main's
#: CURRENT_DIGESTS carried before the concise change; migration 46's before
#: half, together with the v6 to the v10 shapes).
_V11_DIGESTS = {
    "primer": "6b1b44a30a6cd7c84bc46458e1e6b28ff6c7fca0fdabaf30e97c03249ba01c30",
}

#: The v12 freeze: the definition the build before migration 47 shipped, the
#: six-part prompt with the conciseness paragraph and the yielding-tools
#: bullet (the digest main's CURRENT_DIGESTS carried before the waits change;
#: migration 47's before half, together with the v6 to the v11 shapes).
_V12_DIGESTS = {
    "primer": "36879f79ff42428dc6a0c3af705ba765a4e8d0d74b8c6b4c5f6c674545a5e8ba",
}

#: The v13 freeze: the definition the build before migration 48 shipped, the
#: six-part waits definition with the waits bullet (the digest main's
#: CURRENT_DIGESTS carried before the principles change; migration 48's
#: before half, together with the v6 to the v12 shapes).
_V13_DIGESTS = {
    "primer": "8d4e81ea6feb3794fb3b87d6fa99be669cd7166bd5d5bc45b400c4ae83652cc2",
}

#: The v14 freeze: the definition the build before migration 49 shipped, the
#: eight-part principles definition with the old "name it after the task"
#: workspace guidance (the digest main's CURRENT_DIGESTS carried before the
#: kept-workspaces change; migration 49's before half, together with the v6
#: to the v13 shapes).
_V14_DIGESTS = {
    "primer": "c321be2a0204871ab50c0281d25cb80926427dd4e23e7990d3074d401e8a0890",
}

#: The v4 freeze (wiki-first M1's current shapes; migration 34 moves an
#: unedited row from here to v5).
_V4_DIGESTS = {
    "operator": "cc159f97a6d55488666189b366b063bccc28b0f1a1301fd47b64313cdd69975d",
    "builder": "b6fc3fe467e62801e6892ce55eab103532d70f7cfb18593cb5a070de8a4bdabf",
    "planner": "40f5bf20f0a6cc4e815ff50b626f5b465312ca5fdfa075f69daf3dabdb04b10b",
    "explorer": "50f932123849c0e47f83139fe7c8aeebdb5b7038606ac5954b1e5f1068f6413e",
    "tool-runner": "09faecd91c39b521838833c10a8be9256f0ddea0904e14c600e9fa5bd96b7d3b",
}

#: The v3 freeze (wiki-first M1's base; migration 30 moves an unedited row
#: from here to v4).
_V3_DIGESTS = {
    "operator": "b26e038513e1e952cb4b188fe023fb13fdb55e91d8f0dedd916f55b3d2523de4",
    "builder": "f09b4c2df4612ebf8589731c1a48cabb9d329338a68ac8ed71fcb4a44bf49d97",
    "planner": "0f8739cd3a84e5d1adc16a518ea1a6fbda0273b243a274a7925f45bd4a5574e3",
    "explorer": "967cb562101ae11d52dab5ea50d20ddf8e3187d602e63c30ba2d0561cc42dc41",
    "tool-runner": "231b3d359b4165d72673b6b7c6a4c4890d098ca2ef5e390321e0732f6da9f602",
}

_V1_DIGESTS = {
    "operator": "392a1ac405e790ffed8eee8f2a077743c7ad81d6ac41ff4b12833843c59969c4",
    "builder": "77350429bf2f31f66d996900ce80896abe2b3ebb24ff47132953e23503ea961d",
    "planner": "6a659aaea802d72bb5e29a801878aa8ad7093d0a3514d92ddcbcf786647774ed",
    "explorer": "74aab5d24209667846fc3eb693e218287485bd114c40afd34e07c9bf63246b7a",
    "tool-runner": "f022c9e654fa0cdff8256d39c8893ee09a71f77377fa52521110e7fc3a9e4c79",
}


def _current() -> dict[str, SeededDefinition]:
    out = {}
    for agent_id, factory in SEEDED_AGENT_FACTORIES.items():
        agent = factory("p")
        out[agent_id] = SeededDefinition(
            agent.description, tuple(agent.system_prompt), tuple(agent.tools),
        )
    return out


def test_v1_is_the_previous_shipped_definition():
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V1.items()} == _V1_DIGESTS


def test_the_august_builds_are_frozen_as_seeded_after_migration_6():
    """The 2026-08-19 to 08-22 builds, keyed by the commit that shipped each (audit G7-04).

    The planner, explorer and tool-runner those builds seeded equal v1's;
    the operator and builder do not, which is why migration 11 left them.
    """
    assert {
        build: {agent_id: definition_digest(d) for agent_id, d in definitions.items()}
        for build, definitions in SEEDED_AGENTS_AUGUST.items()
    } == {
        "5c78cca62": {
            "operator": "4ad803f4c76294ba04b159a9fc8690c261b74d5a6998c154713aa99e1e938a41",
            "builder": "bb1e713d9e3b7f57dc55c9cc167e25e3c732166239261a06fd18e1ebd66e13d2",
        },
        "64704ff5d": {
            "operator": "573119f69dc3ec977fa460d2df9c363fe008152dda2edf967d61096793b59b93",
            "builder": "bb1e713d9e3b7f57dc55c9cc167e25e3c732166239261a06fd18e1ebd66e13d2",
        },
        "e31fc5e18": {
            "operator": "573119f69dc3ec977fa460d2df9c363fe008152dda2edf967d61096793b59b93",
            "builder": "bb1e713d9e3b7f57dc55c9cc167e25e3c732166239261a06fd18e1ebd66e13d2",
            "planner": _V1_DIGESTS["planner"],
            "explorer": _V1_DIGESTS["explorer"],
            "tool-runner": _V1_DIGESTS["tool-runner"],
        },
        "8d8b10dd9": {
            "operator": "e4da886306a5a9f6aa58d28f2c93c3e8d010e1268be61426bfd759ac56291e4f",
            "builder": "e6868752255899099f12a81045c0091d566e7171b8163b1af63965756fd59dd8",
            "planner": _V1_DIGESTS["planner"],
            "explorer": _V1_DIGESTS["explorer"],
            "tool-runner": _V1_DIGESTS["tool-runner"],
        },
    }


def test_the_august_grants_are_as_migration_6_left_them():
    """Migration 6 runs before 11 and 15, so no stored grant still names a retired search tool."""
    retired = {"collections__grep_collection", "collections__semantic_search"}
    for definitions in SEEDED_AGENTS_AUGUST.values():
        for agent_id, definition in definitions.items():
            assert not retired & set(definition.tools), agent_id
            assert set(definition.tools) == set(SEEDED_AGENTS_V1[agent_id].tools), agent_id


def test_v2_is_the_core_kit_definition_migration_11_wrote():
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V2.items()} == {
        "operator": "934facec1314713b992b6793e98d6f09fad721226501a0ce22c3f9fc61ba7bd1",
        "builder": "f09b4c2df4612ebf8589731c1a48cabb9d329338a68ac8ed71fcb4a44bf49d97",
        "planner": "0f8739cd3a84e5d1adc16a518ea1a6fbda0273b243a274a7925f45bd4a5574e3",
        "explorer": "967cb562101ae11d52dab5ea50d20ddf8e3187d602e63c30ba2d0561cc42dc41",
        "tool-runner": "231b3d359b4165d72673b6b7c6a4c4890d098ca2ef5e390321e0732f6da9f602",
    }


def test_previous_shipped_holds_every_shipped_definition_once_in_shipping_order():
    builds = (*SEEDED_AGENTS_AUGUST.values(), SEEDED_AGENTS_V1, SEEDED_AGENTS_V2, SEEDED_AGENTS_V3, SEEDED_AGENTS_V4, SEEDED_AGENTS_V5, SEEDED_AGENTS_V6, SEEDED_AGENTS_V7, SEEDED_AGENTS_V8, SEEDED_AGENTS_V9, SEEDED_AGENTS_V10, SEEDED_AGENTS_V11, SEEDED_AGENTS_V12, SEEDED_AGENTS_V13, SEEDED_AGENTS_V14)
    # the retired ``operator`` id keeps its full lineage: migration 38 reads it;
    # the four retired specialists keep theirs: migration 42 reads it
    assert set(PREVIOUS_SHIPPED) == set(SEEDED_AGENT_FACTORIES) | set(SEEDED_AGENTS_V1)
    for agent_id, lineage in PREVIOUS_SHIPPED.items():
        expected: list[str] = []
        for build in builds:
            if agent_id in build and definition_digest(build[agent_id]) not in expected:
                expected.append(definition_digest(build[agent_id]))
        assert [definition_digest(d) for d in lineage] == expected, agent_id


def test_v3_is_frozen_as_the_v4_base():
    """The v3 definitions (migration 30's before half) are pinned verbatim."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V3.items()} == _V3_DIGESTS


def test_v4_is_frozen_as_the_v5_base():
    """The v4 definitions (migration 34's before half) are pinned verbatim."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V4.items()} == _V4_DIGESTS


def test_v5_is_frozen_as_the_primer_base():
    """The v5 definitions (migration 38's before half) are pinned verbatim: the
    operator's last shipped definition before it became Primer."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V5.items()} == _V5_DIGESTS


def test_v6_is_frozen_as_the_previous_primer_definition():
    """The v6 freeze (spec 10.1): the primer's own first freeze, pinned verbatim.

    It is the definition the build before this one shipped (the spec 5
    definition without the self-repair sentence), and migration 41's before
    half."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V6.items()} == _V6_DIGESTS


def test_v7_is_frozen_as_the_previous_build_definitions():
    """The v7 freeze (removal spec 5.4): the definitions the previous build
    shipped, pinned verbatim. Primer's is the post-migration-41 definition
    (migration 42's before half, together with the v6 shape); the specialists
    ride the v5 freeze and migration 42 checks their digests before it may
    delete or mark a row."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V7.items()} == _V7_DIGESTS
    # the specialists' v7 entries are the v5 definitions, byte for byte
    for agent_id in ("builder", "planner", "explorer", "tool-runner"):
        assert SEEDED_AGENTS_V7[agent_id] == SEEDED_AGENTS_V5[agent_id], agent_id
    # primer's v7 entry is the v6 text with the self-repair sentence, nothing else
    v6, v7 = SEEDED_AGENTS_V6["primer"], SEEDED_AGENTS_V7["primer"]
    assert v7.description == v6.description and v7.tools == v6.tools
    assert v7.system_prompt[1] == v6.system_prompt[1] + (
        "On an unexpected platform error in your own work, follow the "
        "runbooks/diagnose-and-repair wiki page before you retry or give up."
    )
    assert [p for p in v7.system_prompt[2:]] == list(v6.system_prompt[2:])


def test_v9_is_frozen_as_the_previous_build_definition():
    """The v9 freeze (prompt rewrite spec 4.2): the definition the build
    before the rewrite shipped, pinned verbatim. It is migration 44's before
    half (together with the v6, v7 and v8 shapes): a stored primer row that
    still equals it moves to the six-part prompt."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V9.items()} == _V9_DIGESTS


def test_v10_is_frozen_as_the_previous_build_definition():
    """The v10 freeze (report-back spec 3.4): the definition the build before
    this one shipped, pinned verbatim. It is migration 45's before half
    (together with the v6 to the v9 shapes): a stored primer row that still
    equals it moves to the report-back definition."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V10.items()} == _V10_DIGESTS
    # the v10 primer is the v9-moved six-part definition: same description and
    # grants, the session paragraph without the delegation wording and the
    # rules without the pasted-credential sentence
    v9, v10 = SEEDED_AGENTS_V9["primer"], SEEDED_AGENTS_V10["primer"]
    assert v10.description == v9.description
    assert v10.tools == v9.tools
    assert len(v10.system_prompt) == 6
    assert "report_back" not in "\n".join(v10.system_prompt)
    assert "system__create_secret" not in "\n".join(v10.system_prompt)


def test_v11_is_frozen_as_the_previous_build_definition():
    """The v11 freeze: the definition the build before this one shipped,
    pinned verbatim. It is migration 46's before half (together with the v6
    to the v10 shapes): a stored primer row that still equals it moves to
    the concise definition."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V11.items()} == _V11_DIGESTS
    # the v11 primer is the v10-moved six-part definition: same description
    # and grants, the session paragraph with the delegation wording and the
    # rules with the pasted-credential sentence, without the conciseness
    # paragraph and without the plainly-and-briefly done report
    v10, v11 = SEEDED_AGENTS_V10["primer"], SEEDED_AGENTS_V11["primer"]
    assert v11.description == v10.description
    assert v11.tools == v10.tools
    assert len(v11.system_prompt) == 6
    assert "report_back" in "\n".join(v11.system_prompt)
    assert "system__create_secret" in "\n".join(v11.system_prompt)
    assert "Keep what you tell the person short" not in "\n".join(v11.system_prompt)
    assert "plainly and briefly" not in "\n".join(v11.system_prompt)


def test_v12_is_frozen_as_the_previous_build_definition():
    """The v12 freeze: the definition the build before migration 47 shipped,
    pinned verbatim. It is migration 47's before half (together with the v6
    to the v11 shapes): a stored primer row that still equals it moves to
    the waits definition."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V12.items()} == _V12_DIGESTS
    # the v12 primer is the v11-moved six-part definition: same description
    # and grants, with the conciseness paragraph, the plainly-and-briefly
    # done report and the yielding-tools bullet that migration 47 replaces
    v11, v12 = SEEDED_AGENTS_V11["primer"], SEEDED_AGENTS_V12["primer"]
    assert v12.description == v11.description
    assert v12.tools == v11.tools
    assert len(v12.system_prompt) == 6
    assert "Keep what you tell the person short" in "\n".join(v12.system_prompt)
    assert "plainly and briefly" in "\n".join(v12.system_prompt)
    assert "Yielding tools pause" in "\n".join(v12.system_prompt)


def test_v13_is_frozen_as_the_previous_build_definition():
    """The v13 freeze: the definition the build before migration 48 shipped,
    pinned verbatim. It is migration 48's before half (together with the v6
    to the v12 shapes): a stored primer row that still equals it moves to
    the principles definition."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V13.items()} == _V13_DIGESTS
    # the v13 primer is the v12-moved six-part definition: same description
    # and grants, with the conciseness paragraph, the plainly-and-briefly
    # done report and the waits bullet that migration 48 leaves in place
    v12, v13 = SEEDED_AGENTS_V12["primer"], SEEDED_AGENTS_V13["primer"]
    assert v13.description == v12.description
    assert v13.tools == v12.tools
    assert len(v13.system_prompt) == 6
    assert "Keep what you tell the person short" in "\n".join(v13.system_prompt)
    assert "plainly and briefly" in "\n".join(v13.system_prompt)
    assert "returns at once with a wait_id" in "\n".join(v13.system_prompt)
    assert "Principles." not in "\n".join(v13.system_prompt)


def test_v14_is_frozen_as_the_previous_build_definition():
    """The v14 freeze: the definition the build before migration 49 shipped,
    pinned verbatim. It is migration 49's before half (together with the v6
    to the v13 shapes): a stored primer row that still equals it moves to
    the kept-workspaces definition."""
    assert {k: definition_digest(v) for k, v in SEEDED_AGENTS_V14.items()} == _V14_DIGESTS
    # the v14 primer is the v13-moved eight-part definition: same
    # description, grants and six other parts, with the old "name it after
    # the task" workspace guidance that migration 49 replaces
    v13, v14 = SEEDED_AGENTS_V13["primer"], SEEDED_AGENTS_V14["primer"]
    assert v14.description == v13.description
    assert v14.tools == v13.tools
    assert len(v14.system_prompt) == 8
    assert "Principles." in "\n".join(v14.system_prompt)
    assert "Name it after the task." in "\n".join(v14.system_prompt)
    assert "look for one that already fits" not in "\n".join(v14.system_prompt)


def test_the_current_definitions_carry_the_wiki_loop():
    """Primer carries the spec-5 discovery and knowledge parts."""
    current = _current()
    primer = "\n\n".join(current["primer"].system_prompt)
    for marker in ("search_tools", "describe_tool", "call_tool", "wiki_search", "wiki_read"):
        assert marker in primer
    # the frozen v5 operator kept v3's description and grants through v4 and v5
    assert SEEDED_AGENTS_V5["operator"].description == SEEDED_AGENTS_V3["operator"].description
    assert SEEDED_AGENTS_V5["operator"].tools == SEEDED_AGENTS_V3["operator"].tools


def test_v5_adds_only_the_moderator_and_bookkeeper_role_text():
    """W6: the operator's v4->v5 diff (now frozen) is the two role paragraphs, each
    naming its wiki runbook, plus the core-kit paragraph reworded to name
    ``search_tools`` as the discovery step before ``describe_tool``; the
    bookkeeper moves past the own-workspace view."""
    v4 = SEEDED_AGENTS_V4["operator"]
    v5 = SEEDED_AGENTS_V5["operator"]
    assert v5.description == v4.description
    assert v5.tools == v4.tools
    added = [p for p in v5.system_prompt if p not in v4.system_prompt]
    assert len(added) == 3
    joined = "\n\n".join(added)
    assert "runbooks/moderate-a-request" in joined
    assert "runbooks/workspace-status" in joined
    assert "list_workspaces" in joined and "find_sessions" in joined
    assert "search_tools" in joined  # the reworded core-kit paragraph names the discovery step


def test_the_current_definitions_are_pinned():
    """Audit G7-10: a change to a seeded definition must come with its upgrade path."""
    current = {k: definition_digest(v) for k, v in _current().items()}
    assert current == CURRENT_DIGESTS, (
        "A seeded agent's shipped definition changed. The ensure pass never "
        "overwrites a stored row, so every install seeded before this change "
        "keeps the old definition unless you: (1) freeze the OLD definition, "
        "verbatim, into PREVIOUS_SHIPPED in primer/bootstrap/seeded_agents_v1.py "
        "and pin its digest in this file; (2) add a migration that moves a row "
        "still equal to a previously shipped definition to the current one, as "
        "migration 15 does; (3) then update CURRENT_DIGESTS. Changed: "
        f"{sorted(k for k in current if current[k] != CURRENT_DIGESTS.get(k))}"
    )
