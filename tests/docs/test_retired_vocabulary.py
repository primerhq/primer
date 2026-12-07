"""Fail when a repo doc still describes something v2 no longer has.

Mirrors primerhq.github.io/tests/test_retired_vocabulary.py, applied to
this repo's doc set. S9 section 6: verify no doc still describes chats,
mounting, docling, or the old shells.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.docs._wiki import wiki_dir

REPO = Path(__file__).resolve().parents[2]

# Patterns are matched case-SENSITIVELY, exactly like the website copy, so
# every entry that can appear capitalised (prose, headings, product names)
# spells both cases out. `docling` really does appear as "Docling" in
# README prose today, and `studio2` as "studioV2" in the studio docs.
#
# `switch_to_agent` is NOT here, though the plan listed it. The tool was
# not renamed: S1 added switch_binding beside it, and S9 Task 11 ported
# switch_to_agent onto the same seam rather than retiring it, because the
# capability it names survives. A doc describing it describes something
# the product HAS.
RETIRED: dict[str, str] = {
    r"\bchat_id\b": "chats were removed in S1; sessions carry the workstream",
    r"\bPOST /v1/chats\b": "the chats router was deleted in S1",
    r"\bchats\.jsx\b": "the chat page was deleted in S1",
    r"\b[Mm]ount(ed|ing)? (a )?collection\b":
        "collection mounting was removed by S1 P5",
    r"\b[Dd]ocling\b": "the docling ingestion path was removed in S2",
    r"\b[Ss]tudio2\b|\bstudioV2\b":
        "the studio2 trial was deleted at the S8 flag day",
    r"\b[Cc]lassic console\b":
        "the classic console was deleted at the S8 flag day",
    r"\bAggregatedLLMConfig\b":
        "aggregation moved from LLMProvider to ModelProfile (kind aggregated)",
    r"\bLLMProviderType\.AGGREGATED\b":
        "aggregation moved from LLMProvider to ModelProfile (kind aggregated)",
}

EXEMPT = {
    "docs/ux-revamp.md",          # its job is to describe the change
    "docs/dev/vision",            # historical narrative, deliberately dated
}


def _docs() -> list[Path]:
    wiki_dir()  # a clear failure naming scripts/fetch_wiki.sh when docs/wiki is absent (task 3.2 step B)
    out: list[Path] = [REPO / "README.md", REPO / "AGENTS.md"]
    for root in ("docs/dev", "docs/wiki"):
        out.extend((REPO / root).rglob("*.md"))
    return sorted(
        p for p in out
        if p.exists()
        and not any(str(p.relative_to(REPO)).startswith(e) for e in EXEMPT)
    )


def test_the_wiki_root_is_scanned() -> None:
    """The P4 content lands in docs/wiki; a scan that stopped seeing it would pass every wiki page."""
    assert any(p.relative_to(REPO).as_posix().startswith("docs/wiki") for p in _docs())


def test_no_doc_uses_retired_vocabulary() -> None:
    hits: list[str] = []
    for doc in _docs():
        text = doc.read_text(encoding="utf-8")
        rel = doc.relative_to(REPO)
        for pattern, why in RETIRED.items():
            for match in re.finditer(pattern, text):
                line = text[: match.start()].count("\n") + 1
                hits.append(f"{rel}:{line}: {match.group(0)!r} - {why}")
    assert not hits, "docs still use retired vocabulary:\n  " + "\n  ".join(hits)


def test_every_pattern_matches_its_sample() -> None:
    """A guard whose pattern matches nothing is decoration."""
    samples = {
        r"\bchat_id\b": "the envelope carries chat_id",
        r"\bPOST /v1/chats\b": "call POST /v1/chats to start one",
        r"\bchats\.jsx\b": "the page lives in chats.jsx",
        r"\b[Mm]ount(ed|ing)? (a )?collection\b": "Mounting a collection is optional",
        r"\b[Dd]ocling\b": "install the Docling extra",
        r"\b[Ss]tudio2\b|\bstudioV2\b": "the studioV2 shell replaced Studio2",
        r"\b[Cc]lassic console\b": "the Classic console still redirects",
        r"\bAggregatedLLMConfig\b":
            "the row still carried an AggregatedLLMConfig",
        r"\bLLMProviderType\.AGGREGATED\b":
            "the provider type was LLMProviderType.AGGREGATED",
    }
    assert set(samples) == set(RETIRED), (
        "every RETIRED pattern needs a sample proving it matches"
    )
    for pattern, sample in samples.items():
        assert re.search(pattern, sample), f"pattern never matches: {pattern}"


# The bare word "chat" is the hard case, because three kinds of use are
# legitimate and must survive:
#
#   1. External API names. "Chat Completions" is OpenAI's endpoint and
#      "/v1/chat/completions" is its path; a "chat LLM" is a model family.
#   2. Real identifiers. primer/model/chat.py holds the universal Message
#      types, and config.chats / ChatConfig is the channel field that says
#      whether a room accepts inbound messages.
#   3. Historical decisions recording the REMOVAL. A doc explaining why
#      the chat surface went is not a doc describing it as present.
#
# Everything else is the deleted product surface.
_CHAT_OK = re.compile(
    r"[Cc]hat Completions"
    r"|/v1/chat/completions"
    r"|streaming chat LLM|\bchat LLMs?\b|\bchat model\b"
    r"|model/chat\.py"
    r"|AsyncClient` chat|AsyncClient chat"
    r"|config\.chats|ChatConfig|chats\.enabled|chats\.relay_mode"
    r'|`chats: |"chats": '  # the JSON config key in examples
    r"|Telegram chat id"
    r"|`chat:write`|`chat:read`"          # Slack OAuth scope names
    r"|chat surface (was|it once|did)"
    r"|chat engine"
    r"|chat plumbing"
    r"|outlived the surface it was first"
    r"|chat-turn-detachment"
    r"|chat_message"
    r"|dropped `chats` keys"
    r"|chat fallback"
    r"|session or chat"    # the two live approval surfaces: the agent session and the channel conversation
    r"|chat Part-union"
    r"|claim fields were removed"          # the straight-cutover note
    r"|Plain chat and the"          # the README transition banner
    r"|outlives a chat"            # the 1.0 pillar name (docs revamp spec 3)
    r"|messaging platform"
)

_CHAT_RE = re.compile(r"\b[Cc]hats?\b")


def test_no_doc_describes_the_chat_surface() -> None:
    """The chat product surface was deleted in S1 and S6.

    The narrow patterns above miss the prose that still EXPLAINS chats as
    a live concept, which is what an agent reading docs/agents/ would act
    on: a subscription kind called by name, a WebSocket route, a second
    park mechanism. All three existed in these docs until this gate.
    """
    hits: list[str] = []
    for doc in _docs():
        rel = doc.relative_to(REPO)
        for lineno, line in enumerate(
            doc.read_text(encoding="utf-8").splitlines(), 1
        ):
            if not _CHAT_RE.search(line) or _CHAT_OK.search(line):
                continue
            hits.append(f"{rel}:{lineno}: {line.strip()[:110]}")
    assert not hits, (
        f"{len(hits)} lines still describe chats:\n  " + "\n  ".join(hits[:40])
    )
