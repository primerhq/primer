"""Document tools write only the fields they change, fenced on what they read (AG-L5).

``update_document`` wrote the whole document, undoing a ``move_document`` in between. It now writes only the fields it changes, fenced on what it
read; a refused fence answers ``type=conflict`` and writes nothing.
"""
from __future__ import annotations

from primer.model.collection import Document
from primer.model.common import dump_for_storage
from tests.toolset.test_switch_binding_keeps_concurrent_writes import _race_after_read
from tests.toolset.test_system_document_tools import _call, _put, world  # noqa: F401 -- the document fixture


# --- update_document (AG-L5) --------------------------------------------------------------------------------------------


async def test_update_document_writes_title_and_meta_only(world) -> None:  # noqa: F811
    provider, toolset, _ = world
    doc_id = await _put(toolset, "page", "the body")
    _, row = await _call(toolset, "get_document", id=doc_id)
    before = dump_for_storage(await provider.get_storage(Document).get(doc_id))
    is_error, updated = await _call(toolset, "update_document", id=doc_id, entity={**row, "title": "T", "meta": {"k": "v"}})
    assert not is_error, updated
    after = await provider.get_storage(Document).get(doc_id)
    assert updated == after.model_dump(mode="json")
    got = dump_for_storage(after)
    assert {k for k in got if got[k] != before.get(k)} == {"title", "meta", "updated_at"}
    assert (got["title"], got["meta"]) == ("T", {"k": "v"})


async def test_update_document_does_not_undo_a_move_in_between(world, monkeypatch) -> None:  # noqa: F811
    provider, toolset, _ = world
    doc_id = await _put(toolset, "page", "the body")
    _, row = await _call(toolset, "get_document", id=doc_id)

    async def move():
        is_error, body = await _call(toolset, "move_document", collection_id="kb-1", **{"from": "page", "to": "moved"})
        assert not is_error, body

    _race_after_read(monkeypatch, provider.get_storage(Document), move)
    is_error, body = await _call(toolset, "update_document", id=doc_id, entity={**row, "title": "T"})
    monkeypatch.undo()
    after = await provider.get_storage(Document).get(doc_id)
    assert after.path == "moved"
    assert is_error and body["type"] == "conflict"
    assert after.title != "T"
