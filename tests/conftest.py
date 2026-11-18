"""Adds the bot's source tree to sys.path so suites can import shadow without a packaged install."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "scripts"))
