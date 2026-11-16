"""Content-addressed file store (local volume now, S3 later behind the same two functions)."""
import hashlib
from pathlib import Path

from .config import settings

EXT = {"text/html": "html", "application/xhtml+xml": "html", "application/pdf": "pdf",
       "application/xml": "xml", "text/xml": "xml", "text/plain": "txt",
       "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put(data: bytes, content_type: str | None, kind: str = "snapshots") -> tuple[str, str]:
    """Store bytes once; returns (file_ref, raw_hash). Same bytes → same file."""
    h = sha256(data)
    ext = EXT.get((content_type or "").split(";")[0].strip(), "bin")
    ref = f"{kind}/{h[:2]}/{h}.{ext}"
    path = settings().files_dir / ref
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return ref, h


def get(ref: str) -> bytes:
    return (settings().files_dir / ref).read_bytes()


def path(ref: str) -> Path:
    return settings().files_dir / ref
