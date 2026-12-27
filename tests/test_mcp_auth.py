"""MCP 端點的 OAuth 2.1 授權流程（動態註冊、PKCE、refresh 輪替、撤銷）。

全部用 anon_client（沒有網頁登入的 cookie）：外部助理本來就不會有網頁 session。
"""
import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

from app import mcp_admin, web_auth
from tests.conftest import TEST_PASSWORD

REDIRECT = "https://grok.example/callback"


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(client, **meta) -> dict:
    body = {"redirect_uris": [REDIRECT], "client_name": "Grok", "token_endpoint_auth_method": "none"}
    body.update(meta)
    res = client.post("/oauth/register", json=body)
    assert res.status_code == 201, res.text
    return res.json()


def authorize_params(client_id: str, challenge: str, **extra) -> dict:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
    }
    params.update(extra)
    return params


def get_code(client, client_id: str, challenge: str, password: str = TEST_PASSWORD, **extra) -> str:
    form = {**authorize_params(client_id, challenge, **extra), "password": password, "decision": "allow"}
    res = client.post("/oauth/authorize", data=form, follow_redirects=False)
    assert res.status_code == 302, res.text
    location = urlsplit(res.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == REDIRECT
    query = parse_qs(location.query)
    assert query["state"] == ["xyz"]
    return query["code"][0]


def oauth_login(client, **register_meta) -> dict:
    """完整跑一次：註冊 → 授權頁輸入密碼 → 用授權碼換 token。回傳 token 回應＋client_id。"""
    reg = register(client, **register_meta)
    verifier, challenge = pkce_pair()
    code = get_code(client, reg["client_id"], challenge)
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "client_id": reg["client_id"],
        "code_verifier": verifier,
    }
    if "client_secret" in reg:
        data["client_secret"] = reg["client_secret"]
    res = client.post("/oauth/token", data=data)
    assert res.status_code == 200, res.text
    return {**res.json(), "client_id": reg["client_id"], "registration": reg}


def test_metadata_is_public(anon_client):
    pr = anon_client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert pr["resource"] == "http://testserver/mcp"
    assert pr["authorization_servers"] == ["http://testserver"]
    assert anon_client.get("/.well-known/oauth-protected-resource").status_code == 200

    asm = anon_client.get("/.well-known/oauth-authorization-server").json()
    assert asm["registration_endpoint"] == "http://testserver/oauth/register"
    assert asm["code_challenge_methods_supported"] == ["S256"]


def test_metadata_uses_forwarded_proto(anon_client):
    res = anon_client.get(
        "/.well-known/oauth-authorization-server",
        headers={"x-forwarded-proto": "https", "host": "admin.example.com"},
    )
    assert res.json()["issuer"] == "https://admin.example.com"


def test_full_flow_and_refresh_rotation(anon_client):
    tokens = oauth_login(anon_client)
    assert tokens["token_type"] == "Bearer"
    assert tokens["scope"] == "read write"
    assert tokens["expires_in"] == 3600

    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]},
    )
    assert res.status_code == 200, res.text
    new = res.json()
    assert new["access_token"] != tokens["access_token"]

    # 舊的 refresh token 已經輪替作廢
    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]},
    )
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_grant"


def test_authorize_page_renders_form(anon_client):
    reg = register(anon_client)
    _, challenge = pkce_pair()
    res = anon_client.get("/oauth/authorize", params=authorize_params(reg["client_id"], challenge))
    assert res.status_code == 200
    assert 'name="password"' in res.text
    assert "Grok" in res.text
    assert res.headers["x-frame-options"] == "DENY"


def test_code_is_single_use_and_pkce_checked(anon_client):
    reg = register(anon_client)
    verifier, challenge = pkce_pair()
    code = get_code(anon_client, reg["client_id"], challenge)
    bad = anon_client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "client_id": reg["client_id"], "code_verifier": "wrong"},
    )
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"
    # 驗證失敗時授權碼也已經被用掉，不能再試
    again = anon_client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "client_id": reg["client_id"], "code_verifier": verifier},
    )
    assert again.status_code == 400


def test_pkce_required(anon_client):
    reg = register(anon_client)
    params = authorize_params(reg["client_id"], "")
    res = anon_client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert res.status_code == 302
    assert "error=invalid_request" in res.headers["location"]


