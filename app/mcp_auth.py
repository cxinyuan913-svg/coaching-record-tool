"""MCP 端點的驗證：OAuth 2.1（PKCE、動態用戶端註冊、refresh token 輪替）＋備案的
固定 Bearer Token 檔。

為什麼自己寫、不用 MCP 官方 SDK：SDK 要額外裝十幾個套件（cryptography、pyjwt…），
跟目前鎖定的 FastAPI／Starlette 版本也要另外驗證。這裡需要的只是一個單一使用者的
授權伺服器，標準流程不長，用既有的 FastAPI 寫完就好。

設計重點：
- 授權頁要求輸入「後台密碼」，驗證與輸錯鎖定直接用 app/web_auth.py 那一份。
- 跟網頁登入完全獨立：不發 cookie、不用 session_secret.txt；改後台密碼不會讓 MCP
  授權失效，撤銷 MCP 授權（python -m app.mcp_admin revoke ...）也不影響網頁登入。
- token 只存 SHA-256 雜湊。access token 1 小時、refresh token 30 天，每次換發都輪替。
- scope 分 read（唯讀工具）與 write（寫入工具），沒指定就兩個都給。
- 備案：mcp_api_token.txt（類似 app/auth.py 的外部系統 token），不支援 OAuth 的
  用戶端可以直接帶 `Authorization: Bearer <檔案內容>`。換掉檔案內容即撤銷，不必重啟。
"""
import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app import models, web_auth
from app.database import get_db
from app.timeutil import now_taipei

_ROOT = Path(__file__).resolve().parent.parent

API_TOKEN_FILE = Path(os.environ.get("MCP_API_TOKEN_FILE", _ROOT / "mcp_api_token.txt"))
API_TOKEN_CLIENT_ID = "api-token-file"

ACCESS_TOKEN_SECONDS = 3600
REFRESH_TOKEN_SECONDS = 30 * 24 * 3600
AUTH_CODE_SECONDS = 300
MAX_ACTIVE_CLIENTS = 50  # 防止動態註冊被拿來灌資料庫；正常只會有個位數

SCOPES = ("read", "write")
DEFAULT_SCOPE = "read write"
AUTH_METHODS = ("none", "client_secret_post", "client_secret_basic")


# ---------- 備案 token 檔 ----------


def ensure_api_token_file() -> None:
    """啟動時呼叫：檔案不存在或是空的就產生一組（跟 app/auth.py 的外部系統 token 一樣）。"""
    try:
        if API_TOKEN_FILE.exists() and API_TOKEN_FILE.read_text(encoding="utf-8").strip():
            return
        API_TOKEN_FILE.write_text(secrets.token_urlsafe(32), encoding="utf-8")
    except OSError:
        # Docker 掛載不存在的檔案會被建成資料夾；當作備案停用，不讓整個網站起不來
        pass


def _read_api_token() -> str | None:
    """每次請求都重讀，換掉檔案內容就立即生效（撤銷不用重啟）。"""
    try:
        content = API_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return content or None


# ---------- 共用工具 ----------


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def base_url(request: Request) -> str:
    """對外網址。雲端版經過 Caddy，協定看 X-Forwarded-Proto；也可用環境變數固定。"""
    configured = os.environ.get("MCP_PUBLIC_BASE_URL")
    if configured:
        return configured.rstrip("/")
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


def resource_url(request: Request) -> str:
    return f"{base_url(request)}/mcp"


def resource_metadata_url(request: Request) -> str:
    return f"{base_url(request)}/.well-known/oauth-protected-resource/mcp"


def _normalize_scope(raw: str | None) -> str | None:
    """回傳整理過的 scope 字串；有不認得的 scope 回 None。"""
    if not raw or not raw.strip():
        return DEFAULT_SCOPE
    requested = raw.split()
    if any(s not in SCOPES for s in requested):
        return None
    return " ".join(s for s in SCOPES if s in requested)


def _valid_redirect_uri(uri: str) -> bool:
    """只接受 https，或本機回呼（http://localhost、127.0.0.1、[::1]）；不可帶 #fragment。"""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return False
    if parts.fragment or not parts.netloc:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")


