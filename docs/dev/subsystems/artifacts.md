# Artifacts

## 1. Purpose

Web pages that agents and people make from files and publish at an address of this server, `/a/<slug>`. A page can call
tools, agents, graphs and the API as the person who looks at it, within what that person allowed. "Artifact" is the word
of the tools and the API; the code and this document say **page**. The files messages carry have an `artifact_id` too and
are something else: see [object-store](object-store.md).

## 2. Conceptual model

- A **page** (`PageArtifact`) has an owner, a title, a slug, the workspace it was made in, one draft and its versions.
- A **snapshot** is the files of a page at one moment, the one that opens, and what the page asks for (`needs`). It never
  changes. The **draft** is a snapshot that a new one replaces; **publishing** gives the draft a number.
- The **live** version is what people see. Unpublishing clears it and keeps the versions; activating sets it to an older one.
- **Who may open it** is `restricted` (its owners, the people it is shared with and those of its workspace),
  `authenticated` (everybody signed in) or `public` (anybody).
- **Needs** are what the page wants to do as its viewer. The viewer is asked once per page, and again when it wants more.

```mermaid
flowchart LR
    Files["files on a disk<br/>or stored files"] -->|copy| Draft
    Draft -->|publish| Version["version 1, 2, 3"]
    Version -->|live| Shell["/a/slug: the shell"]
    Shell --> Frame["sealed frame"]
    Frame -->|MessagePort| Shell
    Shell -->|"pass"| API["/v1"]
```

## 3. Architecture patterns implemented

- [Storage](../architecture/storage.md): every change locks the page's row first, then versions by id, then objects by id, and
  last the workspace. Only the list of people is written without the lock, by the code all shared things use, guarded by its `rev`.
- [REST conventions](../architecture/rest-api.md), and there "Calls of an artifact page" for the pass, the gate, approvals and runs.
- [Access control](../architecture/access-control.md): a page is `Owned`, and its workspace gives access as well.

## 4. Code layout

| Path | What it holds |
|------|---------------|
| `primer/model/page_artifact.py` | the rows, the needs, the limits |
| `primer/artifacts/service.py` | `Artifacts`, the one way to change a page |
| `primer/artifacts/source.py` | taking files from a disk or from stored files |
| `primer/artifacts/workbench.py` | what the routes and the tools share: they answer and refuse with the same words |
| `primer/artifacts/access.py` | who may open or change a page |
| `primer/artifacts/content.py` | the frame's address and its policies |
| `primer/artifacts/needs.py`, `never.py` | what an item covers, and what no page may do |
| `primer/artifacts/passes.py`, `challenge.py`, `tool_calls.py` | calls as the viewer |
| `primer/api/routers/artifacts.py`, `primer/toolset/artifacts.py` | making pages: `/v1/artifacts` and the `artifacts` toolset |
| `primer/api/routers/artifact_pages.py`, `artifact_passes.py`, `page_calls.py`, `page_runs.py` | opening and running them |
| `web/artifact.html`, `web/src/artifact/` | the shell |
| `primer/api/routers/artifact_settings.py` | what a person allowed pages, and the sites an admin lets pages use |
| `web/src/features/platform/artifacts/` | the console's page |
| `ui/artifacts/primer.js` | the script a page loads |

## 5. Data model

| Row | Id | Fields that matter |
|-----|----|--------------------|
| `PageArtifact` | `page-` and random | `slug` (unique), `draft`, `live`, `kept` (numbers), `last_version`, `anonymous`, `public_request`, `public_confirmed` |
| `PageVersion` | `<page id>-v<number>` | `snapshot`, who published it and when |
| `ArtifactPermission` | a hash of page and viewer | `items` that were allowed, `given_at` |
| `ArtifactSites` | `artifact-sites` | other sites pages may load from, one list per kind; empty on a new install |

A page holds at most 2,000 files, because its list of files is one row and all of them are held in one transaction, and asks for at
most 50 things, because its viewer reads them all. The newest 20 versions are kept, and the one that was live until the last
publish.

`anonymous` is not part of `access`, which is rebuilt whenever the sharing changes. `visibility` is worked out from both.

## 6. Lifecycle

**Making a draft.** Ask for full access to the workspace, take the files, ask for it once more, since taking them can last, then
write the row and hold the objects. A new page asks with the workspace's row locked. Files from a disk are copied into the store;
stored files are named, not copied. What happens to the source later changes nothing. The page belongs to the person who made it,
or behind whose run it was.

**Needs are checked** when a draft is made: an agent, graph, tool or collection that is not there, or that the maker may not
use, is refused by name. This is help for the maker, not protection: the viewer's own access is asked at every call. A tool
of a toolset that lists over the network is not looked up.

**Publishing** makes the next version. The slug is fixed from the first one on: people have the link.

**Going public** takes a person. An owner, or an agent working for one, asks (`public_request`); nothing changes for
visitors. The owner answers in the console, on a card in the session it was asked in and on the artifact's own page.
Only a browser session can answer: no API token, no page, no tool, and no approval policy that allows everything. What counts is the session of an owner or an admin, so
where sign-in is switched off, whatever reaches the server can answer. New versions of a public page are public at once, also those
published by people who may change it and not share it; the card says so. Taking a page off public takes the yes back, so the next
time asks again.

**Deleting the workspace** cuts its pages loose. They stay with their owners, and the people of the workspace lose them.

### Opening a page

`/a/<slug>` is the **shell**: a document of the console build that knows who looks, with a small bar on top. It asks
`/a/_open/<slug>` and puts the page in a frame at `/a/_content/<token>/<file>`.

