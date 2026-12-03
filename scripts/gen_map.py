#!/usr/bin/env python3
"""Regenerate static/map-data.json from the configured SQLite database."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from knowledge_map import main  # noqa: E402

if __name__ == "__main__":
    main()
