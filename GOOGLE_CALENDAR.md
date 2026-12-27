# Google 行事曆單向同步（後台 → 「羽球課表」）

教練 iPhone 上要有一個「真正的行事曆」（含主畫面小工具），一直跟後台課表對齊。
後台在課程有變動時，自動把課程**單向**寫進教練 Google 帳號底下的專用行事曆
「羽球課表」；教練用 Google 日曆 App 或 iPhone 內建行事曆 App 查看。

- 修改一律在後台做，行事曆只負責顯示。在手機上手動改或刪掉的事件，每晚對帳會改回來。
- 取代原本 Grok Bot 每天 07:00、21:00 的同步。**切換前一定要先停掉 Grok 的同步**。
- 程式在 `app/calendar_sync/`。

## 事件長什麼樣子

| 欄位 | 內容 |
|---|---|
| 標題 | `學生名（堂數標籤）`：順延堂／單堂／第N/M堂（跟網頁行事曆同一套規則） |
| 地點 | 場館名稱 |
| 時間 | 課程時間，`+08:00`（Asia/Taipei） |
| 說明 | 只有一句「由 admin.badmintonlemon.com 後台同步」 |
| 識別資訊 | 存在看不到的 `extendedProperties.private`：`source=coaching-record-tool`、`lesson_id=<課程 id>` |

- 沒有出席者、不設顏色（沿用行事曆本身的紫色）、提醒用行事曆預設值。
- 新事件的 ID 固定是 `crtl<課程 id>`，同一堂重複建立會被 Google 擋下，不會變成兩筆。

## 同步範圍

- **今天（含）以後**、狀態是**排定或已完成**的課，全部同步，**沒有週數上限**。
- 請假、取消、刪除的課：事件移除。
- 過去的事件不動。例外：課從未來被改到過去的日期時，那筆事件照樣更新過去。
- 行事曆上沒有後台標記、說明欄也沒有 sync-key 的事件（教練自己加的）：**永遠不碰**。

## 安全

- **只准寫兩本行事曆**：寫死在程式裡的正式「羽球課表」，和 `GOOGLE_CALENDAR_TEST_ID` 指定的測試行事曆。
  primary、個人 email、其他任何行事曆一律拒絕（`app/calendar_sync/config.py`）。
- 服務帳戶只被分享了這一本（或加上測試那一本），就算程式有錯也碰不到主要行事曆。
- 模式預設 `off`，沒設定就不同步。本機的 `docker-compose.yml` 寫死 `off`。
- 測試環境（有 `DATABASE_URL`）不管設什麼都不連線 Google。測試一律用記憶體假行事曆。
- 金鑰檔只放在 VPS 的 `google/service_account.json`，不進 git、不進映像檔、不放到本機。

## 運作方式

```
任何路徑 commit（網頁／MCP／預約網站 integration）
   │  SQLAlchemy session 事件（app/calendar_sync/hooks.py）偵測到課程、學生名、場館名、套組總堂數有變
   ▼
 commit 成功後喚醒背景執行緒（rollback 不會喚醒；不打網路、不影響原本的儲存）
   ▼
 calendar-sync 執行緒（app/calendar_sync/worker.py）
   │  依資料庫算出「應有的事件」，跟對應表 calendar_event_links 的內容雜湊比，只補差異
   ▼
 Google Calendar API（只綁定一本行事曆）
```

| 時機 | 做什麼 |
|---|---|
| 課程變動 commit | 等 3 秒合併連續變動，淺層同步 |
| 每 10 分鐘 | 淺層同步（處理重試） |
| 每天 03:30 後第一次 | 深層對帳：實際讀 Google，修正手動改過、刪掉的事件，刪除孤兒和重複的事件 |
| 「收入統計」頁的「立即同步」 | 深層對帳，忽略重試等待時間 |

- **失敗不阻擋儲存**：Google 那邊壞掉時，後台照常存檔，失敗的那幾堂會自動重試（間隔 30 秒 → 2 分 → 10 分 → 1 小時）。
- **看得到**：「收入統計」頁最下面有同步狀態（模式、上次成功、失敗的課、最近紀錄）。MCP 也有 `calendar_sync_status` 工具。紀錄存在 `calendar_sync_runs` 表，log 用 `docker logs coaching-record-tool` 查。
- **驗證或權限錯誤**（金鑰失效、行事曆取消分享）：暫停 1 小時，期間只有手動同步會跑。
- **Discord 通知**每天最多一則，時機：設定或權限錯誤、某堂課連續失敗 3 次以上。

## 一次性設定（教練操作）

1. 用教練的 Google 帳號打開 Google Cloud Console，建立一個專案（例如 `badmintonlemon-calendar`）。
2. 「API 和服務 → 程式庫」，啟用 **Google Calendar API**。
3. 「IAM 與管理 → 服務帳戶 → 建立服務帳戶」，名稱例如 `calendar-sync`。**不要給任何角色**。
4. 進入這個服務帳戶 →「金鑰 → 新增金鑰 → JSON」，下載金鑰檔。
   **這個檔案直接傳到 VPS，不要放進本機專案資料夾、不要進 git、不要貼到任何對話裡。**
