"""Serve the commuter website and API on the same origin for deployment."""
import os
from pathlib import Path

from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from app.main import app

ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = ROOT / "frontend" / "web" / "dist"


@app.get("/data-attribution", response_class=PlainTextResponse, include_in_schema=False)
def data_attribution():
    return (ROOT / "data" / "ATTRIBUTION.md").read_text(encoding="utf-8")


@app.get("/data/gtfs.sqlite", include_in_schema=False)
def download_adapted_database():
    """Offer the adapted transit database under the attribution notice."""
    database = Path(os.environ.get("BMTC_DATABASE", ROOT / "data" / "bmtc.sqlite"))
    return FileResponse(database, media_type="application/vnd.sqlite3", filename="bmtc.sqlite")


# Register after the API routes so they retain their existing paths.
app.mount("/", StaticFiles(directory=WEB_ROOT, html=True, check_dir=False), name="website")
