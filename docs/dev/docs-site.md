# Docs site: the Starlight build and the media pipeline

The Primer user docs are a standalone static site, no longer served from
inside the app. The operator console links out to the published site (the
`docs_url` setting in `primer/api/config.py`, overridable with
`PRIMER_DOCS_URL`, defaulting to `https://primerhq.github.io/docs/`).

## What it is

- The site itself lives in the external `primerhq.github.io` repo: an
  Astro Starlight site (Node 24), with the hand-written pages, the
  generated reference, the captured media, the SEO pieces, and the check
  scripts that gate every build.
- This repo keeps the two pipelines that need the product's own sources:
  - `scripts/docs/export_reference.py` exports the generated reference from
    a running server (`--server` for both calls, `--auth-header-file` for
    the catalogue call, which needs auth). It fetches the OpenAPI
    document at `/v1/openapi.json` and GET /v1/tools/catalogue, renders
    the tool pages from the catalogue, the REST reference per OpenAPI tag
    from the OpenAPI document, the configuration reference from
    `AppConfig.model_json_schema()` and the CLI reference from the typer
    command tree, and writes `tools/<toolset>.md`, `api/<tag-slug>.md`,
    `configuration.md` and `cli.md` into the site checkout.
  - `scripts/docs/capture_media.py` captures media from a live console:
    `shots` takes the README's four pictures (dark, one WebP each) from a
    signed-in browser against a pinned primer instance, `encode` runs the
    four ffmpeg encodes (MP4, WebM, GIF, poster) for a story recording,
    and `speed` re-times a story recording to a target duration with a
    Pillow-rendered label burned in (this ffmpeg build has no drawtext).
    `scripts/docs/stories.py` drives the three recordings. Record story C
    on a fresh main session: its view shows every session below that one.
- There is no OpenAPI snapshot in this repo: the app always serves its
  schema at `/v1/openapi.json`, and the reference export reads it live.

## One-time release setup

Do these once, in order. Steps 1-4 are GitHub configuration; step 5 is a
code or env change so the console links to the real site.

1. **Pick an available GitHub org name.** The site is published to a GitHub
   user/org Pages site, so the org name becomes part of the public URL
   (`https://<DOCS_ORG>.github.io/`). Note that `primer` is already taken
   (it is GitHub's own design system org). DONE: the org `primerhq` was
   created for this (`https://primerhq.github.io/`).

2. **Create the org and the Pages repo.** Create the chosen org, then add
   a repo named exactly `<DOCS_ORG>.github.io`. Under Settings -> Pages,
   enable GitHub Pages with the source set to the `main` branch, root
   folder (the deploy workflow publishes to `main`). DONE:
   `primerhq/primerhq.github.io` exists and is deployed.

3. **Create a deploy token and add it as a secret.** Create a Personal
   Access Token (classic or fine-grained) with write access to
   `<DOCS_ORG>/<DOCS_ORG>.github.io`. In the `primerhq/primer` repo, add it
   under Settings -> Secrets and variables -> Actions as the secret
   `DOCS_DEPLOY_TOKEN`.

4. **Set the org repo variable.** In the `primerhq/primer` repo, under
   Settings -> Secrets and variables -> Actions -> Variables, add a
   variable named `DOCS_ORG` set to the org name from step 1. The workflow
   uses it to target `${{ vars.DOCS_ORG }}/${{ vars.DOCS_ORG }}.github.io`.

5. **Point the console at the real site.** DONE: the `docs_url` default in
   `primer/api/config.py` is set to `https://primerhq.github.io/docs/`.
   Override with `PRIMER_DOCS_URL` in the deployment environment if the
   site moves.

## How the build and deploy work

The `primerhq.github.io` repo's own Actions workflow builds the site: the
check scripts run first, the Astro build runs next, and the deploy step
publishes the built output to the Pages `main` branch. Nothing in this repo
builds or deploys the site any more.

## The media pipeline

Media is captured against one pinned primer commit served locally, after
the story recordings have run, so the views hold real data. Record on an
empty instance with its own home folder, and set `turn_continuation_steps`
of its `primer` agent to 0: the finish check runs on an unattended
(autonomous) turn, and on any other turn once it has run a tool, so a recorded
run of that agent shows the check's reply.
A take is a real run with text nobody has read yet: before it is published,
read every picture of the cut for people's names, mail addresses, local
paths and tokens.

```sh
# Encode one story recording: the MP4 and WebM sources and the video's
# poster land in the site checkout's public/media/; the same encode's GIF
# is copied to this repo's docs/assets/ for the README.
uv run python -m scripts.docs.capture_media encode story-a.webm --name story-a --out <site>/public/media/
```

The README's four pictures are taken after the recordings, straight into
`docs/assets/`. `--server` is the server's root (the scripts add
`/console`), and `--state` is a signed-in Playwright storage state of the
pinned instance, never committed. `pillar-people` shows an open question, so
ask for one in the main session first and take it alone:

```sh
uv run python -m scripts.docs.capture_media shots \
  --server http://<instance> --out docs/assets/ --state browser-state.json \
  --only pillar-people
```

The other three are taken the same way, one `--only` each.
