import hashlib
import re
from urllib.parse import quote

import httpx

from app.config.settings import Settings
from app.domain.incidents import Alert, Blocked
from app.sandbox.runner import REGRESSION, SOURCE

PREFIX = "apps/booking-demo/"
LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")


def blob_id(content: str) -> str:
    data = content.encode("utf-8")
    return hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()


class Publisher:
    def __init__(self, client, settings, publication, checkpoint, emit):
        self.client, self.settings = client, settings
        self.publication, self.checkpoint, self.emit = publication, checkpoint, emit

    def record(self, operation, status, **details):
        entry = {"operation": operation, "status": status, **details}
        self.publication["operations"].append(entry)
        self.checkpoint()
        self.emit("github_operation", **entry)

    async def request(self, operation, method, path, *, expected=(200,), **kwargs):
        if method != "GET":
            self.record(operation, "started")
        try:
            response = await self.client.request(method, f"/repos/{self.settings.github_repo}{path}", **kwargs)
        except httpx.RequestError as exc:
            self.record(operation, "unconfirmed", error=type(exc).__name__)
            raise Blocked(f"GitHub {operation} was not confirmed; inspect the publication log.") from None
        code = response.status_code
        if code not in expected:
            self.record(operation, "failed", http_status=code)
            raise Blocked(f"GitHub {operation} returned HTTP {code}.")
        self.record(operation, "completed" if code < 300 else "unavailable", http_status=code)
        return response

    def save(self, **fields):
        self.publication.update(fields)
        self.checkpoint()

    async def ship(self, alert, proposal, manifest, files):
        settings = self.settings
        branch_suffix = hashlib.sha256(f"{alert.service}:{alert.alert_id}".encode()).hexdigest()[:20]
        branch = f"oncall/{branch_suffix}"
        self.save(branch=branch, status="in_progress")
        owner, _ = settings.github_repo.split("/")
        existing = (await self.request("find_existing_pr", "GET", "/pulls",
                                       params={"head": f"{owner}:{branch}", "state": "all", "per_page": 1})).json()
        if existing:
            pr = existing[0]
            self.save(status="existing_pr", url=pr["html_url"], number=pr["number"], draft=pr["draft"],
                      state=pr.get("state"))
            if pr["draft"] and pr.get("state") == "open":
                await self.assign(pr["number"], proposal["review"], existing=True)
            return

        base_branch = quote(settings.github_base, safe="")
        base = (await self.request("read_base", "GET", f"/git/ref/heads/{base_branch}")).json()["object"]["sha"]
        commit = (await self.request("read_base_commit", "GET", f"/git/commits/{base}")).json()
        tree_sha = commit["tree"]["sha"]
        tree = (await self.request("read_base_tree", "GET", f"/git/trees/{tree_sha}",
                                   params={"recursive": "1"})).json()
        if tree.get("truncated"):
            raise Blocked("GitHub base tree is truncated; the validated snapshot cannot be confirmed.")
        scope = {entry["path"]: (entry["mode"], entry["type"], entry["sha"])
                 for entry in tree["tree"] if entry["path"].startswith((PREFIX + "app/", PREFIX + "tests/"))}
        expected = {PREFIX + path: ("100644", "blob", sha) for path, sha in manifest.items()}
        if scope != expected:
            raise Blocked("Authorized GitHub base app/tests do not match the verified local snapshot.")
        self.record("verify_snapshot", "completed", base_sha=base)
        if set(files) != {SOURCE, REGRESSION} or set(files) != set(proposal["files"]):
            raise Blocked("Publisher received an unsupported change set.")

        remote_tree = (await self.request("create_tree", "POST", "/git/trees", expected=(201,), json={
            "base_tree": tree_sha,
            "tree": [{"path": PREFIX + path, "mode": "100644", "type": "blob", "content": text}
                     for path, text in files.items()],
        })).json()["sha"]
        self.save(tree_sha=remote_tree)
        change_commit = (await self.request("create_commit", "POST", "/git/commits", expected=(201,), json={
            "tree": remote_tree, "parents": [base], "message": proposal["title"],
        })).json()["sha"]
        self.save(commit_sha=change_commit)
        await self.request("create_branch", "POST", "/git/refs", expected=(201,),
                           json={"ref": f"refs/heads/{branch}", "sha": change_commit})
        self.save(branch_created=True)
        pr = (await self.request("open_draft", "POST", "/pulls", expected=(201,), json={
            "title": proposal["title"], "body": proposal["body"], "base": settings.github_base, "head": branch,
            "draft": True, "maintainer_can_modify": False,
        })).json()
        self.save(url=pr["html_url"], number=pr["number"], draft=pr["draft"])
        if not pr["draft"]:
            raise Blocked("GitHub did not confirm draft status.")
        await self.assign(pr["number"], proposal["review"])

    async def assign(self, number, review, *, existing=False):
        available = []
        missing = []
        issues = False
        for label in review["labels"]:
            try:
                response = await self.request("check_label", "GET", f"/labels/{quote(label, safe='')}",
                                              expected=(200, 404))
            except Blocked:
                issues = True
                continue
            if response.status_code == 404:
                missing.append(label)
            else:
                available.append(response.json()["name"])
        self.save(labels_unavailable=missing)
        if available:
            try:
                response = await self.request("apply_labels", "POST", f"/issues/{number}/labels",
                                              json={"labels": available})
                applied = [item["name"] for item in response.json() if item["name"] in available]
                self.save(labels_confirmed=applied)
                issues |= set(applied) != set(available)
            except Blocked:
                issues = True
        requested = {name.casefold(): name for name in review.get("assignees", [])}
        pending = set(requested)
        if requested:
            valid = [name for name in requested.values() if LOGIN.fullmatch(name)][:10]
            if valid:
                try:
                    response = await self.request(
                        "add_assignees", "POST", f"/issues/{number}/assignees",
                        expected=(201,), json={"assignees": valid},
                    )
                    assigned = [item["login"] for item in response.json().get("assignees", [])
                                if item["login"].casefold() in requested]
                    pending.difference_update(name.casefold() for name in assigned)
                    self.save(assignees_confirmed=assigned)
                except Blocked:
                    pass
            self.save(assignees_pending=[name for key, name in requested.items() if key in pending])
            issues |= bool(pending)
        users = [name for name in review["reviewers"] if LOGIN.fullmatch(name)]
        teams = [name.removeprefix("team:") for name in review["reviewers"]
                 if re.fullmatch(r"team:[A-Za-z\d][A-Za-z\d-]{0,79}", name)]
        issues |= len(users) + len(teams) != len(review["reviewers"])
        if users or teams:
            try:
                response = await self.request("request_reviewers", "POST", f"/pulls/{number}/requested_reviewers",
                                              expected=(201,), json={"reviewers": users, "team_reviewers": teams})
                data = response.json()
                actual_users = [item["login"] for item in data.get("requested_reviewers", [])]
                actual_teams = [item["slug"] for item in data.get("requested_teams", [])]
                self.save(reviewers_confirmed=actual_users, teams_confirmed=actual_teams)
                issues |= bool(set(users) - set(actual_users) or set(teams) - set(actual_teams))
            except Blocked:
                issues = True
        metadata_pending = bool(issues or missing)
        status = ("draft_with_pending_review_metadata" if metadata_pending else
                  "existing_pr" if existing else "draft_opened")
        self.save(status=status, review_metadata="pending" if metadata_pending else "applied")


async def publish(settings: Settings, alert: Alert, proposal: dict, manifest: dict, files: dict,
                  checkpoint, emit, transport=None):
    publication = proposal["publication"]
    if not settings.github_token or not settings.github_repo:
        publication.update(status="missing_configuration")
        checkpoint()
        raise Blocked("Publication requires ONCALL_GITHUB_REPO and GITHUB_TOKEN. Local proposal saved.")
    headers = {
        "Authorization": f"Bearer {settings.github_token.get_secret_value()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    async with httpx.AsyncClient(base_url="https://api.github.com", timeout=8, headers=headers,
                                 trust_env=False, transport=transport) as client:
        publisher = Publisher(client, settings, publication, checkpoint, emit)
        try:
            await publisher.ship(alert, proposal, manifest, files)
        except Blocked as exc:
            publisher.save(status="partial" if publication.get("tree_sha") else "blocked", reason=str(exc))
            raise
        except BaseException:
            publisher.save(status="unconfirmed", reason="Publication interrupted; inspect the recorded operations.")
            raise
