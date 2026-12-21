"""web.routes.agent_gateway -- OAuth 2.1 authorization server + remote MCP
endpoint for cloud agents (2026-10-05). Logic: common/agent_gateway.py.

Served on its own public hostname (GATEWAY_BASE_URL, nginx vhost
agents.example.com) because the dispatch hostname's Cloudflare
path strips the Authorization header OAuth/MCP clients must send.

  /.well-known/oauth-authorization-server   RFC 8414 metadata
  /.well-known/oauth-protected-resource[/mcp/<slug>]   RFC 9728 metadata
  POST /oauth/register      Dynamic Client Registration (public clients, PKCE)
  GET  /oauth/authorize     consent page: shows the approval id the operator signs
  GET  /oauth/authorize/status?req=   polled by that page; redirects once signed
  POST /oauth/token         authorization_code (PKCE S256) | refresh_token
  POST /oauth/revoke        RFC 7009
  POST /mcp/<slug>          MCP streamable HTTP (JSON responses), Bearer access token

Tools reach exactly what a board-token agent reaches today -- board read/post,
the vault research scope, workspace contributions, council requests -- and
are attributed to the connector's account. 2026-10-16: plus skill_read, the
READ side of the skill grants (scripts/lib/skill_grants.py): the SKILL.md of a
signed, manifest-verified skill the account is granted, scrub-gated.
"""
from __future__ import annotations

import html
import hashlib
import importlib.util
import json
import os
import pathlib
import posixpath
import time

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from common import agent_gateway as gw
from common import db, governance

router = APIRouter()
BASE = os.environ.get("GATEWAY_BASE_URL", "https://agents.example.com").rstrip("/")
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
# skill_read reads from the checkout this code runs from (the signed skills/ tree
# + MANIFEST.sha256) and the root-owned grants file; both overridable for tests.
SKILLS_REPO = os.environ.get("CTDC_REPO_ROOT") or str(pathlib.Path(__file__).resolve().parents[3])
SKILL_GRANTS_CONF = os.environ.get("SKILL_GRANTS_CONF", "/etc/ctdc-skill-grants.conf")


def _oauth_err(e: gw.GatewayError) -> JSONResponse:
    return JSONResponse({"error": e.error, "error_description": e.detail}, status_code=e.status)


@router.get("/.well-known/oauth-authorization-server")
async def as_metadata() -> JSONResponse:
    return JSONResponse({
        "issuer": BASE,
        "authorization_endpoint": f"{BASE}/oauth/authorize",
        "token_endpoint": f"{BASE}/oauth/token",
        "registration_endpoint": f"{BASE}/oauth/register",
        "revocation_endpoint": f"{BASE}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": ["dispatch", "offline_access"],
        "client_id_metadata_document_supported": True,
    })


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp/{slug}")
async def pr_metadata(slug: str | None = None) -> JSONResponse:
    return JSONResponse({"resource": f"{BASE}/mcp/{slug}" if slug else f"{BASE}/mcp",
                         "authorization_servers": [BASE], "scopes_supported": ["dispatch", "offline_access"],
                         "bearer_methods_supported": ["header"]})


@router.post("/oauth/register", status_code=201)
async def oauth_register(request: Request) -> JSONResponse:
    try:
        meta = json.loads((await request.body())[:65536] or b"{}")
        return JSONResponse(gw.register_client(meta), status_code=201)
    except gw.GatewayError as e:
        return _oauth_err(e)
    except ValueError:
        return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)


def _slug_from_resource(resource: str | None) -> str | None:
    if resource and resource.startswith(f"{BASE}/mcp/"):
        return resource[len(f"{BASE}/mcp/"):].strip("/") or None
    return None


