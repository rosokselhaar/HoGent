"""MCP server for the Ans (ans.app) API.

The Ans API has several hundred endpoints, so instead of one tool per endpoint
this server is driven by the bundled OpenAPI spec (spec.json):

    ans_list_endpoints     find endpoints
    ans_describe_endpoint  parameters, request body schema, example response
    ans_whoami             the token's user and school id
    ans_get                any GET endpoint (read-only)
    ans_search             the /search/<resource> endpoints
    ans_write              POST / PATCH / PUT / DELETE (omitted when ANS_READ_ONLY=1)

Configuration (environment variables):

    ANS_API_TOKEN           required, created at https://ans.app/users/api_tokens
    ANS_BASE_URL            default https://ans.app
    ANS_READ_ONLY           "1" to leave out ans_write
    ANS_MAX_RESPONSE_CHARS  default 80000; longer results are trimmed
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import parse_qsl, urlsplit

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

BASE_URL = os.environ.get("ANS_BASE_URL", "https://ans.app").rstrip("/")
READ_ONLY = os.environ.get("ANS_READ_ONLY", "").lower() in ("1", "true", "yes")
MAX_CHARS = int(os.environ.get("ANS_MAX_RESPONSE_CHARS", "80000"))
MAX_RETRY_WAIT = 20  # seconds we are willing to sleep on a 429 before giving up

SPEC = json.loads(Path(__file__).with_name("spec.json").read_text(encoding="utf-8"))
OPERATIONS: list[dict] = SPEC["operations"]


def _template_regex(template: str) -> re.Pattern[str]:
    parts = re.split(r"(\{[^}]+\})", template)
    return re.compile("".join("[^/]+" if p.startswith("{") else re.escape(p) for p in parts) + r"/?\Z")


# Literal paths before templated ones, so /question_bank_exercises/import is not
# mistaken for /question_bank_exercises/{id}.
_MATCHERS = sorted(
    ((op, _template_regex(op["path"])) for op in OPERATIONS),
    key=lambda pair: pair[0]["path"].count("{"),
)
SEARCH_RESOURCES = sorted(
    {op["path"].rsplit("/", 1)[1] for op in OPERATIONS if "/search/" in op["path"]}
)

INSTRUCTIONS = f"""\
Tools for Ans (ans.app), a platform for digital and written exams and assignments.

How to work with it:
- Call ans_whoami first: most collections hang under a school (/api/v2/schools/{{school_id}}/...).
- Use ans_list_endpoints to find an endpoint and ans_describe_endpoint before the first call
  to an unfamiliar one, especially before ans_write, to get the exact request body.
- Resources are nested: school > courses > assignments > exercises > questions, and
  assignments > results > submissions. Listing is done on the parent
  (/courses/{{course_id}}/assignments), single records by id (/assignments/{{id}}).
- Lists are paginated (limit 1-100, default 20). The result carries the pagination
  totals and a next_page value; pass fetch_all=true to follow the pages.
- ans_search takes "attribute:value" queries: `name:'Exam 1'`, `external_id:[a,b]`,
  `created_at>2026-01-01`, `trashed:false`. Matching is exact and case sensitive;
  separate several conditions with a space.
- Two API versions are bundled: v2 (stable, the default) and beta (/api/beta/...).
- Ans limits each record to five updates per minute: send one PATCH with all changes.

