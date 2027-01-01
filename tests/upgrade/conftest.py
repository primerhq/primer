"""These checks need the database and the servers scripts/upgrade/run.sh sets up, so only it collects them."""

import os

collect_ignore_glob = [] if os.environ.get("UPGRADE_DIR") else ["test_*.py"]
