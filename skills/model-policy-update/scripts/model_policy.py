#!/usr/bin/env python3
"""Entry point of the model-policy-update skill. Works installed (code under scripts/lib) and inside the repository."""
import sys
from pathlib import Path

sys.dont_write_bytecode=True
here=Path(__file__).resolve().parent
sys.path.insert(0, str(here/'lib' if (here/'lib'/'ai_policy').is_dir() else here.parents[2]))

from ai_policy.model_policy.cli import main

raise SystemExit(main())
