"""Allow ``python -m ingrid_soc`` (used by the Ninja regeneration rule)."""

from __future__ import annotations

from ingrid_soc.cli import main

if __name__ == "__main__":
    main()
