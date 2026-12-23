import asyncio
import json

import httpx
import pytest

from app.config.settings import BOOKING, Settings
from app.domain.incidents import Alert, Blocked
from app.integrations.github import PREFIX, blob_id, publish
from app.sandbox.runner import REGRESSION, SOURCE, snapshot


@pytest.mark.parametrize("variant", ["success", "existing", "closed", "missing_label", "review_denied", "assignee_missing",
                                               "draft_denied", "base_changed"])
def test_github_draft_contract(variant):
    original = snapshot(BOOKING)
    alert = Alert.model_validate_json((BOOKING / "fixtures/alerts.json").read_text())
    settings = Settings(mode="connected", publish=True, github_repo="owner/repo", github_token="mock")
    files = {SOURCE: "replacement", REGRESSION: "regression"}
    proposal = {"publication": {"operations": []}, "title": "Booking fix", "body": "Validated evidence", "files": list(files),
                "review": {"labels": ["incident"], "reviewers": ["alice", "team:booking"], "assignees": ["Owner"]}}
    requests = []
    checkpoints = []

    def route(request):
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"] == "Bearer mock"
        path = request.url.path.removeprefix("/repos/owner/repo")
        requests.append((request.method, path))
        data = json.loads(request.content) if request.content else {}
        if request.method == "GET" and path == "/pulls":
            return httpx.Response(200, json=[{"html_url": "https://github.com/owner/repo/pull/7",
                                              "number": 7, "draft": True, "state": "closed" if variant == "closed" else "open"}]
                                  if variant in {"existing", "closed"} else [])
        if path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "base"}})
        if path == "/git/commits/base":
            return httpx.Response(200, json={"tree": {"sha": "initial"}})
        if path == "/git/trees/initial":
            return httpx.Response(200, json={"tree": [
                {"path": PREFIX + name, "mode": "100644", "type": "blob",
                 "sha": "different" if variant == "base_changed" else blob_id(content)}
                for name, content in original.items()]})
        if path == "/git/trees":
            assert {entry["path"] for entry in data["tree"]} == {PREFIX + name for name in files}
            return httpx.Response(201, json={"sha": "newtree"})
        if path == "/git/commits":
            assert data["parents"] == ["base"]
            return httpx.Response(201, json={"sha": "newcommit"})
        if path == "/git/refs":
            assert data["sha"] == "newcommit"
            assert data["ref"].startswith("refs/heads/oncall/")
            return httpx.Response(201)
        if path == "/pulls":
            assert data["draft"] is True
            if variant == "draft_denied":
                return httpx.Response(403)
            return httpx.Response(201, json={"html_url": "https://github.com/owner/repo/pull/7",
                                              "number": 7, "draft": True})
        if path == "/labels/incident":
            return httpx.Response(404 if variant == "missing_label" else 200, json={"name": "incident"})
        if path == "/issues/7/labels":
            assert data == {"labels": ["incident"]}
            return httpx.Response(200, json=[{"name": "incident"}])
        if path == "/issues/7/assignees":
            assert data == {"assignees": ["Owner"]}
            return httpx.Response(201, json={"assignees": [] if variant == "assignee_missing" else [{"login": "owner"}]})
        if path == "/pulls/7/requested_reviewers":
            assert data == {"reviewers": ["alice"], "team_reviewers": ["booking"]}
            return httpx.Response(403) if variant == "review_denied" else httpx.Response(
                201, json={"requested_reviewers": [{"login": "alice"}], "requested_teams": [{"slug": "booking"}]})
        raise AssertionError(path)

    async def run():
        await publish(settings, alert, proposal, {path: blob_id(text) for path, text in original.items()}, files,
                      lambda: checkpoints.append(json.dumps(proposal["publication"])),
                      lambda *args, **kwargs: None, transport=httpx.MockTransport(route))

    if variant in {"base_changed", "draft_denied"}:
        with pytest.raises(Blocked):
            asyncio.run(run())
    else:
        asyncio.run(run())
    publication = proposal["publication"]
    assert checkpoints
    if variant == "success":
        assert publication["status"] == "draft_opened"
        assert publication["labels_confirmed"] == ["incident"]
        assert publication["reviewers_confirmed"] == ["alice"]
        assert publication["assignees_confirmed"] == ["owner"]
        assert publication["assignees_pending"] == []
    elif variant in {"existing", "closed"}:
        assert publication["status"] == "existing_pr"
        assert ("POST", "/pulls") not in requests
        if variant == "existing":
            assert publication["assignees_confirmed"] == ["owner"]
        else:
            assert len(requests) == 1
    elif variant == "base_changed":
        assert publication["status"] == "blocked"
        assert all(method == "GET" for method, _ in requests)
    elif variant == "draft_denied":
        assert publication["status"] == "partial"
        assert publication["branch_created"]
        assert "url" not in publication
    else:
        assert publication["status"] == "draft_with_pending_review_metadata"
        assert publication["draft"]
        if variant == "assignee_missing":
            assert publication["assignees_pending"] == ["Owner"]
        if variant == "missing_label":
            assert publication["labels_unavailable"] == ["incident"]
            assert ("POST", "/issues/7/labels") not in requests
