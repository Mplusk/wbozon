"""Fixture worker; only imports the staging copy of production fetch."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from content_factory_catalog_fetch import fetch

try:
    fetch('gemini', 'synthetic-fixture-key', timeout=20)
except Exception:
    # No provider responses or credentials are written to the journal.
    raise SystemExit(1)
raise SystemExit(1)
