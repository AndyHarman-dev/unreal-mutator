"""Import crapper from the environment or the sibling checkout.

Function names and namespaces come from crapper so `.metrics/mutate` joins
the same operations uml-viewer joins to `.metrics/crap.edn`.
"""

from __future__ import annotations

import sys
from pathlib import Path


_SIBLING_NAMES = ("crapper", "unreal-crapper")


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def sibling_src() -> Path | None:
    """`src` of a crapper checkout next to this project, under either name."""

    parent = _project_root().parent
    for name in _SIBLING_NAMES:
        candidate = parent / name / "src"
        if (candidate / "crapper").is_dir():
            return candidate
    return None


def ensure_crapper():
    try:
        import crapper
    except ImportError:
        sibling = sibling_src()
        if sibling is None:
            raise ImportError(
                "crapper is not installed and no sibling checkout named "
                f"{' or '.join(_SIBLING_NAMES)} was found next to {_project_root()}."
            ) from None
        sys.path.insert(0, str(sibling))
        import crapper
    import crapper.concurrency
    import crapper.coverage
    import crapper.discover
    import crapper.languages
    import crapper.languages.treesitter
    import crapper.runners
    import crapper.vcs

    return crapper