def test_wrong_password_and_shared_lockout(anon_client):
    reg = register(anon_client)
    _, challenge = pkce_pair()
    form = {**authorize_params(reg["client_id"], challenge), "password": "wrong", "decision": "allow"}
    for _ in range(web_auth.MAX_FAILURES):
        res = anon_client.post("/oauth/authorize", data=form, follow_redirects=False)
        assert res.status_code == 401
        assert "密碼錯誤" in res.text
    # 鎖定後連正確密碼也不行，而且跟網頁登入共用同一個計數
    form["password"] = TEST_PASSWORD
    assert anon_client.post("/oauth/authorize", data=form, follow_redirects=False).status_code == 429
    assert anon_client.post("/api/auth/login", json={"password": TEST_PASSWORD}).status_code == 429


def test_deny_redirects_with_access_denied(anon_client):
    reg = register(anon_client)
    _, challenge = pkce_pair()
    form = {**authorize_params(reg["client_id"], challenge), "password": "", "decision": "deny"}
    res = anon_client.post("/oauth/authorize", data=form, follow_redirects=False)
    assert res.status_code == 302
    assert "error=access_denied" in res.headers["location"]


def test_redirect_uri_validation(anon_client):
    res = anon_client.post("/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]})
    assert res.status_code == 400
    assert res.json()["error"] == "invalid_redirect_uri"
    # 本機回呼可以
    register(anon_client, redirect_uris=["http://localhost:6274/callback"])

    reg = register(anon_client)
    _, challenge = pkce_pair()
    params = authorize_params(reg["client_id"], challenge, redirect_uri="https://other.example/cb")
    res = anon_client.get("/oauth/authorize", params=params, follow_redirects=False)
    # redirect_uri 不符時不能轉址回去，只顯示錯誤頁
    assert res.status_code == 400
    assert "location" not in res.headers


def test_confidential_client_needs_secret(anon_client):
    tokens = oauth_login(anon_client, token_endpoint_auth_method="client_secret_post")
    reg = tokens["registration"]
    assert "client_secret" in reg
    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": reg["client_id"]},
    )
    assert res.status_code == 401 and res.json()["error"] == "invalid_client"

    basic = base64.b64encode(f"{reg['client_id']}:{reg['client_secret']}".encode()).decode()
    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        headers={"Authorization": f"Basic {basic}"},
    )
    assert res.status_code == 200, res.text


def test_scope_read_only(anon_client):
    reg = register(anon_client)
    verifier, challenge = pkce_pair()
    code = get_code(anon_client, reg["client_id"], challenge, scope="read")
    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "client_id": reg["client_id"], "code_verifier": verifier},
    )
    assert res.json()["scope"] == "read"

    _, challenge = pkce_pair()
    res = anon_client.get(
        "/oauth/authorize", params=authorize_params(reg["client_id"], challenge, scope="admin"), follow_redirects=False
    )
    assert "error=invalid_scope" in res.headers["location"]


def test_admin_revoke_invalidates_refresh(anon_client, capsys):
    tokens = oauth_login(anon_client)
    assert mcp_admin.main(["revoke", tokens["client_id"]]) == 0
    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]},
    )
    assert res.status_code == 401  # 用戶端已撤銷
    assert mcp_admin.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "已撤銷" in out
    # 不會印出任何 token
    assert tokens["access_token"] not in out and tokens["refresh_token"] not in out


def test_revoke_endpoint(anon_client):
    tokens = oauth_login(anon_client)
    res = anon_client.post("/oauth/revoke", data={"token": tokens["refresh_token"], "client_id": tokens["client_id"]})
    assert res.status_code == 200
    res = anon_client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]},
    )
    assert res.status_code == 400


def test_password_change_does_not_revoke_mcp(anon_client):
    tokens = oauth_login(anon_client)
    original = web_auth.PASSWORD_HASH_FILE.read_text(encoding="utf-8")
    try:
        web_auth.PASSWORD_HASH_FILE.write_text(web_auth.hash_password("another-password-456"), encoding="utf-8")
        res = anon_client.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"], "client_id": tokens["client_id"]},
        )
        assert res.status_code == 200, res.text
    finally:
        web_auth.PASSWORD_HASH_FILE.write_text(original, encoding="utf-8")


def test_web_login_still_works(anon_client):
    """web_auth.login 改用共用的 attempt_password 之後，網頁登入行為不變。"""
    assert anon_client.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
    res = anon_client.post("/api/auth/login", json={"password": TEST_PASSWORD})
    assert res.status_code == 204
    assert web_auth.COOKIE_NAME in res.cookies