- The frame is sandboxed without an origin. It has no cookie, no storage and no way to `/v1`. Its address is its credential:
  the token names the page, the version and the viewer, is good for a day, and opens nothing by itself, since access is asked
  again for every file.
- Its policy lets it load its own files, the script hosts in `SCRIPT_HOSTS` (`primer/artifacts/content.py`) and the sites in `ArtifactSites`, and send data nowhere
  else. `Connection-Allowlist` says the same to browsers that know it, for what the policy has no rule for: names that are looked
  up, and WebRTC. In other browsers a page can still carry a little out that way, and the script hosts see which addresses it asks
  them for. Without HTTPS a browser does not tell the server where a file is opened, so an address of the frame also opens in a tab
  of its own. A page has no access of its own there either.
- What a page wants from primer it asks the shell for, over a `MessagePort`. The shell shows the question, holds the pass and
  makes the call. A link to another site is opened by the shell, after it showed the address.
- A visitor who may not open a page is sent to sign in, whether it exists or not. Every refusal of a file is the same 404.

A page that is public runs for visitors as well. What it asks for needs somebody signed in, and `primer.viewer()` names nobody.

The frame holds the page, not the viewer: a link they agree to open and a file they save carry what the page put in them. What
protects them is the question before the first call. A page learns only what its viewer let it read.

## 7. Persistence

The rows are ordinary `Storage[T]` tables; the slug has a unique index. The bytes of the files are objects of the active
[object store](object-store.md). A page holds each object once (`page:<page id>`), however many of its versions name it, and lets
go of it in the transaction that drops the last snapshot with it. An object nobody holds is deleted by the store's own sweep.

## 8. Public surfaces

| Route | Notes |
|-------|-------|
| `GET /v1/artifacts` | the person's pages, newest first; `workspace_id`, and `asked_in` for a session that asked to go public |
| `POST /v1/artifacts` | `{workspace_id, source, path, entry, title, slug, description, needs}` |
| `GET`, `PATCH`, `DELETE /v1/artifacts/{artifact_id}` | `PATCH` is for title, slug and description |
| `PUT /v1/artifacts/{artifact_id}/draft` | the files as they are now; `needs` stay when left out |
| `POST /v1/artifacts/{artifact_id}/publish`, `/unpublish`, `/activate` | `activate` takes a version that is kept |
| `GET /v1/artifacts/{artifact_id}/versions` | for who may change the page: an old version can hold what was taken out on purpose |
| `PUT /v1/artifacts/{artifact_id}/visibility` | `public` only asks |
| `GET`, `PUT /v1/artifacts/{artifact_id}/access` | owners and people, for owners |
| `POST /v1/artifacts/{artifact_id}/public` | `{decision: "confirm" or "refuse"}`, an owner in the console only |
| `GET /v1/artifact_permissions` | the pages the caller allowed, newest first; title and address only while they may open it |
| `DELETE /v1/artifact_permissions/{artifact_id}` | takes it back from the page's next call on, keyed by the artifact; a person allows a page once |
| `GET`, `PUT /v1/artifact_sites` | admins only, all lists at once; one left out is emptied |

The console shows artifacts under Platform, Artifacts: the list by workspace, the preview, publish, go back to a version,
take offline, delete and sharing. System, Trusted sites holds the sites. The profile page lists the pages a person allowed.
None of these routes is open to a page.

| May | Read | Change, publish, take back | Share, make public, delete |
|-----|------|----------------------------|----------------------------|
| an owner | yes | yes | yes |
| shared with `full`, or full access to the workspace | yes | yes | no |
| shared with `read`, or read access to the workspace | yes | no | no |

**The `artifacts` toolset** has the same as tools, except for renaming, the table of versions and the owner's answer. A page may
read other pages and never makes or changes one: what a page published would open for others under the name of whoever
looked at the first. An install that had a toolset called `artifacts` before keeps its row, but nothing runs it: the log names
it at every start.

A proxy in front of primer has to pass `/a/` on, as it does `/files/` and `/console/`.

## 9. Internal contracts

- Nothing but `Artifacts` writes a page or a version, except `set_access` for the people it is shared with. It asks for access with
  the row locked.
- `anonymous` is written together with `public_request` and `public_confirmed` (`NOT_PUBLIC`), so no old yes outlives a change.
- A new route or tool is closed to pages until it stands in a list of `never.py`; a test fails until then.
- The shell never puts anything a page sent into its own document as HTML, and shows a page's words as the page's.

## 10. Testing patterns

- `tests/artifacts/` runs the service, the sources, needs, passes and the lists on a real SQLite database.
- `tests/api/test_artifacts_routes.py` and `tests/toolset/test_artifacts_toolset.py` make pages both ways;
  `tests/api/test_artifact_pages.py`, `test_artifact_gate.py`, `test_page_tool_calls.py` and `test_page_runs_routes.py` open and run them.
- `web/src/artifact/*.test.ts*` covers the shell, and `tests/ui_e2e/test_artifact_*_journey.py` a real page in a browser.
- `tests/e2e/test_artifacts_journey.py` goes from an agent's files to a page a visitor sees, on a live server.
- `tests/api/test_artifact_settings.py` covers the settings routes, and `tests/ui_e2e/test_console_artifacts_journey.py` the console journey.

## 11. Historical decisions

- One address space for the whole server, not one per workspace: a link says nothing about where a page was made.
- The frame has no origin, instead of a second domain: an install on one machine has only one name.
- Going public is an answer in the console and not an approval policy, because a policy can be set to never ask.
- PDFs and other files are not pages. They have links of their own ([stored-files](stored-files.md)).
