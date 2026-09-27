"""Brownfield black-box audit of an OpenAPI 3.x document against the spec's conformance levels.

Works from the document alone, so any API (TypeScript, Go, a legacy FastAPI app) can be checked.
It reports what the contract shows, not what the server does: see the false-positive notes on each check.

    python -m domain_state.audit <openapi.json | https://host/openapi.json>
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from dataclasses import dataclass, field
from typing import Any

LEVELS = ("L0", "L1", "L2", "L3")
_MUTATIONS = ("post", "put", "patch", "delete")
_METHODS = ("get", "put", "post", "delete", "patch")
_OP_ID_NAMES = {"op_id", "opid", "idempotency-key", "idempotency_key", "idempotencykey", "x-idempotency-key"}
_VERSION_NAMES = {"if-match", "base_version", "baseversion", "expected_version", "expectedversion", "etag"}
_INDEX_PARAMS = {"index", "idx", "position", "pos", "i", "n", "offset", "line_index", "row"}
_SUCCESS = ("200", "201", "202", "2XX", "default")
_WHOLE_OBJECT_REQUIRED = 6
_FIX_HINTS = {
    "R13/R17": "Require an Idempotency-Key header (or op_id body field) on every mutation.",
    "R12": "Replace the whole-object write with item-level update/verb ops that send only changed fields.",
    "R15": "Send the aggregate version as If-Match or base_version on updates; answer 428/409 when missing or stale.",
    "api-contracts": "Declare a response model for the success status so clients and tools get a typed schema.",
    "R25": "Return one shared error envelope {error: {code, message, retryable, ...}} on every 4xx.",
    "R26": "Add GET /{id}/outline, a small id/title/status/count view of the aggregate.",
    "R20": "Add GET /{id}/changes?since_version=N and GET /{id}/history backed by an op log.",
    "R2": "Address items by server-minted id ({item_id}), never by list index or position.",
    "R11": "Give item DELETE a soft counterpart (archive/dismiss/restore verb) and reserve hard delete for owners.",
    "R22-R24": "Declare a security scheme and enforce ownership/role checks in one operation layer.",
    "R33": "Regenerate the surface from the domain definition to stay conformant.",
}


@dataclass(frozen=True)
class Finding:
    rule: str
    level: str
    severity: str  # high | medium | low | info
    evidence: str
    message: str
    fix: str


@dataclass
class AuditReport:
    findings: list[Finding] = field(default_factory=list)
    generated: dict[str, Any] | None = None

    @property
    def by_level(self) -> dict[str, list[Finding]]:
        return {lv: [f for f in self.findings if f.level == lv and f.severity != "info"] for lv in LEVELS}

    @property
    def level(self) -> str:
        """Highest level fully met: every level up to it has no non-info findings."""
        reached = "below L0"
        for lv, found in self.by_level.items():
            if found:
                break
            reached = lv
        return reached

    def to_markdown(self) -> str:
        lines = [f"Level reached: {self.level}", ""]
        if self.generated is not None:
            lines += [f"Generated surface (`x-domain-state`): {json.dumps(self.generated)}", ""]
        lines += ["| Rule | Level | Severity | Evidence | Fix |", "|---|---|---|---|---|"]
        for f in self.findings:
            cells = [f.rule, f.level, f.severity, f"`{f.evidence}` {f.message}", f.fix]
            lines.append("| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |")
        return "\n".join(lines) + "\n"


class _Doc:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec

    def resolve(self, node: Any, depth: int = 0) -> Any:
        while isinstance(node, dict) and "$ref" in node and depth < 20:
            target: Any = self.spec
            for part in str(node["$ref"]).lstrip("#/").split("/"):
                target = target.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(target, dict) else {}
            node, depth = target, depth + 1
        return node

    @staticmethod
    def ref_name(node: Any) -> str | None:
        if isinstance(node, dict) and isinstance(node.get("$ref"), str):
            return node["$ref"].rsplit("/", 1)[-1]
        return None

    def properties(self, schema: Any, depth: int = 0) -> dict[str, Any]:
        schema = self.resolve(schema)
        if not isinstance(schema, dict) or depth > 6:
            return {}
        props = dict(schema.get("properties") or {})
        for key in ("allOf", "oneOf", "anyOf"):
            for sub in schema.get(key) or []:
                props.update(self.properties(sub, depth + 1))
        return props

    def required(self, schema: Any, depth: int = 0) -> set[str]:
        schema = self.resolve(schema)
        if not isinstance(schema, dict) or depth > 6:
            return set()
        req = set(schema.get("required") or [])
        for sub in schema.get("allOf") or []:
            req |= self.required(sub, depth + 1)
        return req

    def body_schema(self, op: dict[str, Any]) -> Any:
        body = self.resolve(op.get("requestBody") or {})
        content = body.get("content") or {}
        media = content.get("application/json") or next(iter(content.values()), None)
        return media.get("schema") if isinstance(media, dict) else None

    def response_schema(self, response: Any) -> Any:
        response = self.resolve(response)
        content = (response or {}).get("content") or {}
        media = content.get("application/json") or next(iter(content.values()), None)
        return media.get("schema") if isinstance(media, dict) else None


def _params(doc: _Doc, path_item: dict[str, Any], op: dict[str, Any]) -> list[dict[str, Any]]:
    raw = list(path_item.get("parameters") or []) + list(op.get("parameters") or [])
    return [p for p in (doc.resolve(r) for r in raw) if isinstance(p, dict)]


def _placeholders(path: str) -> list[str]:
    return re.findall(r"\{([^}]+)\}", path)


def _is_item_path(path: str) -> bool:
    return path.rstrip("/").endswith("}")


def audit_openapi(spec: dict[str, Any]) -> AuditReport:
    doc = _Doc(spec)
    report = AuditReport()
    add = report.findings.append

    def finding(rule: str, level: str, severity: str, evidence: str, message: str) -> None:
        add(Finding(rule, level, severity, evidence, message, _FIX_HINTS.get(rule, "")))

    paths: dict[str, Any] = spec.get("paths") or {}
    ops: list[tuple[str, str, dict[str, Any], dict[str, Any]]] = []
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        for method in _METHODS:
            if isinstance(item.get(method), dict):
                ops.append((path, method, item, item[method]))

    extension = spec.get("x-domain-state") or (spec.get("info") or {}).get("x-domain-state")
    if extension is not None:
        report.generated = extension if isinstance(extension, dict) else {"value": extension}
        claimed = report.generated.get("level", "unstated")
        finding(
            "R33",
            "L3",
            "info",
            "x-domain-state",
            f"document declares a generated surface (level {claimed}); verify by regenerating",
        )

    get_names: dict[str, set[str]] = {}
    for path, method, _item, op in ops:
        if method == "get":
            for code in ("200", "201"):
                name = doc.ref_name(doc.response_schema((op.get("responses") or {}).get(code)))
                if name:
                    get_names.setdefault(path, set()).add(name.lower())

    envelope_used = False
    for path, method, item, op in ops:
        label = f"{method.upper()} {path}"
        params = _params(doc, item, op)
        param_names = {str(p.get("name", "")).lower() for p in params}
        body = doc.body_schema(op)
        body_props = {k.lower() for k in doc.properties(body)}

        if method in _MUTATIONS and not _lock_control(op) and not ((param_names | body_props) & _OP_ID_NAMES):
            finding("R13/R17", "L1", "high", label, "mutation has no op_id / Idempotency-Key parameter or body field")

        if method in ("put", "patch") and body is not None:
            whole = _whole_aggregate(doc, path, body, get_names)
            if whole:
                finding("R12", "L0", "high", label, f"{method.upper()} body looks like the whole aggregate ({whole})")

        if method in ("put", "patch") and not ((param_names | body_props) & _VERSION_NAMES):
            finding("R15", "L0", "high", label, "update has no If-Match / base_version precondition")

        problem = _success_problem(doc, method, op)
        if problem:
            finding("api-contracts", "L0", "medium", label, problem)

        bare_seen: set[str] = set()
        for code, response in (op.get("responses") or {}).items():
            if not (str(code).startswith("4") or str(code) == "default"):
                continue
            schema = doc.response_schema(response)
            kind = _error_kind(doc, schema)
            if kind == "envelope":
                envelope_used = True
            elif kind in ("string", "detail") and kind not in bare_seen and str(code) != "default":
                bare_seen.add(kind)
                what = "a bare string" if kind == "string" else "a bare `detail` string"
                finding("R25", "L0", "medium", label, f"{code} response is declared as {what}, not the error envelope")

        for name in _placeholders(path):
            if name.lower() in _INDEX_PARAMS:
                finding("R2", "L0", "high", label, f"item addressed by list position via {{{name}}}, not by id")

        if method == "delete" and _is_item_path(path) and not _has_soft_delete(paths, path, op):
            finding("R11", "L1", "medium", label, "item DELETE with no archive/dismiss/restore verb alongside")

    mutating = [o for o in ops if o[1] in _MUTATIONS]
    if mutating and not envelope_used:
        finding("R25", "L0", "high", "(document)", "no shared error envelope schema found on any 4xx response")

    if mutating:
        suffixes = {p.rstrip("/").rsplit("/", 1)[-1].lower() for p in paths}
        if "outline" not in suffixes:
            finding("R26", "L3", "low", "(document)", "no GET .../outline route")
        for name in ("changes", "history"):
            if name not in suffixes:
                finding("R20" if name == "changes" else "R26", "L1", "medium", "(document)", f"no GET .../{name} route")

    has_scheme = bool((spec.get("components") or {}).get("securitySchemes")) or bool(spec.get("security"))
    if not has_scheme:
        finding("R22-R24", "L2", "medium", "(document)", "no security schemes declared; docs and openapi may be open")
    for path in paths:
        if path.rstrip("/") in ("/docs", "/redoc", "/openapi.json") and not has_scheme:
            finding("R22-R24", "L2", "low", path, "documentation route listed without any declared security")

    return report


def _lock_control(op: dict[str, Any]) -> bool:
    """A turn-lock route (R17b) declared as such: it writes no aggregate state, so it needs no op_id.
    A brownfield document can claim this too; the claim is visible in the document for a reviewer."""
    ext = op.get("x-domain-state")
    return isinstance(ext, dict) and ext.get("op") == "turn"


def _whole_aggregate(doc: _Doc, path: str, body: Any, get_names: dict[str, set[str]]) -> str | None:
    name = doc.ref_name(body)
    candidates = set(get_names.get(path, set()))
    parent = path.rstrip("/").rsplit("/", 1)[0]
    candidates |= get_names.get(parent, set())
    if name and any(name.lower() == c or name.lower().endswith(c) for c in candidates):
        return f"schema {name} matches the resource's read model"
    required = doc.required(body)
    if len(required) >= _WHOLE_OBJECT_REQUIRED:
        return f"{len(required)} required fields"
    return None


def _success_problem(doc: _Doc, method: str, op: dict[str, Any]) -> str | None:
    responses = op.get("responses") or {}
    if method == "delete" and "204" in responses:
        return None
    ok = [(c, r) for c, r in responses.items() if str(c) in _SUCCESS]
    if not ok:
        return None if any(str(c).startswith("2") for c in responses) else "no success response declared"
    for _code, response in ok:
        schema = doc.resolve(doc.response_schema(response))
        if (
            isinstance(schema, dict)
            and schema
            and (schema.keys() - {"type", "description", "title"} or schema.get("type") not in (None, "object"))
        ):
            return None
    return "success response has no typed schema (missing response_model)"


def _error_kind(doc: _Doc, schema: Any) -> str:
    """One of: none, envelope, string, detail, other."""
    resolved = doc.resolve(schema)
    if not isinstance(resolved, dict) or not resolved:
        return "none"
    if resolved.get("type") == "string":
        return "string"
    props = doc.properties(resolved)
    error = doc.resolve(props.get("error")) if "error" in props else None
    if error is not None and {"code", "message"} <= set(doc.properties(error)):
        return "envelope"
    if {"code", "message"} <= set(props):
        return "envelope"
    detail = doc.resolve(props.get("detail")) if "detail" in props else None
    if detail is not None and set(props) == {"detail"} and isinstance(detail, dict) and detail.get("type") != "array":
        return "detail"
    return "other"


def _has_soft_delete(paths: dict[str, Any], delete_path: str, op: dict[str, Any]) -> bool:
    """True when the same resource family (paths under the item's parent) names an archive/dismiss/restore verb."""
    words = ("archive", "dismiss", "restore", "verdict")
    family = delete_path.rstrip("/").rsplit("/", 1)[0]
    if any(w in str(op.get("operationId", "")).lower() for w in words):
        return True
    for other, item in paths.items():
        if not other.startswith(family) or not isinstance(item, dict):
            continue
        if any(w in other.lower() for w in words):
            return True
        for method in _METHODS:
            candidate = item.get(method)
            if isinstance(candidate, dict) and any(w in str(candidate.get("operationId", "")).lower() for w in words):
                return True
    return False


def _load(source: str) -> dict[str, Any]:
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=30) as response:
            return json.load(response)
    with open(source, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m domain_state.audit", description=__doc__)
    parser.add_argument("source", help="path or URL of an OpenAPI 3.x JSON document")
    args = parser.parse_args(argv)
    report = audit_openapi(_load(args.source))
    sys.stdout.write(report.to_markdown())
    return 0 if report.level == "L3" else 1


if __name__ == "__main__":
    raise SystemExit(main())