async def _form(request: Request) -> dict[str, str]:
    """解析 application/x-www-form-urlencoded（不依賴 python-multipart）。"""
    body = (await request.body()).decode("utf-8", errors="replace")
    return dict(parse_qsl(body, keep_blank_values=True))


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


# ---------- 驗證 MCP 請求 ----------


@dataclass
class McpPrincipal:
    client_id: str
    scopes: set[str] = field(default_factory=set)


def authenticate(request: Request, db: Session) -> McpPrincipal | None:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    token = token.strip()

    file_token = _read_api_token()
    if file_token is not None and hmac.compare_digest(token, file_token):
        return McpPrincipal(API_TOKEN_CLIENT_ID, set(SCOPES))

    row = (
        db.query(models.McpOAuthToken)
        .filter(models.McpOAuthToken.token_hash == hash_secret(token), models.McpOAuthToken.kind == "access")
        .first()
    )
    if row is None or row.revoked or row.expires_at <= now_taipei():
        return None
    client = _get_client(db, row.client_id)
    if client is None:
        return None
    return McpPrincipal(row.client_id, set(row.scope.split()))


def unauthorized_response(request: Request) -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_token", "error_description": "缺少或無效的 access token"},
        status_code=401,
        headers={
            "WWW-Authenticate": f'Bearer resource_metadata="{resource_metadata_url(request)}"',
        },
    )


# ---------- 用戶端、token 存取 ----------


def _get_client(db: Session, client_id: str | None) -> models.McpOAuthClient | None:
    if not client_id:
        return None
    client = db.query(models.McpOAuthClient).filter(models.McpOAuthClient.client_id == client_id).first()
    if client is None or client.revoked:
        return None
    return client


def _issue_tokens(db: Session, client_id: str, scope: str) -> dict:
    access = secrets.token_urlsafe(32)
    refresh = secrets.token_urlsafe(32)
    now = now_taipei()
    db.add_all(
        [
            models.McpOAuthToken(
                token_hash=hash_secret(access),
                kind="access",
                client_id=client_id,
                scope=scope,
                expires_at=now + timedelta(seconds=ACCESS_TOKEN_SECONDS),
            ),
            models.McpOAuthToken(
                token_hash=hash_secret(refresh),
                kind="refresh",
                client_id=client_id,
                scope=scope,
                expires_at=now + timedelta(seconds=REFRESH_TOKEN_SECONDS),
            ),
        ]
    )
    db.commit()
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_SECONDS,
        "refresh_token": refresh,
        "scope": scope,
    }


def revoke_client(db: Session, client_id: str) -> bool:
    """撤銷一個用戶端與它所有的 token（給 app/mcp_admin.py 用）。"""
    client = db.query(models.McpOAuthClient).filter(models.McpOAuthClient.client_id == client_id).first()
    if client is None:
        return False
    client.revoked = True
    db.query(models.McpOAuthToken).filter(models.McpOAuthToken.client_id == client_id).update(
        {"revoked": True}
    )
    db.commit()
    return True


# 授權碼只活 5 分鐘、只能用一次，放記憶體即可（單一 uvicorn 程序）
_auth_codes: dict[str, dict] = {}


def reset_auth_codes() -> None:
    """測試用。"""
    _auth_codes.clear()


def _store_auth_code(**data) -> str:
    now = time.time()
    for key in [k for k, v in _auth_codes.items() if v["expires"] < now]:
        del _auth_codes[key]
    code = secrets.token_urlsafe(32)
    _auth_codes[hash_secret(code)] = {**data, "expires": now + AUTH_CODE_SECONDS}
    return code


def _pkce_ok(verifier: str, challenge: str) -> bool:
    digest = hashlib.sha256(verifier.encode()).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return hmac.compare_digest(computed, challenge)


# ---------- 端點 ----------

router = APIRouter(tags=["mcp-oauth"])


def _protected_resource_metadata(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "resource": resource_url(request),
            "authorization_servers": [base_url(request)],
            "scopes_supported": list(SCOPES),
            "bearer_methods_supported": ["header"],
            "resource_name": "羽球教練紀錄工具",
        }
    )


