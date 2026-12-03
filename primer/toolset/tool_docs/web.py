"""The docs for the ``web`` toolset: search, fetch, raw HTTP and file download (batch 9).

Each doc is written from the handlers in ``primer/toolset/web/tools.py``:
the returns are what the handlers really answer, and the example args
validate against the tool's args_schema at catalogue build. The four
handlers stamp no error_type on anything they answer: argument
validation raises a BadRequestError, and egress refusal, timeout, size
cap, a non-2xx answer, a missing filename and a missing workspace all
come back as plain error text. Every error slug in this module is
therefore the closest error type of the glossary (each one
glossary-correct), not a type the handlers stamp.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "web_search": ToolDoc(
        purpose=(
            "Search the public web and return up to ``count`` hits, each "
            "with its title, url and snippet."
        ),
        when=(
            "Use when you need a fact lookup, current events, or to find "
            "canonical documentation pages; to read a result page use "
            "``web_fetch``, not ``http_request``."
        ),
        returns=(
            "a JSON array of ``{title, url, snippet}`` objects, at most "
            "``count`` (default 5, at most 25); the engine may return "
            "fewer, and ``snippet`` may be empty."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not match the schema: an empty "
                    "query, a count outside 1 to 25, or a safe_search "
                    "that is not off, moderate or strict"
                ),
            ),
            ToolErrorDoc(
                type="search-error",
                meaning=(
                    "the search backend could not answer: the active "
                    "provider is misconfigured (the answer says "
                    "\"web-search not available\") or every provider in "
                    "the aggregated chain failed (\"web-search failed\")"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"query": "python 3.13 release notes"},
                returns=(
                    '[{"title":"What\'s New In Python 3.13",'
                    '"url":"https://docs.python.org/3/whatsnew/3.13.html",'
                    '"snippet":"The 3.13 series: a free-threaded build, a '
                    'fresh interpreter and a new parser."}]'
                ),
            ),
            ToolExample(
                args={
                    "query": "kubernetes horizontal pod autoscaler",
                    "count": 10,
                    "safe_search": "strict",
                },
                returns=(
                    "error search-error: web-search failed: every web "
                    "search provider failed the query"
                ),
            ),
            ToolExample(
                args={"query": ""},
                returns=(
                    "error validation-error: web-search: invalid "
                    "arguments: the query must not be empty"
                ),
            ),
        ),
    ),
    "http_request": ToolDoc(
        purpose=(
            "Perform an HTTP request and return the response status, "
            "headers and the byte-capped body as JSON."
        ),
        when=(
            "Use when you need a JSON or API endpoint, a webhook, or the "
            "raw status, headers and bytes of a response; to read a human "
            "web page as text use ``web_fetch``, and to save a file into "
            "the workspace use ``download``."
        ),
        returns=(
            "`{status, headers, body, truncated}`: the response status "
            "code, the response headers, the body decoded as text (capped "
            "at the deployment's byte limit), and whether the body was "
            "cut."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not match the schema: a url that is "
                    "not absolute http or https, a method outside the "
                    "seven HTTP verbs, headers that are not string pairs, "
                    "or a timeout_seconds outside 0 to 300"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "the request could not be made or read: the host "
                    "refused the connection, a redirect points at a URL "
                    "the client cannot join, the body's content encoding "
                    "is not supported, or the egress policy refuses the "
                    "target (a private or internal address an operator "
                    "has not allowlisted)"
                ),
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the request and the response body did not finish "
                    "within timeout_seconds (default 30)"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "url": "https://api.github.com/repos/python/cpython",
                    "headers": {"Accept": "application/vnd.github+json"},
                },
                returns=(
                    '{"status":200,"headers":{"content-type":"application/json; '
                    'charset=utf-8"},"body":"{\\"full_name\\":\\"python/cpython\\",\\"stargazers_count\\":71000}","truncated":false}'
                ),
            ),
            ToolExample(
                args={
                    "url": "https://hooks.example.com/deploy",
                    "method": "POST",
                    "body": '{"ref": "main"}',
                    "timeout_seconds": 10,
                },
                returns=(
                    '{"status":202,"headers":{"content-length":"0"},"body":"","truncated":false}'
                ),
            ),
            ToolExample(
                args={"url": "http://10.20.0.8/internal/metrics", "timeout_seconds": 5},
                returns=(
                    "error bad-request: http-request refused: 10.20.0.8 "
                    "resolves to a private address (10.20.0.8); an "
                    "operator can allow it with the egress allowlist"
                ),
            ),
        ),
    ),
    "web_fetch": ToolDoc(
        purpose=(
            "Fetch a page and return clean markdown of its main content, "
            "navigation and scripts removed."
        ),
        when=(
            "Use when you need to read a web page or document as text; "
            "for a JSON or API endpoint, or raw headers and bytes, use "
            "``http_request``, and to find the page first use "
            "``web_search``."
        ),
        returns=(
            "clean markdown of the page's main content: a title header, "
            "a ``Source: <final url>`` line, then the content (capped by "
            "``max_chars``/``max_lines`` when given); when the extraction "
            "is suspiciously thin a closing note says the page may need "
            "JavaScript rendering."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not match the schema: a url that is "
                    "not absolute http or https, or a max_chars or "
                    "max_lines that is not a positive integer"
                ),
            ),
            ToolErrorDoc(
                type="provider-error",
                meaning=(
                    "the fetch provider could not answer: the active "
                    "fetcher is misconfigured (the answer says "
                    "\"web-fetch not available\") or every fetcher in the "
                    "aggregated chain failed or returned too little text "
                    "(\"web-fetch failed\")"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={"url": "https://docs.python.org/3/whatsnew/3.13.html", "max_chars": 4000},
                returns=(
                    "a markdown document: a title header, "
                    "'Source: https://docs.python.org/3/whatsnew/3.13.html', "
                    "then the first ~4000 characters of the page's sections"
                ),
            ),
            ToolExample(
                args={"url": "https://example.com/"},
                returns=(
                    "error provider-error: web-fetch failed: every web "
                    "fetch provider failed the fetch"
                ),
            ),
            ToolExample(
                args={"url": "https://example.com/", "max_lines": 0},
                returns=(
                    "error validation-error: web-fetch: invalid arguments: "
                    "max_lines must be greater than 0"
                ),
            ),
        ),
    ),
    "download": ToolDoc(
        purpose=(
            "Download a file from a URL into the workspace, streaming it "
            "under a hard size cap before writing anything."
        ),
        when=(
            "Use when you need to save a remote file (a dataset, an "
            "asset, a release artifact) into the workspace for later "
            "processing; to read a web page as text use ``web_fetch``, "
            "to inspect raw bytes and headers use ``http_request``. It "
            "is workspace-only."
        ),
        returns=(
            "`{path, bytes, url}`: the workspace-relative path written, "
            "the number of bytes stored, and the source url."
        ),
        errors=(
            ToolErrorDoc(
                type="validation-error",
                meaning=(
                    "the arguments do not match the schema: a url that is "
                    "not absolute http or https, or a max_bytes that is "
                    "not a positive integer"
                ),
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning=(
                    "nothing is written when the file exceeds the size "
                    "cap (the deployment's cap, or a lower max_bytes), "
                    "the server answers a non-2xx status, no filename "
                    "can be derived from the url without an explicit "
                    "path, the destination is refused (a path traversal, "
                    "or the workspace is gone), or the egress policy "
                    "refuses the target"
                ),
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning=(
                    "the whole transfer (every hop and the body) does "
                    "not finish within the tool's timeout (default 300 "
                    "seconds)"
                ),
            ),
            ToolErrorDoc(
                type="unsupported-surface",
                meaning=(
                    "no workspace is bound to the turn; the tool only "
                    "works in workspace sessions"
                ),
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "url": "https://github.com/python/cpython/archive/refs/tags/v3.13.0.tar.gz",
                    "path": "src/",
                },
                returns=(
                    '{"path":"src/v3.13.0.tar.gz","bytes":21543210,'
                    '"url":"https://github.com/python/cpython/archive/refs/tags/v3.13.0.tar.gz"}'
                ),
            ),
            ToolExample(
                args={
                    "url": "https://releases.ubuntu.com/24.04.2/ubuntu-24.04.2-desktop-amd64.iso",
                    "max_bytes": 1048576,
                },
                returns=(
                    "error bad-request: download: file exceeds the "
                    "maximum of 1048576 bytes; nothing was written"
                ),
            ),
            ToolExample(
                args={"url": "https://example.com/"},
                returns=(
                    "error unsupported-surface: download requires a "
                    "workspace session (no workspace is bound to this turn)"
                ),
            ),
        ),
    ),
}
