import os
import sys
from pathlib import Path

# Serverless filesystem is read-only except /tmp.
os.environ.setdefault("CAD2MAP_PROJECTS_DIR", "/tmp/cad2map-projects")
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from main import app  # noqa: E402,F401  (Vercel detects the ASGI app)
