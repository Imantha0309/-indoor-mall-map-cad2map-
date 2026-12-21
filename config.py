"""Shared configuration constants and floor-ID helpers (single source of truth)."""
from __future__ import annotations

import re

MAX_UPLOAD_BYTES = 50 * 1024 * 1024

SPACE_LAYER_KEYWORDS = [
    "STORE", "SHOP", "UNIT", "TENANT", "LEASE",
    "ROOM", "SPACE", "WARD", "DEPT", "DEPARTMENT", "OFFICE", "CLINIC", "BED", "SUITE",
]
STORE_LAYER_KEYWORDS = SPACE_LAYER_KEYWORDS  # backward-compatible alias

# Furniture / symbols: never rooms, never facilities.
FURNITURE_LAYER_KEYWORDS = ["FURNITURE", "MOBILIARIO", "MUEBLE", "FF&E", "EQUIPMENT", "SANITARY", "PLUMBING"]
FURNITURE_BLOCK_KEYWORDS = [
    "CHAIR", "TABLE", "DESK", "SOFA", "COUCH", "BED", "SILLON", "SILLA", "MESA", "ARMARIO",
    "CABINET", "SHELF", "SINK", "LAVABO", "LAVADERO", "LAVAMANOS", "FAUCET",
    "PLANT", "TREE", "LAMP", "FRIDGE", "STOVE", "WASHER", "RUG", "CARPET",
]
DOOR_BLOCK_KEYWORDS = ["DOOR", "PUERTA", "PORTE", "PORTA"]
DOUBLE_DOOR_KEYWORDS = ["DOUBLE", "DOBLE", "2PUERTAS", "DUPLEX"]
SLIDING_DOOR_KEYWORDS = ["SLIDING", "CORREDERA", "CORREDIZA", "SLIDE"]
WINDOW_BLOCK_KEYWORDS = ["WINDOW", "VENTANA", "GLASS", "VIDRIO", "CRISTAL", "ACRISTALADO"]
COLUMN_BLOCK_KEYWORDS = ["COLUMN", "PILAR", "PILLAR"]
ELECTRICAL_BLOCK_KEYWORDS = [
    "OUTLET", "SOCKET", "TOMACORRIENTE", "ENCHUFE", "SWITCH", "INTERRUPTOR",
    "APAGADOR", "PANEL", "TABLERO", "LUMINARIA", "LIGHT", "LUM",
]

# Category colours shared by the 2D and 3D viewers (served in the model as categoryColors).
DEFAULT_CATEGORY_COLORS = {
    "bedroom": "#cdb8e8",
    "living": "#b8d4ea",
    "bathroom": "#a8dcd9",
    "kitchen": "#f2e3a8",
    "dining": "#e8d4b8",
    "office": "#e8d9b8",
    "corridor": "#dcdcdc",
    "facility": "#b8dcb8",
    "clinical": "#c8dce8",
    "ward": "#d8c8e8",
    "retail": "#e8c8b8",
    "storage": "#d8d2c8",
    "laundry": "#c8e0e8",
    "garage": "#cfcfcf",
    "balcony": "#d8e8d0",
    "meeting": "#c8d4e8",
    "reception": "#e8dcc8",
    "restricted": "#e0b4b4",
    "unassigned": "#e8e4da",
}
WALL_LAYER_KEYWORDS = ["WALL", "A-WALL", "PARTITION", "WALLS"]
FACILITY_KEYWORDS = {
    "restroom": ["WC", "TOILET", "RESTROOM", "WASHROOM", "BATHROOM"],
    "stairs": ["STAIR", "STAIRS", "STEP"],
    "elevator": ["LIFT", "ELEVATOR", "ELEV"],
    "escalator": ["ESCALATOR", "ESC"],
    "entrance": ["ENTRANCE", "ENTRY"],
}

FLOOR_ROLE_NAMES = {
    "STORES",
    "CORRIDOR",
    "WALLS",
    "ATRIUM",
    "FACILITIES",
    "TEXT_STORES",
    "TEXT_UNITS",
    "LABEL",
}

# Canonical floor prefix pattern: matches L1_, G_, GF_, LG_, UG_, B1_, Level 2_, etc.
FLOOR_PREFIX_RE = re.compile(
    r"^(?P<floor>G|GF|LG|UG|B\d+|L\d+|LEVEL\s*\d+|[A-Za-z]+\d+)[ _-](?P<role>.+)$",
    flags=re.IGNORECASE,
)

MIN_STORE_AREA_BBOX_RATIO = 0.001   # min store area as ratio of drawing bbox area (0.1%)
MAX_STORE_AREA_BBOX_RATIO = 0.40    # max store area as ratio of drawing bbox area
MIN_STORE_POINTS = 4                # minimum polygon points
MAX_STORE_ASPECT_RATIO = 8.0        # ignore very thin shapes
MAX_AUTO_STORE_CANDIDATES = 80      # if exceeded with no layer match, require manual layer selection


def norm_floor_id(token: str) -> str:
    t = str(token or "").strip().upper()
    if not t:
        return ""
    if t in ("G", "GF", "GROUND", "GROUND FLOOR"):
        return "G"
    if t in ("LG", "UG"):
        return t
    m = re.match(r"^L?\s*(\d+)$", t)
    if m:
        return f"L{int(m.group(1))}"
    m = re.match(r"^LEVEL\s*(\d+)$", t)
    if m:
        return f"L{int(m.group(1))}"
    m = re.match(r"^B\s*(\d+)$", t)
    if m:
        return f"B{int(m.group(1))}"
    return t


def floor_label(fid: str) -> str:
    f = str(fid or "")
    if f == "G":
        return "Ground Floor"
    if f == "LG":
        return "Lower Ground"
    if f == "UG":
        return "Upper Ground"
    m = re.match(r"^B(\d+)$", f)
    if m:
        return f"Basement {int(m.group(1))}"
    m = re.match(r"^L(\d+)$", f)
    if m:
        return f"Level {int(m.group(1))}"
    return f


def floor_sort_key(fid: str) -> tuple[int, int | str]:
    f = str(fid or "")
    m = re.match(r"^B(\d+)$", f)
    if m:
        return (-1, -int(m.group(1)))
    if f == "LG":
        return (0, -1)
    if f == "G":
        return (0, 0)
    if f == "UG":
        return (0, 1)
    m = re.match(r"^L(\d+)$", f)
    if m:
        return (1, int(m.group(1)))
    return (2, f)