Spec fetched {SPEC["fetched_at"]} from {SPEC["source"]}; {len(OPERATIONS)} operations.
"""

mcp = MCPServer("ans", title="Ans", instructions=INSTRUCTIONS, log_level="WARNING")
logging.getLogger("httpx").setLevel(logging.WARNING)  # it logs every URL at INFO

_client: httpx.AsyncClient | None = None


class AnsError(Exception):
    """A problem the caller can fix; its message is returned as the tool result."""


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        token = os.environ.get("ANS_API_TOKEN", "").strip()
        if not token:
            raise AnsError(
                "ANS_API_TOKEN is not set. Create a token at https://ans.app/users/api_tokens "
                "and pass it to the server as the ANS_API_TOKEN environment variable."
            )
        _client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=60,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "ans-mcp",
            },
        )
    return _client


def _normalise(path: str) -> tuple[str, dict[str, str]]:
    """Turn user input into a path on the Ans API plus any query it carried.

    Only paths on the configured Ans host are accepted, so the token can never be
    sent anywhere else.
    """
    path = path.strip()
    if path.startswith(("http://", "https://")):
        if not path.startswith(BASE_URL + "/"):
            raise AnsError(f"Only URLs on {BASE_URL} are allowed.")
        path = path[len(BASE_URL):]
    parts = urlsplit(path)
    clean = "/" + parts.path.lstrip("/")
    if not clean.startswith("/api/"):
        clean = "/api/v2" + clean
    if ".." in clean.split("/"):
        raise AnsError("Path must not contain '..'.")
    return clean, dict(parse_qsl(parts.query))


def _find(method: str, path: str) -> dict | None:
    for op, regex in _MATCHERS:
        if op["method"] == method and regex.match(path):
            return op
    return None


def _require_operation(method: str, path: str) -> dict:
    op = _find(method, path)
    if op is None:
        others = sorted({o["method"] for o, regex in _MATCHERS if regex.match(path)})
        hint = f" That path supports: {', '.join(others)}." if others else ""
        raise AnsError(
            f"{method} {path} is not in the Ans API spec.{hint} "
            "Use ans_list_endpoints to find the right endpoint."
        )
    return op


def _query(params: dict[str, Any] | None) -> dict[str, str]:
    out = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        out[key] = str(value).lower() if isinstance(value, bool) else str(value)
    return out


async def _request(method: str, path: str, params: dict[str, str], body: Any = None) -> httpx.Response:
    client = _http()
    for attempt in range(3):
        try:
            response = await client.request(
                method, path, params=params or None, json=body if body is not None else None
            )
        except httpx.HTTPError as exc:
            raise AnsError(f"Request to Ans failed: {exc.__class__.__name__}: {exc}") from exc
        if response.status_code != 429 or attempt == 2:
            return response
        wait = int(response.headers.get("ratelimit-reset", "5") or 5) + 1
        if wait > MAX_RETRY_WAIT:
            return response
        await asyncio.sleep(wait)
    return response


def _payload(response: httpx.Response) -> Any:
    if not response.content:
        return None
    if "json" in response.headers.get("content-type", ""):
        try:
            return response.json()
        except ValueError:
            pass
    return response.text


_HINTS = {
    401: "The token was rejected. Check ANS_API_TOKEN (https://ans.app/users/api_tokens).",
    403: "The token's user is not allowed to do this.",
    404: "Not found, or not visible to the token's user. Check the ids in the path.",
    422: "Ans rejected the data. Compare the body with ans_describe_endpoint.",
    429: "Rate limit reached. Wait for rate_limit.reset_seconds and try again.",
}


def _pagination(response: httpx.Response) -> dict | None:
    headers = response.headers
    if "total-count" not in headers and "link" not in headers:
        return None
    info: dict[str, Any] = {}
    for header, key in (
        ("current-page", "page"),
        ("page-items", "limit"),
        ("total-pages", "total_pages"),
        ("total-count", "total_count"),
    ):
        if header in headers:
            value = headers[header]
            info[key] = int(value) if value.isdigit() else value
    next_url = response.links.get("next", {}).get("url")
    if next_url:
        info["next_page"] = dict(parse_qsl(urlsplit(next_url).query)).get("page")
    return info


def _project(data: Any, fields: list[str] | None) -> Any:
    if not fields:
        return data
    if isinstance(data, list):
        return [_project(item, fields) for item in data]
    if isinstance(data, dict):
        return {k: data[k] for k in fields if k in data}
    return data


def _render(result: dict) -> str:
    """Serialise a result, trimming list data that would flood the context."""
    text = json.dumps(result, ensure_ascii=False)
    if len(text) <= MAX_CHARS:
        return text
    data = result.get("data")
    if isinstance(data, list) and len(data) > 1:
        total = len(data)
        sizes = [len(json.dumps(item, ensure_ascii=False)) + 2 for item in data]
        budget = MAX_CHARS - (len(text) - sum(sizes)) - 400
        keep = 0
        while keep < total and budget - sizes[keep] >= 0:
            budget -= sizes[keep]
            keep += 1
        keep = max(keep, 1)
        trimmed = dict(result, data=data[:keep])
        trimmed["truncated"] = (
            f"Showing {keep} of the {total} items fetched: the result was too large. "
            "Pass `fields` to keep only the keys you need, or use a smaller `limit`."
        )
        text = json.dumps(trimmed, ensure_ascii=False)
        if len(text) <= MAX_CHARS:
            return text
    return (
        text[:MAX_CHARS]
        + f"\n... [cut at {MAX_CHARS} characters; pass `fields` to keep only the keys you need]"
    )


def _result(response: httpx.Response, method: str, path: str, data: Any = ...) -> dict:
    result: dict[str, Any] = {"request": f"{method} {path}", "status": response.status_code}
    if response.is_success:
        pagination = _pagination(response)
        if pagination:
            result["pagination"] = pagination
        result["data"] = _payload(response) if data is ... else data
    else:
        result["error"] = _payload(response)
        if response.status_code in _HINTS:
            result["hint"] = _HINTS[response.status_code]
        if response.status_code == 429:
            result["rate_limit"] = {
                "reset_seconds": response.headers.get("ratelimit-reset"),
                "limit_per_minute": response.headers.get("ratelimit-limit"),
            }
    return result


async def _get(
    path: str,
    query: dict[str, Any] | None,
    page: int | str | None,
    limit: int | None,
    fields: list[str] | None,
    fetch_all: bool,
    max_pages: int,
) -> str:
    clean, embedded = _normalise(path)
    _require_operation("GET", clean)
    params = {**embedded, **_query(query)}
    if page is not None:
        params["page"] = str(page)
    if limit is not None:
        params["limit"] = str(limit)
    elif fetch_all:
        params.setdefault("limit", "100")

    response = await _request("GET", clean, params)
    if not response.is_success:
        return _render(_result(response, "GET", clean))

    data = _payload(response)
    pages = 1
    if fetch_all and isinstance(data, list):
        while pages < max_pages:
            next_url = response.links.get("next", {}).get("url")
            if not next_url:
                break
            next_path, next_params = _normalise(next_url)
            response = await _request("GET", next_path, next_params)
            if not response.is_success:
                failed = _result(response, "GET", next_path)
                failed["note"] = f"Failed on page {pages + 1}; the first {pages} page(s) were fetched."
                return _render(failed)
            more = _payload(response)
            if not isinstance(more, list):
                break
            data.extend(more)
            pages += 1

    result = _result(response, "GET", clean, _project(data, fields))
    if fetch_all and isinstance(data, list):
        result.setdefault("pagination", {})
        result["pagination"].update({"pages_fetched": pages, "items_fetched": len(data)})
        result["pagination"].pop("page", None)
        if result["pagination"].get("next_page"):
            result["pagination"]["note"] = (
                f"Stopped after max_pages={max_pages}; continue with page=next_page."
            )
    return _render(result)


def _guard(fn):
    """Return fixable problems as text instead of an opaque tool failure."""
    import functools

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except AnsError as exc:
            return f"Error: {exc}"

    return wrapper


READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
LOCAL = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

Path_ = Annotated[
    str,
    Field(
        description="Endpoint path with the ids filled in, e.g. /api/v2/courses/123/assignments. "
        "The /api/v2 prefix may be left out."
    ),
]
Fields_ = Annotated[
    list[str] | None,
    Field(description="Keep only these top-level keys of each record, e.g. ['id', 'name']. "
          "Use it on large lists."),
]


@mcp.tool(title="List Ans API endpoints", annotations=LOCAL)
@_guard
async def ans_list_endpoints(
    search: Annotated[
        str,
        Field(description="Words that must all appear in the path, summary or tag, "
              "e.g. 'result' or 'timeslot create'. Empty lists everything."),
    ] = "",
    method: Annotated[
        Literal["", "GET", "POST", "PATCH", "PUT", "DELETE"],
        Field(description="Only this HTTP method."),
    ] = "",
    api: Annotated[
        Literal["v2", "beta", "all"],
        Field(description="API version: v2 is stable, beta is the upcoming version."),
    ] = "v2",
) -> str:
    """List the Ans API endpoints, grouped by resource. Reads the bundled spec; makes no API call."""
    words = search.lower().split()
    groups: dict[str, list[str]] = {}
    for op in OPERATIONS:
        if api != "all" and op["api"] != api:
            continue
        if method and op["method"] != method:
            continue
        haystack = f'{op["path"]} {op["summary"]} {op["tag"]} {op["method"]}'.lower()
        if not all(word in haystack for word in words):
            continue
        groups.setdefault(op["tag"], []).append(f'  {op["method"]:6} {op["path"]}  - {op["summary"]}')
    if not groups:
        return "No endpoints match. Try fewer or different words, or api='all'."
    count = sum(len(lines) for lines in groups.values())
    out = [f"{count} endpoint(s):"]
    for tag in sorted(groups):
        out.append(f"\n{tag}")
        out.extend(groups[tag])
    return "\n".join(out)


@mcp.tool(title="Describe an Ans API endpoint", annotations=LOCAL)
@_guard
async def ans_describe_endpoint(
    method: Literal["GET", "POST", "PATCH", "PUT", "DELETE"],
    path: Annotated[
        str,
        Field(description="Path as listed by ans_list_endpoints (/api/v2/assignments/{id}); "
              "a path with real ids works too."),
    ],
) -> str:
    """Show an endpoint's parameters, request body schema and an example response. Makes no API call."""
    clean, _ = _normalise(path)
    op = next((o for o in OPERATIONS if o["method"] == method and o["path"] == clean), None)
    op = op or _require_operation(method, clean)
    return json.dumps({k: v for k, v in op.items() if v not in (None, [])}, ensure_ascii=False)


