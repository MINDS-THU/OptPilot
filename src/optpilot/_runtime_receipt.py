"""Allowlisted observations made by the executing Python worker, never its client.

No environment-variable values, host/user names, interpreter paths, package
locations, direct_url metadata or credentials are collected. Distribution names
and versions are bounded metadata, not a lockfile or proof of loaded code.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
import hashlib
from importlib import metadata
import json
from pathlib import Path
import platform
import re
import sys

MAX_DISTRIBUTIONS = 256
_PACKAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}\Z")
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+!-]{0,159}\Z")


def capture(*, origin, core_version, role, worker_path):
    packages, omitted = {}, False
    try:
        for index, distribution in enumerate(metadata.distributions()):
            if index >= MAX_DISTRIBUTIONS:
                omitted = True
                break
            name, version = distribution.metadata.get("Name", ""), distribution.version or ""
            if _PACKAGE.fullmatch(name) and _VERSION.fullmatch(version):
                key = re.sub(r"[-_.]+", "-", name.lower())
                if key in packages and packages[key] != version:
                    omitted = True
                packages[key] = version
            else:
                omitted = True
    except Exception:
        # Broken third-party package metadata should mark an incomplete
        # observation, not prevent the evaluator from starting.
        omitted = True
    receipt = {
        "schema": "optpilot.runtime-receipt.v1",
        "origin": origin,
        "role": role,
        "capturedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "core": {
            "version": str(core_version)[:80],
            "delivery": "bundled-worker",
            "workerSha256": hashlib.sha256(Path(worker_path).read_bytes()).hexdigest(),
        },
        "python": {"implementation": platform.python_implementation(), "version": platform.python_version()},
        "platform": {
            "system": platform.system(),
            "release": platform.release()[:160],
            "machine": platform.machine()[:80],
        },
        "environment": {
            "isolated": bool(sys.flags.isolated),
            "utf8Mode": bool(sys.flags.utf8_mode),
            "virtualenv": sys.prefix != sys.base_prefix,
        },
        "dependencies": {
            "scope": "installed-distribution-metadata",
            "limit": MAX_DISTRIBUTIONS,
            "incomplete": omitted,
            "versions": dict(sorted(packages.items())),
        },
    }
    payload = json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    receipt["id"] = "runtime:sha256:" + hashlib.sha256(payload).hexdigest()
    return receipt


def validate(receipt, *, origin=None):
    """Reject corrupted or unexpected worker receipts before persisting them."""
    if not isinstance(receipt, dict) or receipt.get("schema") != "optpilot.runtime-receipt.v1":
        raise ValueError("Invalid runtime receipt schema.")
    if set(receipt) != {
        "schema",
        "origin",
        "role",
        "capturedAt",
        "core",
        "python",
        "platform",
        "environment",
        "dependencies",
        "id",
    }:
        raise ValueError("Unexpected runtime receipt fields.")
    if receipt.get("origin") not in ("local-python", "ssh-python") or (
        origin and receipt["origin"] != origin
    ):
        raise ValueError("Unexpected runtime receipt origin.")

    def mapping(value, keys):
        if not isinstance(value, dict) or set(value) != set(keys):
            raise ValueError("Unexpected runtime receipt metadata fields.")
        return value

    def text(value, pattern):
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            raise ValueError("Invalid runtime receipt metadata value.")

    if receipt["role"] not in ("evaluate", "generate"):
        raise ValueError("Invalid runtime receipt worker role.")
    text(receipt["capturedAt"], r"[0-9T:.+\-]{20,40}")
    try:
        captured = datetime.fromisoformat(receipt["capturedAt"])
        if captured.utcoffset() != timedelta(0):
            raise ValueError("Runtime receipt timestamp must be UTC.")
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid runtime receipt timestamp.") from error
    core = mapping(receipt["core"], ("version", "delivery", "workerSha256"))
    text(core["version"], r"[A-Za-z0-9][A-Za-z0-9_.+!\-]{0,79}")
    if core["delivery"] != "bundled-worker":
        raise ValueError("Invalid runtime receipt Core delivery.")
    text(core["workerSha256"], r"[0-9a-f]{64}")
    python = mapping(receipt["python"], ("implementation", "version"))
    text(python["implementation"], r"[A-Za-z][A-Za-z0-9_.\-]{0,39}")
    text(python["version"], r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,5}")
    system = mapping(receipt["platform"], ("system", "release", "machine"))
    text(system["system"], r"[A-Za-z0-9_.\-]{1,40}")
    text(system["release"], r"[A-Za-z0-9_.+ #()~\-]{0,160}")
    text(system["machine"], r"[A-Za-z0-9_.\-]{0,80}")
    environment = mapping(receipt["environment"], ("isolated", "utf8Mode", "virtualenv"))
    if any(type(value) is not bool for value in environment.values()):
        raise ValueError("Invalid runtime receipt environment flags.")
    dependencies = mapping(receipt["dependencies"], ("scope", "limit", "incomplete", "versions"))
    if (
        dependencies["scope"] != "installed-distribution-metadata"
        or type(dependencies["limit"]) is not int
        or dependencies["limit"] != MAX_DISTRIBUTIONS
        or type(dependencies["incomplete"]) is not bool
    ):
        raise ValueError("Invalid runtime receipt dependency scope.")
    packages = dependencies["versions"]
    if not isinstance(packages, dict) or len(packages) > MAX_DISTRIBUTIONS:
        raise ValueError("Invalid runtime receipt dependency inventory.")
    for name, version in packages.items():
        text(name, r"[a-z0-9][a-z0-9\-]{0,159}")
        text(version, _VERSION.pattern)
    expected = receipt.get("id")
    try:
        payload = json.dumps(
            {key: value for key, value in receipt.items() if key != "id"},
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    except (ValueError, TypeError) as error:
        raise ValueError("Invalid runtime receipt values.") from error
    if len(payload) > 128 * 1024 or expected != "runtime:sha256:" + hashlib.sha256(payload).hexdigest():
        raise ValueError("Invalid runtime receipt identity or size.")
    return receipt


def attach(record, receipt, *, origin):
    """An accepted receipt is immutable, including after remote reconnection."""
    validate(receipt, origin=origin)
    if "runtimeReceipt" in record and record["runtimeReceipt"] != receipt:
        raise ValueError("The worker runtime receipt changed for the same execution attempt.")
    record["runtimeReceipt"] = receipt
