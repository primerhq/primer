"""The embedding-model option set is data (a wiki page), not code.

The enable-internal-collections flow presents this page's table to the
user, so the table must stay well-formed: every memory tier present,
well-formed HuggingFace ids, numeric memory and speed columns, each tier
above the one below it in memory, the model a clean install seeds as the
small-tier safe pick, and the escape hatch to any HuggingFace model id.
"""

from __future__ import annotations

import re

from primer.bootstrap.defaults import (
    RESERVED_CROSS_ENCODERS,
    RESERVED_EMBEDDERS,
    RESERVED_HUGGINGFACE_CROSS_ENCODER,
    RESERVED_HUGGINGFACE_EMBEDDER,
)
from tests.docs._wiki import wiki_dir

PAGE = wiki_dir() / "providers" / "embedding-model-options.md"

# A HuggingFace model id is `org/name` (one slash; both parts non-empty).
_HF_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$")
_TIERS = ("small", "mid", "large")


def _data_rows(text: str) -> list[dict[str, str]]:
    """The rows of the table under "## The option set" as {column: cell} dicts (header-ordered)."""
    section = text.split("## The option set", 1)[-1].split("\n## ", 1)[0]
    lines = [ln for ln in section.splitlines() if ln.strip().startswith("|")]
    assert len(lines) >= 4, (
        f"the option table needs a header, a separator and >= 1 row; found "
        f"{len(lines)} table lines in {PAGE.name}"
    )
    header = [c.strip() for c in lines[0].strip().strip("|").split("|")]
    rows: list[dict[str, str]] = []
    for ln in lines[2:]:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        assert len(cells) == len(header), (
            f"row cell count {len(cells)} != header count {len(header)}: {ln!r}"
        )
        rows.append(dict(zip(header, cells)))
    return rows


def _mem_mb(cell: str) -> float:
    """A memory cell ('893 MB', '3.9 GB', '~160 MB') as MB."""
    m = re.match(r"^\s*~?\s*([\d.]+)\s*(MB|GB)\b", cell.replace(",", ""))
    assert m, f"unparseable memory cell: {cell!r}"
    value = float(m.group(1))
    return value * 1000.0 if m.group(2) == "GB" else value


def _speed_s(cell: str) -> float:
    """A speed cell ('11 s', '10 ms') as seconds."""
    m = re.match(r"^\s*~?\s*([\d.]+)\s*(ms|s)\b", cell.replace(",", ""))
    assert m, f"unparseable speed cell: {cell!r}"
    value = float(m.group(1))
    return value / 1000.0 if m.group(2) == "ms" else value


def test_the_options_page_exists() -> None:
    assert PAGE.is_file(), f"{PAGE} is missing - the option set has no home"


def test_every_tier_is_present() -> None:
    tiers = {r["tier"] for r in _data_rows(PAGE.read_text())}
    assert tiers == set(_TIERS), f"the option set spans the three memory tiers; got {sorted(tiers)!r}"


def test_each_row_is_well_formed() -> None:
    rows = _data_rows(PAGE.read_text())
    for row in rows:
        model = row["model id"].strip("`")
        assert _HF_ID.match(model), (
            f"model id {model!r} is not a HuggingFace `org/name` id"
        )
        assert row["dim"].isdigit(), f"{model!r}: dim must be an int; got {row['dim']!r}"
        _mem_mb(row["peak RSS"])
        _mem_mb(row["model delta"])
        _speed_s(row["150 texts"])
        _speed_s(row["one question"])


def test_memory_orders_small_below_mid_below_large() -> None:
    peaks: dict[str, list[float]] = {tier: [] for tier in _TIERS}
    for row in _data_rows(PAGE.read_text()):
        peaks[row["tier"]].append(_mem_mb(row["peak RSS"]))
    assert max(peaks["small"]) < min(peaks["mid"]) and max(peaks["mid"]) < min(peaks["large"]), (
        f"the tiers must order by measured peak RSS (small < mid < large); got {peaks!r}"
    )


def test_the_seeded_model_is_the_small_tier_safe_pick() -> None:
    """The page and the install seed must not drift apart: choosing the seeded model needs no
    provider registration, so it is what "just pick one" gets."""
    seeded = [m["name"] for m in RESERVED_EMBEDDERS[RESERVED_HUGGINGFACE_EMBEDDER]["models"]]
    rows = [r for r in _data_rows(PAGE.read_text()) if r["model id"].strip("`") in seeded]
    assert [r["tier"] for r in rows] == ["small"], (
        f"the install seeds {seeded!r}; the small tier must hold it, once"
    )
    assert "just pick one" in rows[0]["notes"], "the seeded model is the documented safe pick"


def test_any_huggingface_model_is_offered() -> None:
    assert "ANY HuggingFace model id" in PAGE.read_text(), (
        "the user may name any HuggingFace model id; the page must carry the escape hatch "
        "(check -> test -> register via the embedding provider tools)"
    )


def test_the_reranker_is_optional_and_the_seeded_one_is_named() -> None:
    text = PAGE.read_text()
    assert "optional" in text.lower(), "the page must say that the reranker stays optional"
    seeded = RESERVED_CROSS_ENCODERS[RESERVED_HUGGINGFACE_CROSS_ENCODER]["models"][0]["name"]
    rows = [line for line in text.splitlines() if line.startswith(f"| `{seeded}` |")]
    assert len(rows) == 1 and "Seeded on a new install" in rows[0], (
        f"the install seeds the reranker {seeded!r}; its table row must say so, got {rows!r}"
    )
