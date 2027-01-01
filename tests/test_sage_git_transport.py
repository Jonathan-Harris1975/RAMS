from pathlib import Path
from unittest.mock import patch
import subprocess
import pytest

from repo_mgmt.config import Settings
from repo_mgmt.git_manager import GitManager, BranchSafetyError
from repo_mgmt.sage_git_transport import sage_git_profile
from repo_mgmt.process_runner import BoundedProcessResult

READ = "a"*43
WRITE = "b"*43
BRANCH = "rms-qa/content/2027-01-01T00-00-00Z"


def cfg(**extra):
    return Settings(**{"openrouter_api_key": "fixture", "r2_access_key_id": "fixture", "r2_secret_access_key": "fixture",
                       "rams_git_egress_mode": "sage", "rams_github_egress_mode": "sage",
                       "rams_github_egress_caller_token": "c"*43,
                       "rams_git_read_caller_token": READ, "rams_git_write_caller_token": WRITE,
                       "rams_git_creation_enabled": True, "rms_website_repo_url": "https://github.com/Jonathan-Harris1975/jonathan-harris-website",
                       "rms_aims_repo_url": "https://github.com/Jonathan-Harris1975/AIMS", **extra})


def test_exact_profile_hardened_git_env_and_local_config(tmp_path):
    profile = sage_git_profile(cfg(), "content")
    assert profile is not None
    assert READ not in repr(profile) and WRITE not in repr(profile)
    with patch.dict("os.environ", {"HTTP_PROXY": "https://evil", "GIT_TRACE_CURL": "1", "OPENROUTER_API_KEY": "secret"}):
        env = profile.env(READ)
    assert not any(k in env for k in ("HTTP_PROXY", "GIT_TRACE_CURL", "OPENROUTER_API_KEY"))
    assert any(v == "Authorization: Bearer " + READ for v in env.values())
    assert WRITE not in str(env)
    subprocess.run(["git", "init", "-b", "main", str(tmp_path)], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", profile.url], check=True)
    profile.validate_worktree(tmp_path)
    subprocess.run(["git", "-C", str(tmp_path), "config", "--local", "url.https://evil.insteadOf", profile.url], check=True)
    with pytest.raises(ValueError):
        profile.validate_worktree(tmp_path)


def test_selected_git_denies_provider_key_and_wrong_repo():
    base = cfg()
    with pytest.raises(ValueError):
        sage_git_profile(base.model_copy(update={"rms_github_token": "provider"}), "content")
    with pytest.raises(ValueError):
        sage_git_profile(cfg(rms_aims_repo_url="https://github.com/other/repo"), "content")
    with pytest.raises(ValueError):
        sage_git_profile(cfg(rams_git_write_caller_token=READ), "content")


def test_push_one_creation_attempt_and_never_replay():
    profile = sage_git_profile(cfg(), "content")
    assert profile is not None
    mgr = GitManager(Path("/tmp"), push_enabled=True, sage_profile=profile)
    pushes = []
    def runner(args, **kwargs):
        if args[1] == "push":
            pushes.append(args)
            assert kwargs["env"] is not None
            assert any(v == "Authorization: Bearer " + WRITE for v in kwargs["env"].values())
            return BoundedProcessResult(1, "uncertain", False, False)
        return BoundedProcessResult(0, BRANCH, False, False)
    with patch.object(type(profile), "validate_worktree"), patch("repo_mgmt.git_manager.run_bounded", side_effect=runner):
        with pytest.raises(Exception, match="uncertain"):
            mgr.push_branch(BRANCH)
        with pytest.raises(BranchSafetyError):
            mgr.push_branch(BRANCH)
    assert len(pushes) == 1
    assert pushes[0] == ["git", "push", "--no-follow-tags", profile.url,
                         f"refs/heads/{BRANCH}:refs/heads/{BRANCH}"]
    assert WRITE not in str(pushes)
