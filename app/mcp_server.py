"""MCP（Model Context Protocol）端點：POST /mcp，Streamable HTTP 傳輸的無狀態模式。

給外部助理（Grok Bot）直接操作後台，取代用瀏覽器點網頁。協定是 JSON-RPC 2.0：
每個 POST 帶一則訊息，有 id 的請求回 application/json，通知（沒有 id）回 202。
不開 SSE 串流、不發 Mcp-Session-Id（每個請求各自帶 token 驗證，互不相干），
所以 GET／DELETE /mcp 回 405。

驗證見 app/mcp_auth.py；工具本身見 app/mcp_tools.py（一律呼叫既有的路由函式與
package_logic，不另寫一套業務規則）。
"""
import json
import logging

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import HTTPException
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from app import mcp_auth, models
from app.database import SessionLocal
from app.mcp_tools import TOOLS, McpToolError

logger = logging.getLogger("app.mcp")

# 新到舊；用戶端要求的版本我們有支援就照用，否則回最新的
SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

SERVER_INFO = {"name": "coaching-record-tool", "title": "羽球教練紀錄工具", "version": "1.0.0"}

INSTRUCTIONS = """羽球教練（陳信遠）的課程紀錄後台。
- 日期一律 YYYY-MM-DD、時間 HH:MM，都是台灣當地時間。
- 學生、場館、套組都用 id 指定；不知道 id 時先用 list_students、list_venues、list_packages 查。
- 金額欄位：revenue_amount 是教練費，venue_fee_amount 是場地費（代收代付，不算教練收入）。
- 所有建立／改時間的操作都會檢查教練時段是否重疊（不分場館），撞課會整筆退回並說明撞到哪堂。
- 套組課改成「請假」會自動補一堂順延課並回傳；請假不能用這裡改回其他狀態（會刪掉順延堂），請教練在網頁處理。
- 收款只能標記為已收，不能改回未收。沒有任何刪除功能。
- 課程會由後台自動單向同步到教練的 Google 行事曆「羽球課表」，請不要另外寫入或修改該行事曆；同步狀態用 calendar_sync_status 查。"""


