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
#   PRIMER_WIKI_REF    the branch or tag to build from (default: main; on a
#                      pull request run - GitHub sets GITHUB_HEAD_REF - a wiki
#                      branch named exactly like the PR's branch wins when one
#                      exists: the paired-branch rule, docs/dev/CONTRIBUTING.md)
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
CACHE="${PRIMER_WIKI_CACHE:-$PWD/.wiki-cache/wiki}"
DEST="$PWD/docs/wiki"

# The ref to build from. An explicit PRIMER_WIKI_REF always wins; otherwise a
# pull request run (GITHUB_HEAD_REF, set by GitHub Actions) builds the wiki
# branch named exactly like the PR's branch when one exists, else main.
# `ls-remote` failing any other way (network, no access) counts as "no such
# branch" and falls back to main: the docs guard fails loudly if the pages
# are wrong, and the script must not abort the job.
REF_NOTE=""
if [ -n "${PRIMER_WIKI_REF:-}" ]; then
    REF="$PRIMER_WIKI_REF"
elif [ -n "${GITHUB_HEAD_REF:-}" ] \
    && git ls-remote --exit-code --heads -- "$REPO" "$GITHUB_HEAD_REF" >/dev/null; then
    REF="$GITHUB_HEAD_REF"
    REF_NOTE="(paired with the PR branch)"
else
    REF="main"
fi

# The chosen REF in option position would be parsed by git as a flag
# (fix round 1).
case "$REF" in
    -*) echo "error: the chosen wiki ref must not start with '-': $REF" >&2; exit 1 ;;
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
echo "docs/wiki: $(git -C "$CACHE" rev-parse --short HEAD) from $REPO @ $REF${REF_NOTE:+ $REF_NOTE}"
