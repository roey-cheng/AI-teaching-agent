"""Offline token measurement. Downloading resources is an explicit preparation step."""

from __future__ import annotations

from functools import lru_cache
from importlib.metadata import version
from pathlib import Path

from .chunk_schema import stable_id
from .common import ImportProblem, digest_file, safe_source

MODEL = "Qwen/Qwen3-Embedding-0.6B"
REVISION = "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3"
PACKAGE_VERSION = "0.23.3"
TOKENIZER_SHA256 = "def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a"
RESOURCE_URL = f"https://huggingface.co/{MODEL}/resolve/{REVISION}/tokenizer.json"


def tokenizer_metadata(path: Path) -> dict:
    sha = digest_file(path)
    if sha != TOKENIZER_SHA256:
        raise ImportProblem("tokenizer_resource_hash_mismatch")
    return {
        "model": MODEL,
        "revision": REVISION,
        "tokenizer_sha256": sha,
        "package_version": PACKAGE_VERSION,
        "path": "tokenizer/tokenizer.json",
        "add_special_tokens": True,
        "fingerprint": stable_id("tok", MODEL, REVISION, sha, PACKAGE_VERSION, True),
    }


def load_tokenizer(metadata: dict, *, base_dir: Path | None = None):
    """Validate local resources and return count(text), with no network/model weights."""
    from tokenizers import Tokenizer

    if (
        metadata.get("model") != MODEL
        or metadata.get("revision") != REVISION
        or metadata.get("package_version") != PACKAGE_VERSION
        or version("tokenizers") != PACKAGE_VERSION
        or metadata.get("add_special_tokens", True) is not True
    ):
        raise ImportProblem("tokenizer_version_mismatch")
    path = (
        safe_source(base_dir, metadata["path"]) if base_dir is not None else Path(metadata["path"])
    )
    if not path.is_file() or path.is_symlink():
        raise ImportProblem("tokenizer_resource_missing")
    expected = tokenizer_metadata(path)
    if any(metadata.get(key) != expected[key] for key in ("tokenizer_sha256", "fingerprint")):
        raise ImportProblem("tokenizer_resource_hash_mismatch")
    tokenizer = Tokenizer.from_file(str(path))
    tokenizer.no_truncation()
    tokenizer.no_padding()

    @lru_cache(maxsize=8192)
    def count(text: str) -> int:
        return len(tokenizer.encode(text, add_special_tokens=True).ids)

    return count