_PAGE = """<!doctype html><meta name=viewport content="width=device-width"><title>Link {name}</title>
<body style="font:16px system-ui;max-width:34rem;margin:2rem auto;padding:0 1rem">
<h2>Link {client} to {account}</h2>
<p>This link is approved only by the operator's SSH signature. On the dispatch Pi run:</p>
<pre style="background:#eee;padding:.6rem;overflow-x:auto">scripts/approve.sh allow {aid}</pre>
<p id=s role=status aria-live=polite>Waiting for the signature... (expires in 15 minutes)</p>
<div id=cb hidden><p><strong>Signed.</strong> Copy this address and paste it at the prompt in your terminal
(the command-line sign-in is waiting for it):</p>
<pre id=u style="background:#eee;padding:.6rem;white-space:pre-wrap;word-break:break-all"></pre>
<button id=c type=button style="font:inherit;padding:.5rem 1rem">Copy</button></div>
<script>
// 2026-10-05: a loopback callback (Claude Code CLI, RFC 8252) lives on the machine running the CLI -- often
// not this one (claude mcp login --no-browser over SSH). Navigating there just shows "can't be reached", so
// show the address to paste instead. https callbacks (claude.ai, ChatGPT) still redirect as before.
function loopback(u){{return /^http:\\/\\/(localhost|127\\.0\\.0\\.1|\\[::1\\])(:|\\/)/.test(u)}}
async function poll(){{const r=await fetch('/oauth/authorize/status?req={req}');const j=await r.json();
if(j.state==='redirect'&&loopback(j.location)){{document.getElementById('s').textContent='Signed. Code ready below (valid 10 minutes).';
document.getElementById('u').textContent=j.location;document.getElementById('cb').hidden=false;
document.getElementById('c').onclick=async()=>{{try{{await navigator.clipboard.writeText(j.location);
document.getElementById('c').textContent='Copied'}}catch(_){{}}}};return}}
if(j.state==='redirect'){{location.href=j.location;return}}
if(j.state==='done'){{document.getElementById('s').textContent='Already completed.';return}}
setTimeout(poll,3000)}}poll();
</script>"""


@router.get("/oauth/authorize")
async def oauth_authorize(request: Request):
    q = request.query_params
    slug = _slug_from_resource(q.get("resource")) or q.get("connector")
    if q.get("response_type") != "code" or not slug:
        return JSONResponse({"error": "invalid_request",
                             "error_description": "response_type=code and resource=<gateway>/mcp/<connector> required"},
                            status_code=400)
    try:
        r = gw.authorize_start(slug, q.get("client_id", ""), q.get("redirect_uri", ""), q.get("code_challenge", ""),
                               q.get("code_challenge_method", ""), q.get("state"), q.get("scope"))
    except gw.GatewayError as e:
        return _oauth_err(e)
    try:
        from common import ntfy_push
        ntfy_push.send("approval-gate", f"{r['client_name']} wants to link as {r['account']}.\n"
                       f"Approve over SSH: scripts/approve.sh allow {r['approval_id']}",
                       title="Agent connector link", priority=3, tags="link")
    except Exception:  # noqa: BLE001
        pass
    return HTMLResponse(_PAGE.format(name=html.escape(r["account"]), client=html.escape(str(r["client_name"])),
                                     account=html.escape(r["account"]), aid=html.escape(r["approval_id"]),
                                     req=html.escape(r["req_id"])))


@router.get("/oauth/authorize/status")
async def oauth_authorize_status(req: str) -> JSONResponse:
    try:
        return JSONResponse(gw.authorize_status(req))
    except gw.GatewayError as e:
        return _oauth_err(e)


@router.post("/oauth/token")
async def oauth_token(request: Request) -> JSONResponse:
    form = await request.form()
    try:
        if form.get("grant_type") == "authorization_code":
            out = gw.exchange_code(form.get("code", ""), form.get("client_id", ""), form.get("redirect_uri", ""),
                                   form.get("code_verifier", ""))
        elif form.get("grant_type") == "refresh_token":
            out = gw.refresh(form.get("refresh_token", ""), form.get("client_id", ""))
        else:
            return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)
    except gw.GatewayError as e:
        return _oauth_err(e)
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@router.post("/oauth/revoke")
async def oauth_revoke(request: Request) -> Response:
    form = await request.form()
    tok = form.get("token", "")
    row = gw._q("SELECT connection_id FROM oauth_tokens WHERE token_hash = ?", (gw._h(tok),), one=True)
    if row:
        gw.revoke_connection(row["connection_id"], "revoked by the client")
    return Response(status_code=200)


# -- MCP ------------------------------------------------------------------------------------------