@router.get("/.well-known/oauth-protected-resource", include_in_schema=False)
def protected_resource_metadata_root(request: Request):
    return _protected_resource_metadata(request)


@router.get("/.well-known/oauth-protected-resource/mcp", include_in_schema=False)
def protected_resource_metadata(request: Request):
    return _protected_resource_metadata(request)


@router.get("/.well-known/oauth-authorization-server", include_in_schema=False)
def authorization_server_metadata(request: Request):
    base = base_url(request)
    return JSONResponse(
        {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "revocation_endpoint": f"{base}/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": list(AUTH_METHODS),
            "revocation_endpoint_auth_methods_supported": list(AUTH_METHODS),
            "scopes_supported": list(SCOPES),
        }
    )


@router.post("/oauth/register", include_in_schema=False)
async def register_client(request: Request, db: Session = Depends(get_db)):
    """RFC 7591 動態用戶端註冊。註冊本身不需要密碼（拿到 client_id 也沒用，授權時
    一樣要輸入後台密碼），但限制同時存在的用戶端數量。"""
    try:
        meta = await request.json()
    except ValueError:
        return _oauth_error("invalid_client_metadata", "請送 JSON")
    if not isinstance(meta, dict):
        return _oauth_error("invalid_client_metadata", "請送 JSON 物件")

    redirect_uris = meta.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list)
        or not redirect_uris
        or not all(isinstance(u, str) and _valid_redirect_uri(u) for u in redirect_uris)
    ):
        return _oauth_error(
            "invalid_redirect_uri", "redirect_uris 必須是 https（或本機 http://localhost）網址的清單"
        )

    method = meta.get("token_endpoint_auth_method") or "client_secret_post"
    if method not in AUTH_METHODS:
        return _oauth_error("invalid_client_metadata", f"不支援的 token_endpoint_auth_method：{method}")

    grant_types = meta.get("grant_types") or ["authorization_code", "refresh_token"]
    if not isinstance(grant_types, list) or not set(grant_types) <= {"authorization_code", "refresh_token"}:
        return _oauth_error("invalid_client_metadata", "只支援 authorization_code、refresh_token")
    response_types = meta.get("response_types") or ["code"]
    if response_types != ["code"]:
        return _oauth_error("invalid_client_metadata", "只支援 response_types=code")

    scope = _normalize_scope(meta.get("scope"))
    if scope is None:
        return _oauth_error("invalid_client_metadata", f"scope 只能是 {' '.join(SCOPES)}")

    active = db.query(models.McpOAuthClient).filter(models.McpOAuthClient.revoked.is_(False)).count()
    if active >= MAX_ACTIVE_CLIENTS:
        return _oauth_error(
            "invalid_client_metadata", "已註冊的用戶端太多，請先用 python -m app.mcp_admin 撤銷用不到的"
        )

    client_name = meta.get("client_name")
    if not isinstance(client_name, str):
        client_name = None
    client_id = secrets.token_urlsafe(16)
    client_secret = None if method == "none" else secrets.token_urlsafe(32)
    db.add(
        models.McpOAuthClient(
            client_id=client_id,
            client_name=(client_name or "")[:200] or None,
            redirect_uris=json.dumps(redirect_uris),
            token_endpoint_auth_method=method,
            client_secret_hash=hash_secret(client_secret) if client_secret else None,
        )
    )
    db.commit()

    body = {
        "client_id": client_id,
        "client_id_issued_at": int(time.time()),
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "token_endpoint_auth_method": method,
        "grant_types": grant_types,
        "response_types": ["code"],
        "scope": scope,
    }
    if client_secret:
        body["client_secret"] = client_secret
        body["client_secret_expires_at"] = 0
    return JSONResponse(body, status_code=201, headers={"Cache-Control": "no-store"})


# ---- 授權頁 ----

_PAGE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}

_AUTHORIZE_FIELDS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "code_challenge",
    "code_challenge_method",
    "state",
    "scope",
    "resource",
)


