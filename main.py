"""FastAPI server: upload a DXF/DWG, get GeoJSON back, view it on a map."""
import tempfile
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pyproj import CRS

from converter import ConversionError, convert

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
BASE = Path(__file__).parent

app = FastAPI(title="CAD to Map")


@app.post("/api/convert")
async def api_convert(
    file: UploadFile = File(...),
    epsg: int = Form(...),
    unit_scale: float = Form(1.0),
    offset_x: float = Form(0.0),
    offset_y: float = Form(0.0),
):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".dxf", ".dwg"):
        raise HTTPException(400, "Upload a .dxf or .dwg file")
    if unit_scale <= 0:
        raise HTTPException(400, "unit_scale must be positive")

    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large (50 MB max)")

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"upload{suffix}"
        path.write_bytes(data)
        try:
            return convert(path, epsg, unit_scale, offset_x, offset_y)
        except ConversionError as exc:
            raise HTTPException(422, str(exc))


@app.get("/api/crs/{epsg}")
def crs_info(epsg: int):
    """Look up a CRS name so the UI can confirm the user's EPSG choice."""
    try:
        crs = CRS.from_epsg(epsg)
    except Exception:
        raise HTTPException(404, f"Unknown EPSG code {epsg}")
    unit = crs.axis_info[0].unit_name if crs.axis_info else ""
    return {"epsg": epsg, "name": crs.name, "unit": unit, "projected": crs.is_projected}


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
