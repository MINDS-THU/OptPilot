"""Stable content hashing shared by active experiments and retained runtimes.

Hash domains and canonical JSON bytes are persisted contracts.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any


_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


def canonical_json_bytes(value: Any) -> bytes:
    """Encode JSON deterministically for identity and request hashing."""

    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def request_digest(value: Any) -> str:
    return hashlib.sha256(b"optpilot/request/v1\0" + canonical_json_bytes(value)).hexdigest()


def _domain_digest(domain: bytes, payload: bytes) -> str:
    return hashlib.sha256(domain + b"\0" + payload).hexdigest()


@dataclass(frozen=True, order=True)
class BlobRef:
    digest: str

    def __post_init__(self) -> None:
        if not _DIGEST_RE.fullmatch(self.digest):
            raise ValueError("BlobRef digest must be 64 lowercase hexadecimal characters.")

    @classmethod
    def from_bytes(cls, payload: bytes) -> "BlobRef":
        return cls(_domain_digest(b"optpilot/blob/v1", payload))

    @classmethod
    def parse(cls, value: str) -> "BlobRef":
        prefix = "blob:sha256:"
        if not isinstance(value, str) or not value.startswith(prefix):
            raise ValueError(f"Invalid blob ref: {value!r}.")
        return cls(value[len(prefix) :])

    def __str__(self) -> str:
        return f"blob:sha256:{self.digest}"
