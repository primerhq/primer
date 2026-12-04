#!/usr/bin/env bash
# The platform wiki lives in its own repository (primerhq/primer-wiki): this
# script is the one way every consumer gets its pages into docs/wiki. Every CI
# job that reads docs/wiki (the unit shards, lint and docs, core-install, the
# e2e and ui-e2e jobs, the wheel and image builds) runs it first, and a
# developer checkout runs it after a clone or a pull. It clones or updates the
# repository into a cache directory (a second run is one fetch, not a
# re-clone), then copies its pages/ tree over docs/wiki, replacing what is
# there. Only the pages tree lands in docs/wiki: the repository's README,
# scripts and CI files never do.
#
#   PRIMER_WIKI_REPO   the wiki repository (default: the canonical one)
#   PRIMER_WIKI_REF    the branch or tag to build from (default: main)
#   PRIMER_WIKI_CACHE  the clone cache directory (default: <repo>/.wiki-cache/wiki)
#
# Safety (fix round 1): the cache and docs/wiki are overridable paths, so the
# script never deletes an existing directory it does not own (a cache that is
# not a clone of the wiki is left in place with an error), and it only
# replaces docs/wiki once it has confirmed the fetched tree actually carries
# pages/.
set -euo pipefail
cd "$(dirname "$0")/.."

REPO="${PRIMER_WIKI_REPO:-https://github.com/primerhq/primer-wiki.git}"
REF="${PRIMER_WIKI_REF:-main}"
CACHE="${PRIMER_WIKI_CACHE:-$PWD/.wiki-cache/wiki}"
DEST="$PWD/docs/wiki"

# A REF in option position would be parsed by git as a flag (fix round 1).
case "$REF" in
    -*) echo "error: PRIMER_WIKI_REF must not start with '-': $REF" >&2; exit 1 ;;
esac

if [ -d "$CACHE/.git" ]; then
    # A clone: repoint origin at the configured repository (a reused cache may
    # still point at an old one) and refresh it. `--` ends option parsing
    # before the positional url.
    git -C "$CACHE" remote set-url origin -- "$REPO"
    git -C "$CACHE" fetch --depth 1 origin "$REF"
    git -C "$CACHE" checkout -q --detach FETCH_HEAD
elif [ -e "$CACHE" ]; then
    # It exists but is not a clone: an overridable path that names some other
    # directory (a typo, $HOME) must never be deleted. Stop; delete nothing.
    echo "error: $CACHE exists but is not a git clone of the wiki; move it or set PRIMER_WIKI_CACHE to a different path" >&2
    exit 1
else
    # Absent: clone fresh. `--` before the positional url: a repository name in
    # option position would be parsed by git, not cloned.
    mkdir -p "$(dirname "$CACHE")"
    git clone --depth 1 --branch "$REF" -- "$REPO" "$CACHE"
fi

# The fetched tree must carry pages/ before docs/wiki is touched (fix round 1):
# a wrong repository or ref leaves the existing docs/wiki in place.
if [ ! -d "$CACHE/pages" ]; then
    echo "error: $REPO @ $REF has no pages/ directory; docs/wiki left as is" >&2
    exit 1
fi

rm -rf "$DEST"
mkdir -p "$DEST"
cp -R "$CACHE/pages/." "$DEST/"
echo "docs/wiki: $(git -C "$CACHE" rev-parse --short HEAD) from $REPO @ $REF"
