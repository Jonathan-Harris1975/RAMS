"""Typed RAMS GitHub REST adapter (never Git clone/push or arbitrary URL relay)."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from repo_mgmt.config import Settings

_URL = "https://sage.jonathan-harris.online/v1/egress/rams/github"
_OWNER = "Jonathan-Harris1975"
_REPOS = {f"{_OWNER}/AIMS", f"{_OWNER}/jonathan-harris-website"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_REP = re.compile(r"/repos/([^/]+/[^/]+)(/.*)")
_MAX = 4_194_304


def sage_github_configured(cfg: Settings) -> bool:
    token = cfg.rams_github_egress_caller_token
    return bool(_TOKEN.fullmatch(token)
                and token != (cfg.github_token_value or "")
                and all(token != str(getattr(cfg, name, "") or "").strip()
                        for name in type(cfg).model_fields
                        if name != "rams_github_egress_caller_token"
                        and any(s in name for s in ("token", "secret", "api_key", "access_key"))))


def _typed(method: str, path: str, params: dict[str, Any] | None, body: Any) -> dict[str, Any]:
    """Translate only the current call-site shapes, never relay paths upstream."""
    u = urlsplit(path)
    if u.scheme or u.netloc or u.fragment or not (match := _REP.fullmatch(u.path)):
        raise ValueError("SAGE GitHub path denied")
    repo, tail = match.groups()
    if repo not in _REPOS:
        raise ValueError("SAGE GitHub repository denied")
    pairs = parse_qsl(u.query, keep_blank_values=True, strict_parsing=True)
    if len(dict(pairs)) != len(pairs) or (pairs and params):
        raise ValueError("SAGE GitHub query denied")
    q = dict(pairs) if not params else {k: str(v) for k, v in params.items()}
    operation = ""
    a: dict[str, Any] = {}
    if method == "GET" and body is None:
        if tail == "/pulls" and set(q) in ({"state", "head", "per_page"}, {"state", "head", "base", "per_page"}) and q.get("per_page") == "10" and q["head"].startswith(_OWNER + ":"):
            operation, a = "pull_list", {"state": q["state"], "head": q["head"].split(":", 1)[1], "base": q.get("base")}
        elif (m := re.fullmatch(r"/pulls/(\d+)(/files)?", tail)):
            if m.group(2) and q == {"per_page": "100"}:
                operation, a = "pull_files", {"number": int(m.group(1))}
            elif not m.group(2) and not q:
                operation, a = "pull_get", {"number": int(m.group(1))}
        elif (m := re.fullmatch(r"/(pulls)/(\d+)/reviews|/(issues)/(\d+)/comments", tail)) and set(q) == {"per_page", "page"} and q["per_page"] == "100":
            operation, a = ("pull_reviews" if m.group(1) else "issue_comments"), {"number": int(m.group(2) or m.group(4)), "page": int(q["page"])}
        elif tail == "/commits/main" and not q:
            operation = "commit_main"
        elif (m := re.fullmatch(r"/git/ref/heads/(rms-qa/(?:website|seo-aeo-geo|mobile-ux|on-brand|content)/\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z(?:-[a-f0-9]{64})?)", tail)) and not q:
            operation, a = "qa_ref", {"branch": m.group(1)}
        elif (m := re.fullmatch(r"/compare/([a-f0-9]{40})\.\.\.([a-f0-9]{40})", tail)) and not q:
            operation, a = "compare", {"base": m.group(1), "head": m.group(2)}
        elif (m := re.fullmatch(r"/actions/workflows/([^/]+)/runs", tail)) and set(q) == {"head_sha", "per_page"} and q["per_page"] == "100":
            operation, a = "workflow_runs", {"workflow": m.group(1), "sha": q["head_sha"]}
        elif tail == "/deployments" and q == {"environment": "production-zeroth-kara/aims", "per_page": "100"}:
            operation = "deployments"
        elif (m := re.fullmatch(r"/deployments/(\d+)/statuses", tail)) and q == {"per_page": "10"}:
            operation, a = "deployment_statuses", {"id": int(m.group(1))}
    elif method == "POST" and not q and isinstance(body, dict):
        if tail == "/dispatches" and set(body) == {"event_type", "client_payload"} and body["event_type"] == "rams-audit-remediation":
            client_payload = body["client_payload"]
            if isinstance(client_payload, dict) and set(client_payload) == {"plan_key", "repository"} and client_payload["repository"] == repo:
                operation, a = "dispatch", {"plan_key": client_payload["plan_key"]}
        elif tail == "/pulls" and set(body) == {"title", "head", "base", "body", "maintainer_can_modify", "draft"} and body["draft"] is False and body["maintainer_can_modify"] is True:
            operation, a = "pull_create", {key: body[key] for key in ("title", "head", "base", "body")}
    if not operation or unquote(repo) != repo:
        raise ValueError("SAGE GitHub operation denied")
    return {"operation": operation, "repository": repo, "args": a}


def request(token: str, method: str, path: str, *, timeout: float, params: dict[str, Any] | None = None,
            body: Any = None, client: httpx.Client | None = None) -> httpx.Response:
    """Issue exactly one typed request. Any uncertain mutation stays uncertain."""
    if not _TOKEN.fullmatch(token):
        raise ValueError("SAGE GitHub identity denied")
    envelope = _typed(method, path, params, body)
    owns = client is None
    http = client or httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)
    try:
        with http.stream("POST", _URL, json=envelope, headers={"Authorization": f"Bearer {token}", "Accept-Encoding": "identity"}) as rsp:
            marker = rsp.headers.get("x-sage-github-result")
            op = envelope["operation"]
            expected = 204 if op == "dispatch" else 201 if op == "pull_create" else 200
            if rsp.status_code == 422 and op == "pull_create" and marker == "denied":
                return httpx.Response(422, json={"message": "SAGE GitHub create rejected"}, request=rsp.request)
            if rsp.status_code != expected or marker != "ok" or rsp.headers.get("content-encoding", "identity") != "identity":
                return httpx.Response(503, json={"message": "SAGE GitHub outcome uncertain or denied"}, request=rsp.request)
            raw = bytearray()
            for chunk in rsp.iter_bytes(chunk_size=65536):
                if len(raw) + len(chunk) > _MAX:
                    return httpx.Response(503, json={"message": "SAGE GitHub response exceeds limit"}, request=rsp.request)
                raw.extend(chunk)
            if expected == 204 and raw:
                return httpx.Response(503, json={"message": "SAGE GitHub invalid dispatch receipt"}, request=rsp.request)
            return httpx.Response(expected, content=bytes(raw), request=rsp.request)
    finally:
        if owns:
            http.close()
