import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for sub in ("shared", "web", "alerts", "helper"):
    sys.path.insert(0, str(ROOT / sub))

os.environ.setdefault("UI_PASSWORD", "test")
