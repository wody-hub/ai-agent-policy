"""Tests never read this machine's assignments: they use a sample set. Not a recommendation and never installed."""
import os
from pathlib import Path

ASSIGNMENTS=Path(__file__).resolve().parent/'fixtures'/'assignments.json'
os.environ['AI_POLICY_ASSIGNMENTS']=str(ASSIGNMENTS)
