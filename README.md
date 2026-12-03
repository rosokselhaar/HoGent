# Ans MCP server

An MCP server for the [Ans](https://ans.app) API (v2 and beta), driven by the
bundled OpenAPI spec instead of one tool per endpoint.

| Tool | What it does |
| --- | --- |
| `ans_whoami` | The token's user, including `school_id` |
| `ans_list_endpoints` | Find endpoints by keyword, method or API version (no API call) |
| `ans_describe_endpoint` | Parameters, request body schema, example response (no API call) |
| `ans_get` | Any GET endpoint; `fields` to trim records, `fetch_all` to follow pages |
| `ans_search` | The `/search/<resource>` endpoints with `attribute:value` queries |
| `ans_write` | POST / PATCH / PUT / DELETE on the live environment |

## Setup

### 1. Install

```
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

(On macOS/Linux use `.venv/bin/python` instead of `.venv\Scripts\python`.)

### 2. Create an Ans API token

Sign in to Ans and create a token at <https://ans.app/users/api_tokens>. The
server acts with the rights of the user who created the token.

### 3. Give the token to the server

The server reads the token from the `ANS_API_TOKEN` environment variable and
from nowhere else. **Never write the token in a file inside this repository.**
Put it in one of these places:

**Claude Code (recommended).** Pass it with `-e` when you register the server:

```
claude mcp add ans --scope local -e ANS_API_TOKEN=<your token> -- <abs path>\.venv\Scripts\python.exe <abs path>\ans_mcp\server.py
```

With `--scope local` the token is stored in `~/.claude.json` in your home
folder, outside this repository.

**Other MCP clients (Claude Desktop, etc.).** Put it in the `env` block of the
server entry in the client's own config file:

```json
{
  "mcpServers": {
    "ans": {
      "command": "<abs path>\\.venv\\Scripts\\python.exe",
      "args": ["<abs path>\\ans_mcp\\server.py"],
      "env": { "ANS_API_TOKEN": "<your token>" }
    }
  }
}
```

If you use a project-level `.mcp.json` for this, keep it out of git: `.mcp.json`
and `.env` are already listed in `.gitignore` for that reason.

**Running it by hand.** Set the variable in your shell first:

```
$env:ANS_API_TOKEN = "<your token>"     # PowerShell
export ANS_API_TOKEN="<your token>"     # bash / zsh
```

If a token ever ends up in a commit, revoke it at
<https://ans.app/users/api_tokens> and create a new one.

## Environment variables

| Variable | Default | |
| --- | --- | --- |
| `ANS_API_TOKEN` | required | Bearer token |
| `ANS_BASE_URL` | `https://ans.app` | |
| `ANS_READ_ONLY` | off | `1` leaves out `ans_write` |
| `ANS_MAX_RESPONSE_CHARS` | `80000` | Longer results are trimmed |

## Updating the spec

`ans_mcp/spec.json` is compiled from the Ans OpenAPI documents. Refresh it with:

```
.venv\Scripts\python -m ans_mcp.update_spec
```
