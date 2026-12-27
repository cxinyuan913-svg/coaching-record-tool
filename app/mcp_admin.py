"""管理 MCP 授權（外部助理）：列出、撤銷 OAuth 用戶端。不會印出任何 token。

    python -m app.mcp_admin list               列出所有用戶端
    python -m app.mcp_admin revoke <client_id> 撤銷一個用戶端（它的 token 全部失效）
    python -m app.mcp_admin revoke --all       撤銷全部用戶端

雲端版在 VPS 上執行：
    docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.mcp_admin list

跟網頁登入互相獨立：撤銷這裡不會登出網頁，改後台密碼也不會讓這裡失效。
備案的 mcp_api_token.txt 不在這裡管：換掉檔案內容即撤銷（不用重啟）。
"""
import sys

from app import models
from app.database import Base, SessionLocal, engine
from app.mcp_auth import revoke_client
from app.timeutil import now_taipei


def _list() -> None:
    with SessionLocal() as db:
        clients = db.query(models.McpOAuthClient).order_by(models.McpOAuthClient.id).all()
        if not clients:
            print("目前沒有任何 MCP 用戶端")
            return
        now = now_taipei()
        for c in clients:
            active = (
                db.query(models.McpOAuthToken)
                .filter(
                    models.McpOAuthToken.client_id == c.client_id,
                    models.McpOAuthToken.revoked.is_(False),
                    models.McpOAuthToken.expires_at > now,
                )
                .count()
            )
            status = "已撤銷" if c.revoked else f"有效（{active} 個未過期 token）"
            print(f"{c.client_id}\t{c.client_name or '（未命名）'}\t建立於 {c.created_at:%Y-%m-%d %H:%M}\t{status}")


def _revoke(target: str) -> int:
    with SessionLocal() as db:
        if target == "--all":
            ids = [
                cid
                for (cid,) in db.query(models.McpOAuthClient.client_id).filter(
                    models.McpOAuthClient.revoked.is_(False)
                )
            ]
            for cid in ids:
                revoke_client(db, cid)
            print(f"已撤銷 {len(ids)} 個用戶端")
            return 0
        if revoke_client(db, target):
            print(f"已撤銷 {target}")
            return 0
        print(f"找不到用戶端 {target}")
        return 1


def main(argv: list[str]) -> int:
    Base.metadata.create_all(bind=engine)  # 新表還沒建過時也能執行
    if argv[:1] == ["list"]:
        _list()
        return 0
    if len(argv) == 2 and argv[0] == "revoke":
        return _revoke(argv[1])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
