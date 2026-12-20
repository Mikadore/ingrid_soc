"""Allow ``python -m pybuild.cli`` (same as the ``ingrid`` console script)."""

from __future__ import annotations

from pybuild.cli import main

if __name__ == "__main__":  # pragma: no cover
    main()
