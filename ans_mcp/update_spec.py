"""Download the Ans OpenAPI documents and compile them into ans_mcp/spec.json.

Run this when Ans changes its API:

    python -m ans_mcp.update_spec

The server only reads the compiled spec.json, so it starts fast and works offline.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml

BASE_URL = os.environ.get("ANS_BASE_URL", "https://ans.app").rstrip("/")
SOURCES = {
    "v2": "/api/docs/v2/swagger.yaml",
    "beta": "/api/docs/beta/swagger.yaml",
}
METHODS = ("get", "post", "put", "patch", "delete")
OUT = Path(__file__).with_name("spec.json")


def resolve(node: Any, root: dict, stack: tuple[str, ...] = ()) -> Any:
    """Inline every local $ref so the server never has to chase one."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            if ref in stack:
                return {"description": f"(recursive reference to {ref})"}
            target: Any = root
            for part in ref[2:].split("/"):
                target = target[part.replace("~1", "/").replace("~0", "~")]
            merged = resolve(target, root, stack + (ref,))
            extra = {k: resolve(v, root, stack) for k, v in node.items() if k != "$ref"}
            return {**merged, **extra} if isinstance(merged, dict) else merged
        return {k: resolve(v, root, stack) for k, v in node.items()}
    if isinstance(node, list):
        return [resolve(v, root, stack) for v in node]
    return node


def success_example(responses: dict) -> Any:
    for code in sorted(responses):
        if not str(code).startswith("2"):
            continue
        for media in (responses[code].get("content") or {}).values():
            if "example" in media:
                example = media["example"]
                # One element is enough to show the shape of a list.
                return example[:1] if isinstance(example, list) else example
    return None


def compile_document(api: str, doc: dict) -> list[dict]:
    operations = []
    for path, item in doc["paths"].items():
        shared = item.get("parameters", [])
        for method in METHODS:
            op = item.get(method)
            if op is None:
                continue
            op = resolve(op, doc)
            params = []
            for p in resolve(shared, doc) + op.get("parameters", []):
                params.append(
                    {
                        "name": p["name"],
                        "in": p["in"],
                        "required": bool(p.get("required")),
                        "type": (p.get("schema") or {}).get("type"),
                        "description": p.get("description"),
                        "example": p.get("example"),
                    }
                )
            body = None
            content = (op.get("requestBody") or {}).get("content") or {}
            if content:
                media_type, media = next(iter(content.items()))
                body = {"content_type": media_type, "schema": media.get("schema")}
                if "example" in media:
                    body["example"] = media["example"]
            operations.append(
                {
                    "api": api,
                    "method": method.upper(),
                    "path": path,
                    "summary": op.get("summary"),
                    "description": op.get("description"),
                    "tag": (op.get("tags") or ["Other"])[0],
                    "parameters": params,
                    "body": body,
                    "response_example": success_example(op.get("responses") or {}),
                }
            )
    return operations


def main() -> int:
    operations: list[dict] = []
    with httpx.Client(timeout=60, headers={"User-Agent": "ans-mcp"}) as client:
        for api, url in SOURCES.items():
            response = client.get(BASE_URL + url)
            response.raise_for_status()
            ops = compile_document(api, yaml.safe_load(response.text))
            print(f"{api}: {len(ops)} operations", file=sys.stderr)
            operations.extend(ops)
    OUT.write_text(
        json.dumps(
            {
                "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "source": BASE_URL,
                "operations": operations,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KiB)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
