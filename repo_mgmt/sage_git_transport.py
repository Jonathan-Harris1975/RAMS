"""Exact RAMS Git smart HTTPS transport. No provider credentials in RAMS.

Creation-only receive-pack is deliberately not equivalent to repeat branch
updates; the latter require independent remote non-fast-forward enforcement.
"""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from repo_mgmt.config import PipelineId, Settings

_BASE = "https://sage.jonathan-harris.online/v1/egress/rams/git/"
_REPOS = {"Jonathan-Harris1975/AIMS", "Jonathan-Harris1975/jonathan-harris-website"}
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43,128}")
_BRANCH = re.compile(r"rms-qa/(website|seo-aeo-geo|mobile-ux|on-brand|content)/\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z(?:-[a-f0-9]{64})?")


@dataclass(frozen=True, repr=False)
class SageGitProfile:
    repository: str
    read_token: str
    write_token: str
    creation_enabled: bool

    @property
    def url(self) -> str:
        return _BASE + self.repository + ".git"

    @property
    def allowed_origins(self) -> set[str]:
        return {"https://github.com/" + self.repository, "https://github.com/" + self.repository + ".git", self.url}

    def branch_allowed(self, branch: str) -> bool:
        match = _BRANCH.fullmatch(branch)
        return bool(match and (match[1] in {"on-brand", "content"}) == self.repository.endswith("/AIMS"))

    def env(self, token: str | None = None) -> dict[str, str]:
        """Git-only command environment. No inherited proxies, traces, or secrets."""
        env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "LANG", "LC_ALL", "TZ", "TMPDIR", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL",
            "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
        }}
        env.update({"HOME": "/nonexistent", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/bin/false", "GIT_OPTIONAL_LOCKS": "0",
                    "GIT_NO_LAZY_FETCH": "1"})
        pairs = [
            ("core.hooksPath", "/dev/null"), ("core.fsmonitor", "false"), ("credential.helper", ""),
            ("http.proxy", ""), ("http.followRedirects", "false"), ("http.extraheader", ""),
            ("http.sslVerify", "true"), ("protocol.allow", "never"), ("protocol.https.allow", "always"),
            ("submodule.recurse", "false"), ("fetch.recurseSubmodules", "false"), ("push.recurseSubmodules", "no"),
            ("push.followTags", "false"), ("push.pushOption", ""), ("push.gpgSign", "false"),
        ]
        if token:
            pairs.append(("http." + self.url + ".extraheader", "Authorization: Bearer " + token))
        env["GIT_CONFIG_COUNT"] = str(len(pairs))
        for i, (key, value) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        return env

    def validate_worktree(self, root: Path) -> None:
        """Refuse untrusted worktree/config, included files, URL aliases and hooks."""
        gitdir = root / ".git"
        config = gitdir / "config"
        if (gitdir.is_symlink() or not gitdir.is_dir() or config.is_symlink() or not config.is_file()
                or config.stat().st_size > 65536 or (gitdir / "objects/info/alternates").exists()):
            raise ValueError("SAGE Git requires a bounded ordinary repository config")
        result = subprocess.run(["git", "config", "--file", str(config.resolve()), "--no-includes", "--null", "--list"],
                                cwd=root, env=self.env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                check=False, timeout=5)
        if result.returncode != 0 or len(result.stdout) > 65536:
            raise ValueError("SAGE Git config inventory unavailable")
        allowed = {"core.repositoryformatversion", "core.filemode", "core.bare", "core.logallrefupdates",
                   "core.ignorecase", "core.precomposeunicode", "remote.origin.url", "remote.origin.fetch",
                   "remote.origin.tagopt", "user.name", "user.email"}
        origins = []
        for raw in result.stdout.decode("utf-8", "strict").split("\0"):
            if not raw:
                continue
            key, sep, value = raw.partition("\n")
            if not sep:
                raise ValueError("SAGE Git invalid local config")
            if key in allowed:
                if key == "remote.origin.url":
                    origins.append(value)
                if key == "core.bare" and value.lower() != "false":
                    raise ValueError("SAGE Git requires worktree")
                continue
            if re.fullmatch(r"branch\.(?:main|rms-qa/[a-z0-9-]+/[A-Za-z0-9-]+)\.(?:remote|merge)", key):
                continue
            raise ValueError("SAGE Git unsupported local config key")
        if len(origins) != 1 or origins[0] not in self.allowed_origins:
            raise ValueError("SAGE Git origin mismatch")


def sage_git_profile(cfg: Settings, pipeline: PipelineId) -> SageGitProfile | None:
    if getattr(cfg, "rams_git_egress_mode", "legacy") != "sage":
        return None
    url = urlsplit(cfg.repo_url_for(pipeline))
    repo = url.path.strip("/").removesuffix(".git")
    if url.scheme != "https" or url.netloc != "github.com" or url.query or url.fragment or repo not in _REPOS:
        raise ValueError("SAGE Git repository denied")
    if cfg.repo_branch_for(pipeline) != "main" or cfg.rms_qa_branch_prefix != "rms-qa/" or cfg.github_token_value or cfg.rams_github_egress_mode != "sage":
        raise ValueError("SAGE Git requires exact main/QA scope and no provider key in RAMS")
    read, write = cfg.rams_git_read_caller_token, cfg.rams_git_write_caller_token
    creation = cfg.rams_git_creation_enabled
    if not _TOKEN.fullmatch(read) or (creation and not _TOKEN.fullmatch(write)) or (write and read == write):
        raise ValueError("SAGE Git identities denied")
    for token in (read, write):
        if token and any(token == str(getattr(cfg, name, "") or "").strip()
                         for name in type(cfg).model_fields
                         if name not in {"rams_git_read_caller_token", "rams_git_write_caller_token"}
                         and any(s in name for s in ("token", "secret", "api_key", "access_key"))):
            raise ValueError("SAGE Git identity reuse denied")
    if cfg.rms_push_enabled and (not creation or cfg.rams_r2_egress_mode != "sage"):
        raise ValueError("SAGE Git publication requires creation-only identity and SAGE R2 custody")
    return SageGitProfile(repo, read, write, creation)