def _error_page(message: str, status: int = 400) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<title>授權失敗</title><link rel="stylesheet" href="/static/css/style.css"></head>
<body><main style="max-width:420px;margin:60px auto"><h1>無法授權</h1>
<p>{html.escape(message)}</p></main></body></html>""",
        status_code=status,
        headers=_PAGE_HEADERS,
    )


def _login_page(params: dict, client: models.McpOAuthClient, error: str | None = None, status: int = 200):
    hidden = "\n".join(
        f'<input type="hidden" name="{name}" value="{html.escape(params.get(name) or "")}">'
        for name in _AUTHORIZE_FIELDS
    )
    name = html.escape(client.client_name or "外部助理")
    scope = params.get("scope_effective") or DEFAULT_SCOPE
    scope_text = "讀取與修改" if "write" in scope.split() else "讀取（不能修改）"
    error_html = f'<p style="color:#c0392b">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(
        f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>授權外部助理</title><link rel="stylesheet" href="/static/css/style.css"></head>
<body><main style="max-width:420px;margin:60px auto">
<h1>授權外部助理</h1>
<p>「{name}」要求存取羽球教練紀錄工具（權限：{scope_text}課程、套組、學生與收款資料）。</p>
<p>輸入後台密碼即同意授權。之後可用 <code>python -m app.mcp_admin</code> 隨時撤銷，不影響網頁登入。</p>
{error_html}
<form method="post" action="/oauth/authorize">
{hidden}
<label>後台密碼 <input type="password" name="password" autocomplete="current-password" autofocus></label>
<p><button type="submit" name="decision" value="allow">同意授權</button>
<button type="submit" name="decision" value="deny" class="secondary">拒絕</button></p>
</form></main></body></html>""",
        status_code=status,
        headers=_PAGE_HEADERS,
    )


def _redirect_with(redirect_uri: str, **params) -> RedirectResponse:
    query = urlencode({k: v for k, v in params.items() if v})
    sep = "&" if urlsplit(redirect_uri).query else "?"
    return RedirectResponse(f"{redirect_uri}{sep}{query}", status_code=302, headers={"Cache-Control": "no-store"})


def _check_authorize_request(db: Session, params: dict):
    """回傳 (client, redirect_uri, 錯誤回應)。client／redirect_uri 有問題時不能轉址回去，
    只能顯示錯誤頁；其他錯誤照 OAuth 規定轉回 redirect_uri 帶 error。"""
    client = _get_client(db, params.get("client_id"))
    if client is None:
        return None, None, _error_page("找不到這個用戶端（client_id），可能已被撤銷，請重新連線")
    registered = json.loads(client.redirect_uris)
    redirect_uri = params.get("redirect_uri") or (registered[0] if len(registered) == 1 else "")
    if redirect_uri not in registered:
        return client, None, _error_page("redirect_uri 跟註冊時不符")

    state = params.get("state")
    if params.get("response_type") != "code":
        return client, redirect_uri, _redirect_with(redirect_uri, error="unsupported_response_type", state=state)
    if not params.get("code_challenge") or params.get("code_challenge_method") != "S256":
        return client, redirect_uri, _redirect_with(
            redirect_uri, error="invalid_request", error_description="需要 PKCE（S256）", state=state
        )
    scope = _normalize_scope(params.get("scope"))
    if scope is None:
        return client, redirect_uri, _redirect_with(redirect_uri, error="invalid_scope", state=state)
    params["scope_effective"] = scope
    return client, redirect_uri, None


@router.get("/oauth/authorize", include_in_schema=False)
def authorize_page(request: Request, db: Session = Depends(get_db)):
    params = {k: request.query_params.get(k) for k in _AUTHORIZE_FIELDS}
    client, _, error = _check_authorize_request(db, params)
    if error is not None:
        return error
    return _login_page(params, client)


@router.post("/oauth/authorize", include_in_schema=False)
async def authorize_submit(request: Request, db: Session = Depends(get_db)):
    form = await _form(request)
    params = {k: form.get(k) for k in _AUTHORIZE_FIELDS}
    client, redirect_uri, error = _check_authorize_request(db, params)
    if error is not None:
        return error

    if form.get("decision") == "deny":
        return _redirect_with(redirect_uri, error="access_denied", state=params.get("state"))

    failure = web_auth.attempt_password(request, form.get("password") or "")
    if failure is not None:
        return _login_page(params, client, error=failure[1], status=failure[0])

    code = _store_auth_code(
        client_id=client.client_id,
        redirect_uri=redirect_uri,
        code_challenge=params["code_challenge"],
        scope=params["scope_effective"],
    )
    return _redirect_with(redirect_uri, code=code, state=params.get("state"))


