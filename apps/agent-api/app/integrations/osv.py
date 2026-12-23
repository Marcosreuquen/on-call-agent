import json
import re
from pathlib import Path
from typing import Protocol

import httpx
from packaging.version import Version

from app.domain.dependencies import Advisory, assess
from app.domain.incidents import Blocked, TransientFailure

Query = tuple[str, Version]
MAX_ADVISORIES = 100


class AdvisorySource(Protocol):
    async def lookup(self, queries: list[Query]) -> dict[Query, list[Advisory]]: ...


class FixtureSource:
    def __init__(self, path: Path):
        self.advisories = [Advisory.model_validate(item) for item in json.loads(path.read_text())]

    async def lookup(self, queries):
        return {query: [item for item in self.advisories if assess(item, *query)[0] == "affected"]
                for query in queries}


class OSVClient:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.cache: dict[str, Advisory] = {}

    async def _request(self, method, path, **kwargs):
        try:
            async with self.client.stream(method, path, **kwargs) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 2_000_000:
                        raise Blocked("OSV response exceeds the ingestion limit.")
                return json.loads(body)
        except httpx.RequestError:
            raise TransientFailure("OSV is temporarily unreachable.") from None
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in {408, 429} or status >= 500:
                raise TransientFailure(f"OSV temporarily returned HTTP {status}.") from None
            raise Blocked(f"OSV rejected the request with HTTP {status}.") from None
        except ValueError:
            raise Blocked("OSV returned an invalid response. No clean scan was inferred.") from None

    async def lookup(self, queries):
        matches = {query: set() for query in queries}
        for start in range(0, len(queries), 50):
            pending = [(query, None) for query in queries[start:start + 50]]
            for _ in range(4):
                if not pending:
                    break
                payload = []
                for (package, version), token in pending:
                    entry = {"package": {"name": package, "ecosystem": "PyPI"}, "version": str(version)}
                    if token:
                        entry["page_token"] = token
                    payload.append(entry)
                body = await self._request("POST", "/v1/querybatch", json={"queries": payload})
                results = body.get("results") if isinstance(body, dict) else None
                if not isinstance(results, list) or len(results) != len(pending):
                    raise Blocked("OSV batch response did not match the inventory.")
                following = []
                for (query, _), result in zip(pending, results, strict=True):
                    try:
                        identifiers = [entry["id"] for entry in result.get("vulns", [])]
                        if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,149}", item)
                               for item in identifiers):
                            raise ValueError
                        token = result.get("next_page_token")
                        if token and (not isinstance(token, str) or len(token) > 4096):
                            raise ValueError
                    except (AttributeError, KeyError, TypeError, ValueError):
                        raise Blocked("OSV returned invalid advisory references or pagination.") from None
                    matches[query].update(identifiers)
                    if token:
                        following.append((query, token))
                pending = following
            if pending:
                raise Blocked("OSV pagination budget exhausted; results are incomplete.")
        identifiers = set().union(*matches.values())
        if len(identifiers | self.cache.keys()) > MAX_ADVISORIES:
            raise Blocked("OSV advisory detail budget exhausted; results are incomplete.")
        for identifier in sorted(identifiers - self.cache.keys()):
            body = await self._request("GET", f"/v1/vulns/{identifier}")
            try:
                advisory = Advisory.model_validate(body)
            except ValueError:
                raise Blocked("OSV returned an invalid advisory document.") from None
            if advisory.id != identifier:
                raise Blocked("OSV advisory response did not match its requested ID.")
            self.cache[identifier] = advisory
        return {query: [self.cache[identifier] for identifier in sorted(ids)] for query, ids in matches.items()}
