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
set -euo pipefail
cd "$(dirname "$0")/.."

REPO="${PRIMER_WIKI_REPO:-https://github.com/primerhq/primer-wiki.git}"
REF="${PRIMER_WIKI_REF:-main}"
CACHE="${PRIMER_WIKI_CACHE:-$PWD/.wiki-cache/wiki}"
DEST="$PWD/docs/wiki"

if [ -d "$CACHE/.git" ]; then
    git -C "$CACHE" fetch --depth 1 origin "$REF"
    git -C "$CACHE" checkout -q --detach FETCH_HEAD
else
    rm -rf "$CACHE"
    mkdir -p "$(dirname "$CACHE")"
    # `--` before the positional url: a repository name in option position
    # would be parsed by git, not cloned.
    git clone --depth 1 --branch "$REF" -- "$REPO" "$CACHE"
fi

rm -rf "$DEST"
mkdir -p "$DEST"
cp -R "$CACHE/pages/." "$DEST/"
echo "docs/wiki: $(git -C "$CACHE" rev-parse --short HEAD) from $REPO @ $REF"
