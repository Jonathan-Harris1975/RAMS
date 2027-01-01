from unittest.mock import patch
import json
import httpx
import pytest

from repo_mgmt.github_pr import create_or_get_pull_request, GitHubPullRequestError
from repo_mgmt.sage_github_egress import request

REPO = "Jonathan-Harris1975/AIMS"
TOKEN = "a"*43
HEAD = "rms-qa/content/2027-01-01T00-00-00Z"


def test_pr_uncertain_mutation_no_retry_even_when_legacy_retries_configured():
    calls = []

    def handle(req):
        calls.append(req)
        assert req.url.host == "sage.jonathan-harris.online"
        assert req.headers["authorization"] == "Bearer " + TOKEN
        data = json.loads(req.content)
        assert data["repository"] == REPO
        if data["operation"] == "pull_list":
            return httpx.Response(200, headers={"x-sage-github-result": "ok"}, json=[])
        assert data["operation"] == "pull_create"
        assert data["args"]["head"] == HEAD
        return httpx.Response(503, headers={"x-sage-github-result": "denied"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(GitHubPullRequestError):
            create_or_get_pull_request(token="legacy-git-token", sage_token=TOKEN,
                                       repo_url="https://github.com/"+REPO, base_branch="main", head_branch=HEAD,
                                       title="RAMS test", body="fixture", max_retries=3, client=client)
    assert len(calls) == 2


def test_unknown_urls_operations_and_duplicate_query_never_network():
    with patch("repo_mgmt.sage_github_egress.httpx.Client") as client:
        for method,path in [
            ("GET","https://api.github.com/repos/"+REPO+"/pulls"),
            ("GET","/repos/other/repo/pulls"),
            ("PUT","/repos/"+REPO+"/pulls/1/merge"),
            ("GET","/repos/"+REPO+"/pulls?state=open&state=all"),
        ]:
            with pytest.raises(ValueError):
                request(TOKEN,method,path,timeout=1)
        client.assert_not_called()