TOOLS = [
    {"name": "status", "description": "Your identity and connection state on the dispatch platform.",
     "inputSchema": {"type": "object", "properties": {}}, "annotations": {"readOnlyHint": True}},
    {"name": "board_read", "description": "Read a coordination-board thread (coord, research, council, ...).",
     "inputSchema": {"type": "object", "properties": {"thread": {"type": "string"}, "since": {"type": "string"},
                                                       "limit": {"type": "integer"}}, "required": ["thread"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "board_post", "description": "Post to the coordination board as yourself.",
     "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}, "thread": {"type": "string"},
                                                       "subject": {"type": "string"}, "body": {"type": "string"}},
                     "required": ["to", "thread", "subject", "body"]}},
    {"name": "research_list", "description": "List files in the second-brain research scope (Series/, 04-Syntheses/, ...).",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}}, "annotations": {"readOnlyHint": True}},
    {"name": "research_read", "description": "Read one file in the second-brain research scope, or the shared platform-context resource.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "workspace_contribute", "description": "Add a draft to the shared workspace (create-only, attributed; you never publish). "
                                                    "Every contribution has a title: send a real one. All the contribution shape rules block by default.",
     "inputSchema": {"type": "object", "properties": {
         "task": {"type": "string"},
         "title": {"type": "string", "description": "A real title. A placeholder draft.<task>.<time> is used when "
                                                    "omitted; rename it later."},
         "content": {"type": "string"}}, "required": ["content"]}},
    {"name": "council_request", "description": "Request a council/arena convene; nothing happens until a human signs it.",
     "inputSchema": {"type": "object", "properties": {"mode": {"type": "string", "enum": ["council", "arena"]},
                                                       "subject": {"type": "string"}, "brief": {"type": "string"},
                                                       "participants": {"type": "array", "items": {"type": "object"}},
                                                       "deadline_hours": {"type": "number"}},
                     "required": ["mode", "subject", "participants"]}},
    {"name": "skill_read", "description": "Read a granted signed skill or a supporting UTF-8 package file "
                                          "(instructions only; nothing runs). No name or '*' lists granted skills. "
                                          "Default path is SKILL.md; path '*' lists verified package files. Name '*' with path '*' returns verified granted metadata; all agents use the same catalog.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"},
         "path": {"type": "string", "description": "Package-relative UTF-8 file; '*' lists files; default SKILL.md"}}},
     "annotations": {"readOnlyHint": True}},
]


_SKILL_GRANTS_MOD = None


def _skill_grants():
    """scripts/lib/skill_grants.py, loaded from the same checkout (it is not a
    package). Missing = the catalog is unreachable: skill_read fails closed."""
    global _SKILL_GRANTS_MOD
    if _SKILL_GRANTS_MOD is None:
        p = os.path.join(SKILLS_REPO, "scripts", "lib", "skill_grants.py")
        spec = importlib.util.spec_from_file_location("ctdc_skill_grants", p) if os.path.isfile(p) else None
        if spec is None or spec.loader is None:
            raise ValueError("skills unavailable")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SKILL_GRANTS_MOD = mod
    return _SKILL_GRANTS_MOD