5. 用電腦版 Google 日曆打開「羽球課表」→「設定和共用」→「與特定使用者共用」，加入服務帳戶的
   email（`calendar-sync@<專案ID>.iam.gserviceaccount.com`），權限選「**變更活動**」。
   不要選「變更並管理共用設定」。
6. 確認主要行事曆和其他行事曆**都沒有**分享給這個服務帳戶。
7. （建議）先建一本「羽球課表-測試」，一樣分享給服務帳戶（變更活動），記下它的 calendarId
   （「設定和共用 → 整合日曆 → 日曆 ID」），用來演練。
8. iPhone：用 Google 日曆 App 加主畫面小工具；或在「設定 → 行事曆 → 帳號」加入 Google 帳號、
   勾選「羽球課表」，再用內建行事曆的小工具。

## 部署步驟（VPS）

> 本分支 `feature/gcal-sync` 還沒合併到 main、也還沒部署；以下是合併後的步驟。

1. 放金鑰（在 VPS 專案目錄）：

   ```bash
   cd ~/coaching-record-tool
   mkdir -p google
   # 把下載的 JSON 傳上來，存成 google/service_account.json
   chown -R 1000:1000 google
   chmod 700 google && chmod 600 google/service_account.json
   ```

2. `.env` 加上（先用測試行事曆演練）：

   ```
   CALENDAR_SYNC_MODE=dry_run
   GOOGLE_CALENDAR_TEST_ID=<測試行事曆的 calendarId>
   GOOGLE_CALENDAR_ID=<測試行事曆的 calendarId>
   ```

3. 更新並重建（有新套件，**一定要 `--build`**）：

   ```bash
   git pull
   docker compose -f docker-compose.cloud.yml up -d --build
   docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync status
   ```

4. **在測試行事曆演練**：把 `CALENDAR_SYNC_MODE` 改成 `live`，再 `up -d`。確認測試行事曆出現所有未來的課，
   在網頁上改一堂課、請假順延一堂，看手機有沒有跟著變。
5. **切到正式行事曆，先試跑**：`.env` 改成 `CALENDAR_SYNC_MODE=dry_run`，刪掉 `GOOGLE_CALENDAR_ID`
   那一行（不設就是正式的「羽球課表」），`up -d`。看「收入統計」頁的同步紀錄，或用下面的指令看打算做什麼：

   ```bash
   docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync sync --deep --dry-run
   ```

6. **請 Grok Bot 停掉每天 07:00、21:00 的行事曆同步**，並告訴它行事曆改由後台負責。
7. **接手 Grok 既有的事件**（模式必須是 `dry_run`）：

   ```bash
   docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync adopt          # 試跑，只列出報告
   docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync adopt --apply  # 實際接手
   ```

   接手規則：
   - 用說明欄的 `sync-key: badmintonlemon|日期|時間|學生名` 對應到課程，對到的**保留原事件**，
     把說明換成那一句、識別資訊寫進隱藏屬性。
   - 同一堂多出來的、對不到課程的（請假、取消、舊資料）：刪除。
   - 沒有 sync-key 的手動事件、過去的事件：不動。
8. `.env` 改成 `CALENDAR_SYNC_MODE=live`，`up -d`。背景同步會補上還沒有事件的課。
9. 在網頁上改一堂課，確認手機在一分鐘內更新。

### 停用或回退

- 暫停同步：`.env` 改成 `CALENDAR_SYNC_MODE=off`，`up -d`。行事曆上的事件會留著，不會被刪。
- 撤銷權限：在 Google 日曆取消分享給服務帳戶，或在 GCP 刪除那把金鑰。

## 維運指令

```bash
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync status                   # 設定與最近紀錄（不連線 Google）
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync sync [--deep] [--dry-run]   # 立即同步一次
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.calendar_sync adopt [--apply]            # 接手 Grok 的事件
```

## 相關檔案

| 檔案 | 內容 |
|---|---|
| `app/calendar_sync/config.py` | 模式、行事曆白名單、測試環境防護 |
| `app/calendar_sync/client.py` | Google API 用戶端（服務帳戶、urllib）與記憶體假行事曆 |
| `app/calendar_sync/payload.py` | 課程 → 事件內容 |
| `app/calendar_sync/hooks.py` | session 層變動偵測 |
| `app/calendar_sync/engine.py` | 狀態比對引擎 |
| `app/calendar_sync/worker.py` | 背景執行緒 |
| `app/calendar_sync/adopt.py` | 接手 Grok 的事件 |
| `app/routers/calendar_sync.py` | `GET /api/calendar-sync/status`、`POST /api/calendar-sync/run` |
| `static/js/calendar_sync.js` | 收入統計頁的同步狀態區塊 |
| `calendar_event_links`、`calendar_sync_runs` | 對應表、執行紀錄 |