# ---- token ----


def _authenticate_client(request: Request, db: Session, form: dict):
    """依用戶端註冊的方式驗證；回傳 (client, 錯誤回應)。"""
    client_id = form.get("client_id")
    secret = form.get("client_secret")
    header = request.headers.get("authorization") or ""
    if header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(header[6:].strip()).decode()
            basic_id, _, basic_secret = decoded.partition(":")
        except (ValueError, UnicodeDecodeError):
            return None, _oauth_error("invalid_client", "Authorization 標頭格式錯誤", 401)
        client_id, secret = unquote(basic_id), unquote(basic_secret)

    client = _get_client(db, client_id)
    if client is None:
        return None, _oauth_error("invalid_client", "找不到這個用戶端或已被撤銷", 401)
    if client.token_endpoint_auth_method != "none":
        if not secret or not hmac.compare_digest(hash_secret(secret), client.client_secret_hash or ""):
            return None, _oauth_error("invalid_client", "client_secret 錯誤", 401)
    return client, None


@router.post("/oauth/token", include_in_schema=False)
async def token_endpoint(request: Request, db: Session = Depends(get_db)):
    form = await _form(request)
    client, error = _authenticate_client(request, db, form)
    if error is not None:
        return error

    grant_type = form.get("grant_type")
    if grant_type == "authorization_code":
        data = _auth_codes.pop(hash_secret(form.get("code") or ""), None)
        if data is None or data["expires"] < time.time() or data["client_id"] != client.client_id:
            return _oauth_error("invalid_grant", "授權碼無效、已使用或已過期")
        if form.get("redirect_uri") and form["redirect_uri"] != data["redirect_uri"]:
            return _oauth_error("invalid_grant", "redirect_uri 跟授權時不符")
        if not _pkce_ok(form.get("code_verifier") or "", data["code_challenge"]):
            return _oauth_error("invalid_grant", "PKCE code_verifier 驗證失敗")
        return JSONResponse(_issue_tokens(db, client.client_id, data["scope"]), headers={"Cache-Control": "no-store"})

    if grant_type == "refresh_token":
        row = (
            db.query(models.McpOAuthToken)
            .filter(
                models.McpOAuthToken.token_hash == hash_secret(form.get("refresh_token") or ""),
                models.McpOAuthToken.kind == "refresh",
            )
            .first()
        )
        if row is None or row.revoked or row.expires_at <= now_taipei() or row.client_id != client.client_id:
            return _oauth_error("invalid_grant", "refresh token 無效、已撤銷或已過期")
        scope = row.scope
        if form.get("scope"):
            requested = _normalize_scope(form["scope"])
            if requested is None or not set(requested.split()) <= set(row.scope.split()):
                return _oauth_error("invalid_scope", "不能要求比原本更大的權限")
            scope = requested
        row.revoked = True  # 輪替：舊的 refresh token 立即作廢
        return JSONResponse(_issue_tokens(db, client.client_id, scope), headers={"Cache-Control": "no-store"})

    return _oauth_error("unsupported_grant_type", "只支援 authorization_code、refresh_token")


@router.post("/oauth/revoke", include_in_schema=False)
async def revoke_endpoint(request: Request, db: Session = Depends(get_db)):
    """RFC 7009：撤銷單一 token。不管 token 存不存在都回 200。"""
    form = await _form(request)
    client, error = _authenticate_client(request, db, form)
    if error is not None:
        return error
    token = form.get("token") or ""
    db.query(models.McpOAuthToken).filter(
        models.McpOAuthToken.token_hash == hash_secret(token),
        models.McpOAuthToken.client_id == client.client_id,
    ).update({"revoked": True})
    db.commit()
    return Response(status_code=200, headers={"Cache-Control": "no-store"})
