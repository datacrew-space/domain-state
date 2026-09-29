#!/usr/bin/env python3
# VENDORED from jaewilson07/datacrew-site scripts/scan-artifact-secrets.py — the canonical copy.
# Do not edit here: change it there, then copy it across (ADR-038).
"""Refuse to publish a package artifact that carries a credential (ADR-038).

    scripts/scan-artifact-secrets.py <artifact> [<artifact> ...]

Everything under /packages/ outside /packages/private/ is served anonymously,
and a published version is immutable (If-None-Match), so a wheel or tarball
that accidentally bundles a private key, a .env file or a live token cannot be
quietly replaced — it has to be caught before upload. This opens each archive
(.whl as zip, .tgz / .tar.gz as tar; anything else is scanned as one file) and
fails on:

  - member names that are credential files (.env*, *.pem, *.key, id_rsa*, ...)
  - content matching a private-key PEM header or a known token shape

Exit 0 = clean, 1 = findings (printed as <artifact>:<member>: <rule>, never the
matched text), 2 = usage / unreadable archive. Stdlib only, so it runs on any
runner with python3. r2-publish.sh calls it before every upload; each source
repo vendors this file under .github/scripts/ (canonical copy: this one).
"""

from __future__ import annotations

import re
import sys
import tarfile
import zipfile
from pathlib import PurePosixPath

CONTENT_RULES: list[tuple[str, re.Pattern[bytes]]] = [
    ("private-key PEM", re.compile(rb"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("AWS access key id", re.compile(rb"\bAKIA[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(rb"\bgh[pousr]_[A-Za-z0-9]{36}\b")),
    ("GitHub fine-grained PAT", re.compile(rb"\bgithub_pat_[A-Za-z0-9_]{40,}")),
    ("Anthropic/OpenAI key", re.compile(rb"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}")),
    ("Slack token", re.compile(rb"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("dc_ access token", re.compile(rb"\bdc_eyJ[A-Za-z0-9_-]{10,}")),
]

NAME_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("dotenv file", re.compile(r"(^|/)\.env(\.[^/]*)?$")),
    ("key/cert file", re.compile(r"\.(pem|key|p12|pfx|jks)$", re.IGNORECASE)),
    ("ssh private key", re.compile(r"(^|/)id_(rsa|dsa|ecdsa|ed25519)$")),
    ("netrc / pypirc / npmrc", re.compile(r"(^|/)\.(netrc|pypirc|npmrc)$")),
]

MAX_MEMBER_BYTES = 50 * 1024 * 1024


def err(line: str) -> None:
    sys.stderr.write(f"{line}\n")


def scan_blob(label: str, name: str, data: bytes) -> list[str]:
    hits = [rule for rule, rx in NAME_RULES if rx.search(name)]
    hits += [rule for rule, rx in CONTENT_RULES if rx.search(data)]
    return [f"{label}:{name}: {rule}" for rule in hits]


def members(path: str):
    if path.endswith((".whl", ".zip")):
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > MAX_MEMBER_BYTES:
                    continue
                yield info.filename, zf.read(info)
    elif path.endswith((".tgz", ".tar.gz")):
        with tarfile.open(path, "r:gz") as tf:
            for info in tf:
                if not info.isfile() or info.size > MAX_MEMBER_BYTES:
                    continue
                f = tf.extractfile(info)
                if f is not None:
                    yield info.name, f.read()
    else:
        with open(path, "rb") as fh:
            yield PurePosixPath(path).name, fh.read()


def main(argv: list[str]) -> int:
    if not argv:
        err("usage: scan-artifact-secrets.py <artifact> [<artifact> ...]")
        return 2
    findings: list[str] = []
    for path in argv:
        try:
            for name, data in members(path):
                findings += scan_blob(path, name, data)
        except (OSError, zipfile.BadZipFile, tarfile.TarError) as exc:
            err(f"scan-artifact-secrets: cannot read {path}: {exc}")
            return 2
    for line in findings:
        err(f"scan-artifact-secrets: {line}")
    if findings:
        err("scan-artifact-secrets: refusing to publish — remove the file(s) above.")
        return 1
    sys.stdout.write(f"scan-artifact-secrets: {len(argv)} artifact(s) clean\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
