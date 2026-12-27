"""Content-addressed artifact storage. LocalStore works offline; S3Store targets any
S3-compatible bucket (AWS S3, Cloudflare R2, Backblaze B2, RunPod S3 volumes) via boto3."""
from __future__ import annotations
import hashlib, os, shutil
from .base import StorageAdapter, AdapterError


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class LocalStore(StorageAdapter):
    name = "local"

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def _p(self, key: str) -> str:
        # realpath, not abspath: a symlink inside the store must not escape it.
        root = os.path.realpath(self.root)
        p = os.path.realpath(os.path.join(root, key))
        if not p.startswith(root + os.sep):
            raise AdapterError("key escapes store root")
        return p

    def put(self, local_path, key=None):
        key = key or f"cas/{sha256_file(local_path)}{os.path.splitext(local_path)[1]}"
        dst = self._p(key)
        if not os.path.exists(dst):            # dedupe: identical content is stored once
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(local_path, dst)
        return key

    def get(self, key, local_path):
        shutil.copy2(self._p(key), local_path)
        return local_path

    def exists(self, key):
        return os.path.exists(self._p(key))

    def list(self, prefix=""):
        out = []
        for d, _, files in os.walk(self.root):
            for f in files:
                k = os.path.relpath(os.path.join(d, f), self.root)
                if k.startswith(prefix):
                    out.append(k)
        return sorted(out)


class S3Store(StorageAdapter):
    name = "s3"

    def __init__(self, bucket: str, endpoint_url: str | None = None, prefix: str = "outfitter/"):
        try:
            import boto3  # optional dependency
        except ImportError as e:
            raise AdapterError("pip install boto3 to use S3Store") from e
        self.s3 = boto3.client("s3", endpoint_url=endpoint_url)  # creds from standard AWS chain
        self.bucket, self.prefix = bucket, prefix

    def put(self, local_path, key=None):
        key = key or f"cas/{sha256_file(local_path)}{os.path.splitext(local_path)[1]}"
        if not self.exists(key):
            self.s3.upload_file(local_path, self.bucket, self.prefix + key)
        return key

    def get(self, key, local_path):
        self.s3.download_file(self.bucket, self.prefix + key, local_path)
        return local_path

    def exists(self, key):
        try:
            self.s3.head_object(Bucket=self.bucket, Key=self.prefix + key)
            return True
        except Exception as e:
            # Auth/permission errors are not "missing": surfacing beats re-upload loops.
            code = getattr(getattr(e, "response", {}), "get", lambda *a: None)("Error", {})
            if isinstance(code, dict) and code.get("Code") not in ("404", "NoSuchKey", "NotFound"):
                raise AdapterError(f"S3 exists check failed: {e}") from e
            return False

    def list(self, prefix=""):
        r = self.s3.list_objects_v2(Bucket=self.bucket, Prefix=self.prefix + prefix)
        return [o["Key"][len(self.prefix):] for o in r.get("Contents", [])]
