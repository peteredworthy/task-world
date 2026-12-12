import shutil
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

app = FastAPI()

DESKTOP_FS_ROOT = Path(__file__).parent / "desktop_fs"
DESKTOP_FS_ROOT.mkdir(exist_ok=True)

STATIC_DIR = Path(__file__).parent / "static"


def safe_path(user_path: str) -> Path:
    """Resolve a user-provided path safely within DESKTOP_FS_ROOT."""
    cleaned = user_path.lstrip("/")
    resolved = (DESKTOP_FS_ROOT / cleaned).resolve()
    if not str(resolved).startswith(str(DESKTOP_FS_ROOT.resolve())):
        raise HTTPException(status_code=403, detail="Access denied")
    return resolved


class FileEntry(BaseModel):
    name: str
    is_dir: bool
    size: int


class WriteRequest(BaseModel):
    path: str
    content: str


class MkdirRequest(BaseModel):
    path: str


class RenameRequest(BaseModel):
    path: str
    new_name: str


@app.get("/api/files")
def list_files(path: str = Query("")) -> list[FileEntry]:
    target = safe_path(path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Directory not found")
    if not target.is_dir():
        raise HTTPException(status_code=400, detail="Not a directory")
    entries = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
        entries.append(
            FileEntry(
                name=item.name,
                is_dir=item.is_dir(),
                size=item.stat().st_size if item.is_file() else 0,
            )
        )
    return entries


@app.get("/api/files/read")
def read_file(path: str = Query(...)) -> dict:
    target = safe_path(path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="File not found")
    if not target.is_file():
        raise HTTPException(status_code=400, detail="Not a file")
    try:
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="Binary file cannot be read as text")
    return {"path": path, "content": content}


@app.post("/api/files/write")
def write_file(req: WriteRequest) -> dict:
    target = safe_path(req.path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(req.content, encoding="utf-8")
    return {"path": req.path, "size": len(req.content)}


@app.post("/api/files/mkdir")
def mkdir(req: MkdirRequest) -> dict:
    target = safe_path(req.path)
    if target.exists():
        raise HTTPException(status_code=409, detail="Already exists")
    target.mkdir(parents=True, exist_ok=True)
    return {"path": req.path}


@app.delete("/api/files")
def delete_file(path: str = Query(...)) -> dict:
    target = safe_path(path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    if target.is_dir():
        shutil.rmtree(target)
    else:
        target.unlink()
    return {"deleted": path}


@app.post("/api/files/rename")
def rename_file(req: RenameRequest) -> dict:
    target = safe_path(req.path)
    if not target.exists():
        raise HTTPException(status_code=404, detail="Not found")
    new_path = target.parent / req.new_name
    if new_path.exists():
        raise HTTPException(status_code=409, detail="Target already exists")
    target.rename(new_path)
    parent = req.path.rsplit("/", 1)[0] if "/" in req.path else ""
    new_full = f"{parent}/{req.new_name}" if parent else req.new_name
    return {"old": req.path, "new": new_full}


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