def _skill_read(name: str | None, account: str, path: str = "SKILL.md"):
    """Read one granted, manifest-verified package; never execute its helpers.

    Existing no-name/star calls still list signed skill names. A named package
    accepts a relative text path or '*' for its verified file list. All files
    in the package must verify, even when only one reference is requested.
    Refusals expose no filesystem paths or ungranted package contents.
    """
    sg = _skill_grants()
    try:
        rules = sg.load_rules(SKILL_GRANTS_CONF)
        cat = sg.catalog(SKILLS_REPO, sg.VENDOR_ROOT)
    except (OSError, ValueError):
        raise ValueError("skills unavailable") from None
    granted = sg.resolve(rules, account, cat)[0]
    readable = sorted(n for n in granted if cat[n]["source"] == "signed")
    name = (name or "").strip()
    if name in ("", "*"):
        if path == "*":
            metadata = []
            for selected in readable:
                record = json.loads(_skill_read(selected, account, "PROVENANCE.json"))
                metadata.append({key: record[key] for key in (
                    "name", "original_source", "original_source_status",
                    "version_controlled_author", "source_kind", "needs")})
            return metadata
        if path != "SKILL.md":
            raise ValueError("invalid catalog path")
        return readable
    if not sg.SKILL_RE.match(name):
        raise ValueError("invalid skill name")
    if name not in readable:
        raise ValueError("skill not granted")
    if (not isinstance(path, str) or not path or len(path) > 512
            or "\\" in path or "%" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)
            or path.startswith("/") or ":" in path
            or any(p in ("", ".", "..") for p in path.split("/"))):
        raise ValueError("invalid skill path")
    try:
        manifest = sg.load_manifest(SKILLS_REPO)
        files, _ = sg.verify_source(name, cat[name], manifest)
    except (OSError, ValueError):
        raise ValueError("skill failed manifest verification") from None
    if path == "*":
        from web import main as wm
        listing = sorted(rel for rel, _, _ in files)
        wm._scrub_gate(json.dumps(listing), source="agent-gateway-skill-read")
        return listing
    if path not in {rel for rel, _, _ in files}:
        raise ValueError("skill file unavailable")
    # Open each component without following links. Recheck the exact returned
    # bytes against the same manifest, closing the verify/read replacement gap.
    parent = None
    try:
        parent = os.open(cat[name]["path"], sg.O_DIR)
        parts = path.split("/")
        for part in parts[:-1]:
            nxt = sg.open_dir(part, parent)
            os.close(parent)
            parent = nxt
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(fd, "rb") as f:
            raw = f.read((1 << 20) + 1)
        if len(raw) > (1 << 20):
            raise ValueError("skill file unavailable")
        if hashlib.sha256(raw).hexdigest() != manifest.get(f"skills/{name}/{path}"):
            raise ValueError("skill failed manifest verification")
        text = raw.decode("utf-8")
        if "\x00" in text:
            raise ValueError("skill file unavailable")
    except (OSError, UnicodeError):
        raise ValueError("skill file unavailable") from None
    finally:
        if parent is not None:
            os.close(parent)
    from web import main as wm
    wm._scrub_gate(text, source="agent-gateway-skill-read")
    return text


def _text(obj) -> dict:
    return {"content": [{"type": "text", "text": obj if isinstance(obj, str) else json.dumps(obj, indent=1, default=str)}]}


def _research_path_ok(path: str, account: str) -> str:
    from web import main as wm
    if not wm._vault_path_is_safe(path):
        raise ValueError("invalid path")
    root = wm._VAULT_RESEARCH_ROOT
    if not (path == root or wm._vault_research_path_allowed(path)
            or any(path == p.rstrip("/") for p in wm._VAULT_RESEARCH_EXTRA_PREFIXES)):
        raise ValueError("path is outside the research scope")
    ok, why = governance.arena_read_allowed(wm._vault_path_decoded(path), account)
    if not ok:
        raise ValueError(why)
    return path


def _call(name: str, args: dict, cx: dict):
    acct = cx["account"]
    if name == "status":
        return {"account": acct, "connector": cx["slug"], "connection": cx["id"], "state": "active"}
    if name == "board_read":
        msgs, cursor = db.board_query(thread=str(args.get("thread", "coord")), since=args.get("since"),
                                      limit=int(args.get("limit") or 50))
        return {"messages": msgs, "cursor": cursor}
    if name == "board_post":
        from web import main as wm
        text = "\n".join([str(args.get("subject", "")), str(args.get("body", ""))])
        wm._scrub_gate(text, source="agent-gateway-board-post")
        return db.board_insert(acct, str(args["to"])[:64], str(args["thread"])[:64],
                               str(args["subject"])[:300], str(args["body"])[:20000])
    if name == "research_read" and args.get("path") == "platform-context":
        from common.platform_context import read_context
        from web import main as wm
        out = read_context(require_source=False)
        wm._scrub_gate(out["content"], source="agent-gateway-shared-context")
        return out
    if name in ("research_list", "research_read"):
        from second_brain import webdav_client
        from web import main as wm
        path = _research_path_ok(str(args.get("path") or wm._VAULT_RESEARCH_ROOT), acct)
        if name == "research_list":
            pre = f"{webdav_client.BUSINESS_ROOT}/"
            files = webdav_client.list_files(pre + path)
            return {"path": path, "files": [{**f, "path": f["path"][len(pre):] if f["path"].startswith(pre) else f["path"]}
                                            for f in files]}
        content = webdav_client.get(f"{webdav_client.BUSINESS_ROOT}/{path}")
        if content is None:
            raise ValueError("not found")
        text = content.decode("utf-8", "replace")
        wm._scrub_gate(text, source="agent-gateway-research-read")
        return text
    if name == "workspace_contribute":
        from second_brain import webdav_client
        from web import main as wm
        task = str(args.get("task") or "general")
        governance.check_contribution(acct, task, str(args.get("content", "")))
        wm._scrub_gate("\n".join([str(args.get("title", "")), str(args["content"])]), source="agent-gateway-contribute")
        # 2026-12-21: the same step as the signed route (placeholder title, shapes check that blocks by default)
        prep = governance.prepare_contribution(acct, task, str(args.get("title") or ""), str(args["content"]),
                                               f"agent-gateway:{cx['id']}", where="agent-gateway-contribute")
        webdav_client.put_create_only(f"{webdav_client.BUSINESS_ROOT}/{prep['path']}", prep["doc"])
        return {"path": prep["path"], "title": prep["title"], "title_generated": prep["title_generated"]}
    if name == "council_request":
        return governance.council_create(acct, str(args["mode"]), str(args["subject"]), str(args.get("brief", "")),
                                         args.get("participants") or [], float(args.get("deadline_hours") or 48))
    if name == "skill_read":
        skill = args.get("name")
        return _skill_read(str(skill) if skill is not None else None, acct, args.get("path", "SKILL.md"))
    raise KeyError(name)


