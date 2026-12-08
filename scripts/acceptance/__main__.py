"""CLI entry point for TALYX real-app acceptance probes.

Usage:
    python -B -m scripts.acceptance [--pilots declared_panels,contract_probes,catalog_sweep] [--runs 1]
"""

from __future__ import annotations

import sys

from .harness import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