@mcp.tool(title="Ans: who am I", annotations=READ)
@_guard
async def ans_whoami() -> str:
    """Return the user the API token belongs to, including school_id, which most list endpoints need."""
    token = os.environ.get("ANS_API_TOKEN", "").strip()
    match = re.fullmatch(r"ans_(\d+)_\w+", token)
    if not match:
        _http()  # raises the "not set" message when the token is missing
        raise AnsError(
            "This token does not carry a user id. Find yourself with ans_search "
            "(resource 'users', e.g. query \"email:you@school.org\")."
        )
    path = f"/api/v2/users/{match.group(1)}"
    response = await _request("GET", path, {})
    return _render(_result(response, "GET", path))


@mcp.tool(title="Ans: read", annotations=READ)
@_guard
async def ans_get(
    path: Path_,
    query: Annotated[
        dict[str, Any] | None,
        Field(description="Extra query parameters, as listed by ans_describe_endpoint."),
    ] = None,
    page: Annotated[
        int | str | None,
        Field(description="Page to fetch: a number in v2, the next_page value of the previous "
              "result in beta."),
    ] = None,
    limit: Annotated[int | None, Field(ge=1, le=100, description="Items per page (default 20).")] = None,
    fields: Fields_ = None,
    fetch_all: Annotated[
        bool,
        Field(description="Follow the pagination and return all pages at once (up to max_pages)."),
    ] = False,
    max_pages: Annotated[int, Field(ge=1, le=100, description="Page cap for fetch_all.")] = 10,
) -> str:
    """Call any GET endpoint of the Ans API: list a collection or show one record. Never changes data."""
    return await _get(path, query, page, limit, fields, fetch_all, max_pages)