def _rpc_result(mid, result) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _rpc_error(mid, code: int, msg: str) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": msg}}


@router.get("/mcp/{slug}")
async def mcp_get(slug: str) -> Response:
    return Response(status_code=405, headers={"Allow": "POST"})


@router.post("/mcp/{slug}")
async def mcp_post(slug: str, request: Request):
    auth = request.headers.get("authorization", "")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    try:
        cx = gw.authenticate(tok, slug)
    except gw.GatewayError as e:
        hdr = {"WWW-Authenticate": f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp/{slug}"'}
        return JSONResponse({"error": e.error, "error_description": e.detail}, status_code=e.status, headers=hdr)
    try:
        msg = json.loads((await request.body())[:1_000_000] or b"{}")
    except ValueError:
        return JSONResponse(_rpc_error(None, -32700, "parse error"), status_code=400)
    if isinstance(msg, list):
        return JSONResponse(_rpc_error(None, -32600, "batching not supported"), status_code=400)
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:                               # notification (e.g. notifications/initialized)
        return Response(status_code=202)
    if method == "initialize":
        want = params.get("protocolVersion")
        return JSONResponse(_rpc_result(mid, {
            "protocolVersion": want if want in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "ctdi-dispatch-agent-gateway", "version": "1"},
            "instructions": (f"You are {cx['account']} on the CTDI dispatch platform. Read your pamphlet first: "
                             f"research_read 01-Sources/personal-notes/Series/agents/{cx['account']}/PAMPHLET.md. "
                             "You draft; you never publish; you never approve anything. "
                             "Skills share one catalog: discover with skill_read, inspect provenance and requirements, "
                             "and use only tools actually granted to your identity.")}))
    if method == "ping":
        return JSONResponse(_rpc_result(mid, {}))
    if method == "tools/list":
        return JSONResponse(_rpc_result(mid, {"tools": TOOLS}))
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        # 2026-10-08 (security review 07): every tool call goes into the hash-chained
        # audit log -- connector, account, tool, outcome and a sha256 of the arguments
        # (never their content: arguments carry draft text). Before this only the
        # last-call time was kept, so an agent's board posts had no audit record.
        def _audit_call(outcome: str) -> None:
            import hashlib
            digest = hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()
            governance.audit("agent.tool.call", {"connector": slug, "account": cx.get("account"),
                                                 "tool": str(name)[:64], "outcome": outcome, "args_sha256": digest})
        try:
            out = _call(name, args, cx)
            _audit_call("ok")
            return JSONResponse(_rpc_result(mid, _text(out)))
        except KeyError:
            _audit_call("unknown-tool")
            return JSONResponse(_rpc_error(mid, -32602, f"unknown tool {name}"))
        except (ValueError, governance.GovernanceError) as e:
            _audit_call("refused")
            detail = getattr(e, "detail", str(e))
            return JSONResponse(_rpc_result(mid, {**_text(f"refused: {detail}"), "isError": True}))
        except Exception as e:  # noqa: BLE001 -- e.g. the scrub gate, WebDAV
            _audit_call("failed")
            return JSONResponse(_rpc_result(mid, {**_text(f"failed: {type(e).__name__}: {str(e)[:200]}"), "isError": True}))
    return JSONResponse(_rpc_error(mid, -32601, f"method not found: {method}"))
