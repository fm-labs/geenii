from typing import Any, ClassVar

import httpx
import pydantic

from geenii.flow.errors import FlowError
from geenii.flow.service.base import FlowService, register_service, service_method
from geenii.flow.service.http import response_dict


class GithubServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    token: str | None = pydantic.Field(None, description="API token; use ${secrets.GH_TOKEN}")
    owner: str | None = pydantic.Field(None, description="Default repository owner (user or organization)")
    repo: str | None = pydantic.Field(None, description="Default repository name")
    api_url: str = "https://api.github.com"
    timeout: float = 30.0


@register_service("github")
class GithubService(FlowService):
    """GitHub REST API client"""

    config_model = GithubServiceConfig
    title = "GitHub"
    category = "devops"
    icon = "github"

    # override in tests, e.g. with httpx.MockTransport
    transport: ClassVar[httpx.BaseTransport | None] = None

    def open(self):
        c: GithubServiceConfig = self.config
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if c.token:
            headers["Authorization"] = f"Bearer {c.token}"
        self.client = httpx.Client(base_url=c.api_url, headers=headers, timeout=c.timeout, transport=self.transport)

    def close(self):
        client = getattr(self, "client", None)
        if client is not None:
            client.close()

    def values(self) -> dict:
        return {"owner": self.config.owner, "repo": self.config.repo, "api_url": self.config.api_url}

    def _repo_path(self, repo: str | None) -> str:
        repo = repo or self.config.repo
        if not repo:
            raise FlowError("No repository given and no default repo configured")
        if "/" in repo:
            return f"/repos/{repo}"
        if not self.config.owner:
            raise FlowError(f"Repository '{repo}' has no owner and no default owner is configured")
        return f"/repos/{self.config.owner}/{repo}"

    @service_method
    def request(self, method: str = "GET", path: str = "/", params: dict | None = None, json: Any = None) -> dict:
        """Call any REST endpoint. Returns status, headers, text and parsed JSON data."""
        resp = self.client.request(method, path, params=params, json=json)
        resp.raise_for_status()
        return response_dict(resp)

    @service_method
    def get_repo(self, repo: str | None = None) -> dict:
        """Repository details ("name" or "owner/name"; default: the configured repo)"""
        return self.request("GET", self._repo_path(repo))["data"]

    @service_method
    def create_issue(
        self, title: str, body: str = "", labels: list[str] | None = None, repo: str | None = None
    ) -> dict:
        """Open an issue"""
        payload = {"title": title, "body": body, "labels": labels or []}
        return self.request("POST", f"{self._repo_path(repo)}/issues", json=payload)["data"]

    @service_method
    def create_release(
        self,
        tag: str,
        name: str | None = None,
        body: str = "",
        draft: bool = False,
        prerelease: bool = False,
        repo: str | None = None,
    ) -> dict:
        """Create a release for a tag"""
        payload = {"tag_name": tag, "name": name or tag, "body": body, "draft": draft, "prerelease": prerelease}
        return self.request("POST", f"{self._repo_path(repo)}/releases", json=payload)["data"]

    @service_method
    def list_releases(self, repo: str | None = None) -> list:
        """The repository's releases (first page)"""
        return self.request("GET", f"{self._repo_path(repo)}/releases")["data"]
