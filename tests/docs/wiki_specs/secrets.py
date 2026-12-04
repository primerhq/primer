"""The secrets page (task 1.3).

One feature page for the four ``system`` secret tools. The value is
write-only, so the page documents the mask and fingerprint a read serves,
the placeholder a run resolves, and the access levels (``read`` = may be
resolved, ``full`` = may update, share or delete).
"""

from tests.docs._wiki_specs import PageSpec, scoped

SPECS = (
    PageSpec("secrets", "Secrets",
             "Write-only secrets that a run resolves as ${secret:NAME} placeholders: create, rotate and share them.",
             "feature", 8,
             tools=scoped("system", "list_secrets create_secret update_secret delete_secret"),
             related=("start-here/sharing-and-access", "agents/prompts-and-parts")),
)