@mcp.tool(title="Ans: search", annotations=READ)
@_guard
async def ans_search(
    resource: Annotated[str, Field(description=f"One of: {', '.join(SEARCH_RESOURCES)}.")],
    query: Annotated[
        str,
        Field(
            description="Conditions as attribute:value, separated by spaces. Exact, case-sensitive "
            "matches only. Quote values with spaces (name:'Exam 1'); several values as "
            "external_id:[a,b]; > and < for numbers and dates (created_at>2026-01-01); "
            "attribute:null finds empty values."
        ),
    ],
    page: Annotated[int | str | None, Field(description="Page to fetch.")] = None,
    limit: Annotated[int | None, Field(ge=1, le=100, description="Items per page (default 20).")] = None,
    fields: Fields_ = None,
    fetch_all: Annotated[bool, Field(description="Return all pages at once (up to max_pages).")] = False,
    max_pages: Annotated[int, Field(ge=1, le=100, description="Page cap for fetch_all.")] = 10,
    api: Annotated[Literal["v2", "beta"], Field(description="API version.")] = "v2",
) -> str:
    """Search records of one type across everything the token's user can see."""
    if resource not in SEARCH_RESOURCES:
        raise AnsError(f"Unknown resource '{resource}'. Choose one of: {', '.join(SEARCH_RESOURCES)}.")
    return await _get(
        f"/api/{api}/search/{resource}", {"query": query}, page, limit, fields, fetch_all, max_pages
    )


if not READ_ONLY:

    @mcp.tool(
        title="Ans: create, update or delete",
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True),
    )
    @_guard
    async def ans_write(
        method: Literal["POST", "PATCH", "PUT", "DELETE"],
        path: Path_,
        body: Annotated[
            dict[str, Any] | list[Any] | None,
            Field(description="JSON request body, shaped as ans_describe_endpoint shows. "
                  "Omit for DELETE."),
        ] = None,
        query: Annotated[dict[str, Any] | None, Field(description="Query parameters, if any.")] = None,
    ) -> str:
        """Change data in Ans: POST creates, PATCH updates, DELETE removes.

        This acts on the live Ans environment and cannot be undone from here. Check the body
        against ans_describe_endpoint first, and put all changes to one record in a single PATCH
        (Ans allows five updates per record per minute).
        """
        clean, embedded = _normalise(path)
        _require_operation(method, clean)
        response = await _request(method, clean, {**embedded, **_query(query)}, body)
        return _render(_result(response, method, clean))


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
