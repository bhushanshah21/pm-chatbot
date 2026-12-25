"""Where landed files are kept: one immutable copy per SHA-256.

LocalBlobStore keeps them in a folder (tests, demos, a single machine).
AzureBlobStore writes to the private raw-documents container with the
pipeline's managed identity, never overwriting (If-None-Match: *); the
container's versioning and immutability policy (infra/modules/storage.bicep)
do the rest. Both hand the parser a local file to read.
"""

from __future__ import annotations

import hashlib
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path


class BlobError(Exception):
    pass


class LocalBlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, sha256: str) -> Path:
        return self.root / sha256[:2] / f"{sha256}.pdf"

    def put(self, sha256: str, data: bytes) -> str:
        if hashlib.sha256(data).hexdigest() != sha256:
            raise BlobError("content does not match its hash")
        path = self._path(sha256)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            tmp.replace(path)
        return path.resolve().as_uri()

    @contextmanager
    def local_file(self, sha256: str, blob_uri: str | None = None):
        path = self._path(sha256)
        if not path.exists():
            raise BlobError(f"no copy of {sha256}")
        yield path


class AzureBlobStore:
    """Block blobs in one container, named <sha256>.pdf. token() returns an
    Entra token for https://storage.azure.com (e.g. ManagedIdentityToken with
    that resource)."""

    API_VERSION = "2023-11-03"

    def __init__(self, account_url: str, container: str, token, timeout: float = 120):
        self.base = f"{account_url.rstrip('/')}/{container}"
        self.token, self.timeout = token, timeout

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token()}", "x-ms-version": self.API_VERSION}

    def put(self, sha256: str, data: bytes) -> str:
        if hashlib.sha256(data).hexdigest() != sha256:
            raise BlobError("content does not match its hash")
        url = f"{self.base}/{sha256}.pdf"
        headers = {**self._headers(), "x-ms-blob-type": "BlockBlob", "If-None-Match": "*",
                   "Content-Type": "application/pdf", "x-ms-meta-sha256": sha256}
        req = urllib.request.Request(url, data=data, method="PUT", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout):
                pass
        except urllib.error.HTTPError as exc:
            if exc.code != 409:       # 409 BlobAlreadyExists: same name means same bytes
                raise BlobError(f"blob upload failed ({exc.code})") from None
        return url

    @contextmanager
    def local_file(self, sha256: str, blob_uri: str | None = None):
        req = urllib.request.Request(blob_uri or f"{self.base}/{sha256}.pdf", headers=self._headers())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = r.read()
        except urllib.error.HTTPError as exc:
            raise BlobError(f"blob download failed ({exc.code})") from None
        if hashlib.sha256(data).hexdigest() != sha256:
            raise BlobError("stored copy does not match its hash")
        with tempfile.TemporaryDirectory(prefix="pm-advisor-blob-") as tmp:
            path = Path(tmp) / f"{sha256}.pdf"
            path.write_bytes(data)
            yield path


class BlobPdfStore:
    """The review screen's view of landed copies: path_for(source_uri, sha256)
    finds the copy by its hash, whatever the file is called in SharePoint now."""

    def __init__(self, root: Path):
        self.blobs = LocalBlobStore(root)
        self._checked: set[str] = set()

    def path_for(self, source_uri: str, sha256: str) -> Path | None:
        path = self.blobs._path(sha256)
        if not path.is_file():
            return None
        if sha256 not in self._checked:
            if hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
                return None
            self._checked.add(sha256)
        return path
