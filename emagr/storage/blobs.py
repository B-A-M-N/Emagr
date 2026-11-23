"""Content-addressed immutable blob store. Large binaries never enter metadata rows."""
from __future__ import annotations

from pathlib import Path

from ..core.errors import NotFound
from ..core.validation import DecodedImage


class BlobStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, blob_id: str, kind: str, ext: str) -> Path:
        directory = self.root / kind / blob_id[:2]
        directory.mkdir(parents=True, exist_ok=True)
        return directory / f"{blob_id}{ext}"

    def put(self, decoded: DecodedImage, *, kind: str) -> str:
        blob_id = decoded.sha256
        path = self.path_for(blob_id, kind, decoded.ext)
        if not path.exists():
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_bytes(decoded.raw)
            tmp.replace(path)
        return blob_id

    def read(self, blob_id: str, *, kind: str, ext: str) -> bytes:
        path = self.root / kind / blob_id[:2] / f"{blob_id}{ext}"
        if not path.is_file():
            raise NotFound("blob not found")
        return path.read_bytes()

    def path(self, blob_id: str, kind: str, ext: str) -> Path:
        path = self.root / kind / blob_id[:2] / f"{blob_id}{ext}"
        if not path.is_file():
            raise NotFound("blob not found")
        return path
