# MCP 端點（外部助理直接操作後台）

讓教練的外部助理（Grok Bot）透過遠端 MCP 直接操作後台，取代用瀏覽器點網頁。

- 端點：`https://admin.badmintonlemon.com/mcp`
- 傳輸：Streamable HTTP 的無狀態模式（每個 POST 一則 JSON-RPC 訊息、回 JSON；不開 SSE、不發 session id）
- 程式：`app/mcp_server.py`（協定）、`app/mcp_tools.py`（工具）、`app/mcp_auth.py`（驗證）、`app/mcp_admin.py`（管理指令）
- 不依賴 MCP 官方 SDK：協定與 OAuth 直接用既有的 FastAPI 實作，沒有新增任何套件

## 驗證

### 主要：OAuth 2.1（動態用戶端註冊）

在 Grok 那邊填上端點網址即可，不用複製任何密鑰：

1. Grok 打 `/mcp` 拿到 401，依 `WWW-Authenticate` 找到 `/.well-known/oauth-protected-resource/mcp`
2. 依 `/.well-known/oauth-authorization-server` 動態註冊（`/oauth/register`）
3. 跳出授權頁 `/oauth/authorize`，教練輸入**後台密碼**同意授權（PKCE S256 必要）
4. Grok 用授權碼到 `/oauth/token` 換 access token（1 小時）與 refresh token（30 天，每次換發都輪替）

- scope：`read`（唯讀工具）、`write`（寫入工具）；沒指定就兩個都給
- token 只存 SHA-256 雜湊（`mcp_oauth_tokens` 表）
- 授權頁的輸錯鎖定跟網頁登入共用（同一來源 15 分鐘錯 5 次）
- **跟網頁登入互相獨立**：改後台密碼不會讓 MCP 授權失效；撤銷 MCP 授權也不會登出網頁

### 備案：固定 Bearer Token 檔

用戶端不支援 OAuth 時，帶 `Authorization: Bearer <mcp_api_token.txt 的內容>`。檔案不存在或空白時
app 啟動會自動產生一組。換掉檔案內容即撤銷（每次請求都重讀，不用重啟）。

### 撤銷與查看

```bash
# 雲端版在 VPS 上執行
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.mcp_admin list
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.mcp_admin revoke <client_id>
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.mcp_admin revoke --all
```

## 工具

日期一律 `YYYY-MM-DD`、時間 `HH:MM`（台灣當地時間）；學生、場館、套組都用 id 指定。

### 唯讀

| 工具 | 用途 |
|---|---|
| `list_venues` | 場館清單（查 venue_id） |
| `list_students` | 學生與套組（剩餘堂數、可再排堂數、費用、付款狀態） |
| `list_lessons` | 依日期區間（最多 93 天）列課，可依場館、學生、狀態篩選；含教練費、場地費、付款、訂場、所屬套組、未結清差額 |
| `get_lesson` | 單堂明細與掛在上面的額外費用 |
| `list_packages` / `get_package` | 套組清單／套組明細（每堂課、未結清差額） |
| `list_unpaid` | 未收款單堂課、未收款套組、未結清差額（依套組加總）與合計 |
| `list_booking_todo` | 訂場待辦：該訂、還沒開放、已訂 |
| `get_package_message` | 套組頁「課程訊息」全文，跟網頁一鍵複製的文字完全相同（含匯款資訊） |
| `find_open_slots` | 找空檔（跟網頁同一套規則，含車程） |
| `revenue_stats` | 收入統計：本週／本月／今年／總計、逐月、各學生已收未收 |
| `calendar_sync_status` | Google 行事曆同步狀態（模式、上次成功、失敗的課、最近紀錄）。課程由後台自動同步到「羽球課表」，助理不要另外寫入行事曆（見 `GOOGLE_CALENDAR.md`） |

### 寫入（全部記到 `mcp_audit_log` 表與伺服器 log）

| 工具 | 用途 |
|---|---|
| `create_student` | 新增學生（同名時回傳提醒） |
| `create_package` | 建立套組並排好每堂（扣堂）；或只開額度（臨時約時間） |
| `add_package_lesson` | 在既有套組底下排一堂課 |
| `create_single_lessons` | 建立單堂課，可一次多天，一律未收款 |
| `update_lesson` | 改日期／時間／時長／場館／人數／狀態；套組課改「請假」會自動補順延堂並回傳 |
| `update_booking_status` | 更新訂場狀態（未訂／已訂／失敗） |
| `create_adjustment` | 新增額外費用／差額（例如場地費差額） |
| `mark_paid` | 套組、單堂課、差額、或某套組全部差額標記為已收款 |

### MCP 專屬的安全規則

- 所有建立課程、改時間、從取消改回排定的操作都**強制檢查時段重疊**（`find_overlapping_lesson`，不分場館）。
  網頁上原本不檢查的入口（單堂新增、編輯、套組頁建立）維持原狀。
- **沒有任何刪除工具**。已請假的課不能改回其他狀態（網頁的復原會刪掉順延堂），請在網頁處理。
- 收款只能標記為已收，不能改回未收；已收的項目重複標記不會改掉原本的收款日期。
- 工具一律呼叫既有的路由函式與 `app/package_logic.py`，撞課、扣堂、請假順延、金額重算只有一份規則。

## 寫入紀錄

`mcp_audit_log` 表：時間、用戶端（OAuth 的 client_id，或 `api-token-file`）、工具、參數 JSON、成功與否、
結果摘要（影響到的 id）或錯誤訊息。同時寫一行 `app.mcp` logger，`docker logs coaching-record-tool` 看得到。
