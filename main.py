import sqlite3
import re
import os
import secrets
from contextlib import contextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel
from prometheus_client import Counter, generate_latest

API_KEY = os.environ["API_KEY"]  # fail fast at startup if missing

app = FastAPI(title="Door Code Distributor")


def require_api_key(x_api_key: str | None = Header(default=None)):
    if x_api_key is None or not secrets.compare_digest(x_api_key, API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")

DOOR_CODE_SUCCESS = Counter("get_door_code_success_total", "Successful door code distributions")
DOOR_CODE_FAILURE = Counter("get_door_code_failure_total", "Failed door code distributions")

DB_PATH = Path("/app/data/codes.db")


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=wal")
    try:
        yield conn
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS codes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE NOT NULL,
                use_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.commit()


init_db()

CODE_PATTERN = re.compile(r"^\d{3}-\d{4}$")


class IngestRequest(BaseModel):
    codes: str  # newline-separated codes


class IngestResponse(BaseModel):
    added: int
    duplicates: int
    invalid: list[str]


class DoorCodeResponse(BaseModel):
    code: str


class CodeEntry(BaseModel):
    code: str
    use_count: int


class UpdateUseCountRequest(BaseModel):
    code: str


@app.post("/ingestCodes", response_model=IngestResponse, dependencies=[Depends(require_api_key)])
def ingest_codes(req: IngestRequest):
    lines = [line.strip() for line in req.codes.splitlines() if line.strip()]
    added = 0
    duplicates = 0
    invalid = []

    with get_db() as conn:
        for line in lines:
            if not CODE_PATTERN.match(line):
                invalid.append(line)
                continue
            try:
                conn.execute("INSERT INTO codes (code) VALUES (?)", (line,))
                added += 1
            except sqlite3.IntegrityError:
                duplicates += 1
        conn.commit()

    return IngestResponse(added=added, duplicates=duplicates, invalid=invalid)


@app.get("/getDoorCode", response_model=DoorCodeResponse)
def get_door_code():
    with get_db() as conn:
        row = conn.execute(
            """
            UPDATE codes SET use_count = use_count + 1
            WHERE id = (
                SELECT id FROM codes
                WHERE use_count = (SELECT MIN(use_count) FROM codes)
                ORDER BY RANDOM()
                LIMIT 1
            )
            RETURNING code
            """
        ).fetchone()
        conn.commit()

        if row is None:
            DOOR_CODE_FAILURE.inc()
            raise HTTPException(status_code=404, detail="No codes available")

    DOOR_CODE_SUCCESS.inc()
    return DoorCodeResponse(code=row[0])


@app.get("/codes", response_model=list[CodeEntry], dependencies=[Depends(require_api_key)])
def list_codes():
    with get_db() as conn:
        rows = conn.execute("SELECT code, use_count FROM codes ORDER BY code").fetchall()
    return [CodeEntry(code=code, use_count=use_count) for code, use_count in rows]


@app.post("/updateUseCount", response_model=CodeEntry, dependencies=[Depends(require_api_key)])
def update_use_count(req: UpdateUseCountRequest):
    """Record a code that was assigned outside /getDoorCode (e.g. manually by an officer)."""
    with get_db() as conn:
        row = conn.execute(
            "UPDATE codes SET use_count = use_count + 1 WHERE code = ? RETURNING code, use_count",
            (req.code.strip(),),
        ).fetchone()
        conn.commit()

    if row is None:
        raise HTTPException(status_code=404, detail="Code not found")

    return CodeEntry(code=row[0], use_count=row[1])


@app.get("/metrics")
def metrics():
    return Response(content=generate_latest(), media_type="text/plain")