def _rpc_result(msg_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _rpc_error(msg_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _tool_result(payload, is_error: bool = False) -> dict:
    if is_error:
        return {"content": [{"type": "text", "text": str(payload)}], "isError": True}
    data = jsonable_encoder(payload)
    result = {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
        "isError": False,
    }
    if isinstance(data, dict):
        result["structuredContent"] = data
    return result


def _format_validation_error(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "參數"
        parts.append(f"{loc}：{err.get('msg')}")
    return "參數錯誤：" + "；".join(parts)


def _audit(principal: mcp_auth.McpPrincipal, tool_name: str, arguments: dict, ok: bool, detail: str) -> None:
    """寫入工具的操作紀錄：資料庫一筆＋伺服器 log 一行（docker logs 看得到）。"""
    logger.info("MCP 寫入 client=%s tool=%s ok=%s %s", principal.client_id, tool_name, ok, detail[:300])
    try:
        with SessionLocal() as db:
            db.add(
                models.McpAuditLog(
                    client_id=principal.client_id,
                    tool=tool_name,
                    arguments=json.dumps(jsonable_encoder(arguments), ensure_ascii=False),
                    ok=ok,
                    detail=detail[:2000],
                )
            )
            db.commit()
    except Exception:  # 紀錄寫不進去不能讓已經完成的操作變成失敗
        logger.exception("MCP 寫入紀錄失敗")


def _summarize(data) -> str:
    """寫入紀錄裡的結果摘要：只記影響到的 id，不記整包資料。"""
    ids: list[str] = []

    def walk(value, key=""):
        if isinstance(value, dict):
            for k, v in value.items():
                if k == "id" and isinstance(v, int):
                    ids.append(f"{key}.id={v}" if key else f"id={v}")
                else:
                    walk(v, k)
        elif isinstance(value, list):
            for v in value:
                walk(v, key)

    walk(jsonable_encoder(data))
    return "影響：" + "，".join(dict.fromkeys(ids)) if ids else "完成"


def call_tool(principal: mcp_auth.McpPrincipal, name: str, arguments) -> dict:
    """執行一個工具（同步，丟到 threadpool 跑），回傳 MCP 的 CallToolResult。"""
    tool = TOOLS.get(name)
    if tool is None:
        raise KeyError(name)
    if tool.write and "write" not in principal.scopes:
        return _tool_result("這個授權只有讀取權限（scope=read），不能執行寫入工具", is_error=True)
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return _tool_result("arguments 必須是物件", is_error=True)

    try:
        args = tool.model.model_validate(arguments)
    except ValidationError as exc:
        message = _format_validation_error(exc)
        if tool.write:
            _audit(principal, name, arguments, False, message)
        return _tool_result(message, is_error=True)

    try:
        with SessionLocal() as db:
            data = tool.func(db, args)
            # 回傳前就把 ORM 物件轉成純資料，避免 session 關閉後才去讀關聯
            data = jsonable_encoder(data)
    except (HTTPException, McpToolError) as exc:
        message = str(exc.detail)
        if tool.write:
            _audit(principal, name, args.model_dump(mode="json"), False, message)
        return _tool_result(message, is_error=True)
    except ValidationError as exc:
        message = _format_validation_error(exc)
        if tool.write:
            _audit(principal, name, args.model_dump(mode="json"), False, message)
        return _tool_result(message, is_error=True)
    except Exception as exc:
        logger.exception("MCP 工具 %s 發生未處理的錯誤", name)
        message = f"伺服器內部錯誤（{type(exc).__name__}），請查看伺服器紀錄"
        if tool.write:
            _audit(principal, name, args.model_dump(mode="json"), False, message)
        return _tool_result(message, is_error=True)

    if tool.write:
        _audit(principal, name, args.model_dump(mode="json"), True, _summarize(data))
    return _tool_result(data)


def list_tools() -> list[dict]:
    tools = []
    for tool in TOOLS.values():
        schema = tool.model.model_json_schema()
        schema.setdefault("type", "object")
        schema.setdefault("properties", {})
        tools.append(
            {
                "name": tool.name,
                "title": tool.title,
                "description": tool.description,
                "inputSchema": schema,
                "annotations": {
                    "title": tool.title,
                    "readOnlyHint": not tool.write,
                    "destructiveHint": False,  # 沒有任何刪除工具
                    "idempotentHint": tool.idempotent,
                    "openWorldHint": False,
                },
            }
        )
    return tools


async def handle_message(principal: mcp_auth.McpPrincipal, msg) -> dict | None:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request")
    method = msg.get("method")
    msg_id = msg.get("id")
    is_request = "id" in msg and method is not None
    if method is None:
        return None  # 用戶端送來的 response（我們不會發請求給它），忽略
    if not is_request:
        return None  # 通知：notifications/initialized 等，不用回

    params = msg.get("params") or {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
        return _rpc_result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _rpc_result(msg_id, {})
    if method == "tools/list":
        return _rpc_result(msg_id, {"tools": list_tools()})
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return _rpc_error(msg_id, -32602, f"沒有這個工具：{name}")
        result = await run_in_threadpool(call_tool, principal, name, params.get("arguments"))
        return _rpc_result(msg_id, result)
    if method in ("resources/list", "prompts/list"):
        key = "resources" if method == "resources/list" else "prompts"
        return _rpc_result(msg_id, {key: []})
    return _rpc_error(msg_id, -32601, f"Method not found: {method}")


router = APIRouter(tags=["mcp"])


@router.post("/mcp", include_in_schema=False)
@router.post("/mcp/", include_in_schema=False)
async def mcp_endpoint(request: Request):
    with SessionLocal() as db:
        principal = mcp_auth.authenticate(request, db)
    if principal is None:
        return mcp_auth.unauthorized_response(request)

    try:
        body = json.loads(await request.body())
    except (ValueError, UnicodeDecodeError):
        return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)

    if isinstance(body, list):  # 舊版協定（2025-03-26）允許批次
        if not body:
            return JSONResponse(_rpc_error(None, -32600, "Invalid Request"), status_code=400)
        responses = [r for r in [await handle_message(principal, m) for m in body] if r is not None]
        return JSONResponse(responses) if responses else Response(status_code=202)

    response = await handle_message(principal, body)
    if response is None:
        return Response(status_code=202)
    return JSONResponse(response)


@router.get("/mcp", include_in_schema=False)
@router.get("/mcp/", include_in_schema=False)
@router.delete("/mcp", include_in_schema=False)
@router.delete("/mcp/", include_in_schema=False)
def mcp_no_stream():
    """無狀態模式：不提供伺服器推播串流，也沒有 session 可以結束。"""
    return Response(status_code=405, headers={"Allow": "POST"})
