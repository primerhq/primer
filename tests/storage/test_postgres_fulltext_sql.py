"""Deferred X2.5 (unit): the Postgres full-text search ranks only a bounded
candidate set, not every matching row.

The match is index-backed (the GIN index on the expression
``to_tsvector('english', content)`` answers the inner select unchanged), and
the outer pass - the only place a body is re-parsed (ts_rank scoring) -
sees at most ``_FULLTEXT_CANDIDATE_CAP`` documents. The live behaviour (the
DDL untouched, the cap bounding a match beyond it, exact narrow ranking) is
pinned against a real Postgres in
tests/storage/test_postgres_fulltext_candidate_cap_live.py; this file pins
the query itself without a database.
"""

from __future__ import annotations

from primer.storage import postgres as pg
from primer.storage.postgres import _most_words_query

_CAP = pg._FULLTEXT_CANDIDATE_CAP  # noqa: SLF001 - the cap is the contract here


class _Conn:
    def __init__(self):
        self.fetches: list[tuple[str, tuple]] = []

    async def fetch(self, sql, *args):
        self.fetches.append((sql, args))
        return []


async def test_the_search_query_ranks_only_a_bounded_candidate_set():
    conn = _Conn()
    store = pg.PostgresDocumentContentStore(pool=object(), schema="s")
    rows = await store.search_fulltext("kb", "refund policy", conn=conn)
    assert rows == []
    assert len(conn.fetches) == 1
    sql, args = conn.fetches[0]
    # The match is the index's own expression (so the GIN index answers it),
    # and the candidate select is capped at the module constant.
    assert "to_tsvector('english', content) @@ websearch_to_tsquery('english', $2)" in sql
    assert f"LIMIT {_CAP}" in sql
    # Exactly one unbounded-looking pass touches bodies: the rank (and the
    # excerpt headline) run over the capped candidates only - one inner
    # match select, one outer scoring select.
    assert sql.count("websearch_to_tsquery('english', $2)") == 3  # match, headline, rank
    assert "ts_rank(" in sql
    assert "ts_headline('english', d.content" in sql
    # The cap is a constant of the query, not a user parameter. The query
    # parameter carries the most-words form: websearch_to_tsquery ANDs every
    # word, so "refund policy" would match a page only holding both words.
    assert args == ("kb", "refund OR policy", None, 20)


# ---------------------------------------------------------------- the most-words match


def test_a_natural_question_becomes_the_or_of_its_words():
    assert _most_words_query("compaction session context trim") == (
        "compaction OR session OR context OR trim"
    )


def test_operator_words_are_dropped_not_searched():
    # websearch treats a bare NOT as "drop it and AND the rest"; AND and OR are the
    # default conjunctions: none of them is a word to search for or to emit
    assert _most_words_query("alpha AND beta OR gamma NOT delta") == "alpha OR beta OR gamma OR delta"


def test_a_quoted_phrase_stays_a_phrase():
    assert _most_words_query('alpha "beta gamma" delta') == 'alpha OR "beta gamma" OR delta'


def test_an_exclusion_applies_to_every_positive_atom():
    # the dash binds only to the atom it follows, so it is repeated: AND binds tighter
    # than OR, so this is (alpha AND -gamma) OR (beta AND -gamma)
    assert _most_words_query("alpha beta -gamma") == "alpha AND -gamma OR beta AND -gamma"


def test_a_dash_before_a_quoted_phrase_is_one_exclusion_atom():
    # websearch parses -"two word" as the exclusion of the phrase, so the
    # dash must stay with the quotes; with no positive atom the original
    # text stands (the dash-only fallthrough)
    assert _most_words_query('alpha -"two word"') == 'alpha AND -"two word"'
    assert _most_words_query('-"two word"') == '-"two word"'


def test_an_exclusion_only_query_keeps_the_exclusions():
    # today a dash-only query matches the pages the word is NOT in; that stands
    assert _most_words_query("-gamma") == "-gamma"
    assert _most_words_query("-beta -gamma") == "-beta -gamma"


def test_a_query_with_no_word_to_search_stands_unchanged():
    # no atoms, or only operator words: there is nothing to OR, and the
    # original text is what websearch already answers for it
    assert _most_words_query("   ") == "   "
    assert _most_words_query("AND OR NOT") == "AND OR NOT"


def test_a_stopword_only_query_still_matches_nothing():
    # the function is syntactic: it emits the OR, and websearch drops the
    # english stopwords from it, leaving the empty tsquery that matches
    # nothing - the result stands unchanged, only the text moves
    assert _most_words_query("what is a the") == "what OR is OR a OR the"
