"""Open timetable connections without copying the hosted snapshot on write."""
import os
from pathlib import Path
import sqlite3


def connect_timetable(database: str) -> sqlite3.Connection:
    if os.getenv("BMTC_IMMUTABLE_DATABASE") == "1":
        # The deployed snapshot is fixed for the lifetime of the container.
        uri = Path(database).resolve().as_uri() + "?mode=ro&immutable=1"
        return sqlite3.connect(uri, uri=True)
    return sqlite3.connect(database)
