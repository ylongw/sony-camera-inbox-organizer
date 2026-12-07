from __future__ import annotations

import hashlib
from pathlib import Path


SAMPLE_CHUNK_BYTES = 64 * 1024
FULL_HASH_CHUNK_BYTES = 4 * 1024 * 1024


def quick_sample_digest(path: Path, size: int | None = None) -> bytes:
    """Fast O(1) sample hash of head + middle + tail 64 KiB slices."""
    file_size = path.stat().st_size if size is None else size
    digest = hashlib.blake2b(digest_size=32)
    digest.update(file_size.to_bytes(8, "big"))
    with path.open("rb") as stream:
        if file_size <= SAMPLE_CHUNK_BYTES * 3:
            digest.update(stream.read())
        else:
            digest.update(stream.read(SAMPLE_CHUNK_BYTES))
            stream.seek(file_size // 2 - SAMPLE_CHUNK_BYTES // 2)
            digest.update(stream.read(SAMPLE_CHUNK_BYTES))
            stream.seek(file_size - SAMPLE_CHUNK_BYTES)
            digest.update(stream.read(SAMPLE_CHUNK_BYTES))
    return digest.digest()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(FULL_HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def files_are_identical(first: Path, second: Path) -> bool:
    """Two-stage exact duplicate check: size -> O(1) sample digest -> full SHA-256."""
    size_a = first.stat().st_size
    size_b = second.stat().st_size
    if size_a != size_b:
        return False
    if quick_sample_digest(first, size_a) != quick_sample_digest(second, size_b):
        return False
    return sha256(first) == sha256(second)
