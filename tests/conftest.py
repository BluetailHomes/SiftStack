# Manual/live-integration scripts that match pytest's test_*.py naming
# convention but aren't real pytest suites — they run unconditional
# module-level code (sys.exit(), live API calls) and crash collection
# if imported. Run them directly instead, e.g.:
#   python tests/test_e2e_obituary.py
#   python tests/test_entity_researcher.py
#   python tests/test_e2e_family_tree.py
collect_ignore = [
    "test_e2e_obituary.py",
    "test_entity_researcher.py",
    "test_e2e_family_tree.py",
]

# f5's suppression registry (src/suppression.py) lives on branch suppression-registry-2026-12-02 in the
# sibling worktree until it merges. Import it from there; never keep a copy in this tree (one source).
import os as _os
# ops_server/app.py spawns a background scan thread at import (CEO-1219-QALIVE).
# Keep it out of the test process so importing app never starts a loop.
_os.environ.setdefault("QA_SCAN_THREAD", "0")

import sys as _sys
from pathlib import Path as _Path
_f5 = _Path(__file__).resolve().parents[2] / "SiftStack-suppression" / "src"
if not (_Path(__file__).resolve().parents[1] / "src" / "suppression.py").exists() and _f5.exists():
    _sys.path.append(str(_f5))
