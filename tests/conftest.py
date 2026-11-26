import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NEURONS = ROOT / "neurons"
for path in (ROOT, NEURONS):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
