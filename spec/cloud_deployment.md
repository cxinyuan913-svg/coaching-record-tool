# 雲端部署規劃（VPS + 網域 + HTTPS）

## 為什麼要做這個、跟 spec/deployment.md 的差異

`spec/deployment.md` 那份是「主機還放在自己 Windows 電腦上，只是用
Docker 讓服務更穩」，解決的是「伺服器有沒有開著」的問題。這份是更進
一步：**把主機搬到雲端 VPS 上、掛自己的網域、開 HTTPS**，讓手機在外
面也能連得到，不用依賴家裡的電腦跟網路。

走最便宜的路線：國外 VPS（Vultr 或 DigitalOcean，新加坡或東京機房）
+ Cloudflare Registrar 買網域，一年總成本大概 NT$2,200~2,600（VPS
約 NT$1,900~2,300 + 網域約 NT$300）。

---

## 目前實際部署狀態（2026-09-29 上線）

| 項目 | 實際情況 |
|---|---|
| 網址 | https://admin.badmintonlemon.com；主網域 https://badmintonlemon.com 是對學生的預約網站（coaching-booking-site），也由這裡的 Caddy 轉發，見下方「同一台主機上的預約網站」 |
| 網域 | Cloudflare Registrar；DNS `A admin → VPS IP`，Proxy 關閉（灰色雲朵） |
| 主機 | Vultr，Shared CPU 1 GB，Tokyo，已開 Auto Backups |
| 系統 | Ubuntu 26.04 LTS（Vultr 給的版本，比原本規劃的 24.04 新，不影響） |
| 登入主機 | `ssh root@<VPS的IP>`，只能用金鑰（密碼登入已關閉），金鑰有 passphrase |
| 程式位置 | `/root/coaching-record-tool`，從私人 GitHub repo 用唯讀部署金鑰 clone |
| 資料庫備份 | cron 每天台灣時間 03:00（UTC 19:00）跑 `scripts/backup_db.sh` |
| 家裡電腦 | 排程 `CoachingRecordToolServer` 已停用；本機 `coaching.db` 是上線那一刻的備份，不再是正式資料 |

跟下面原始步驟的差異：沒有另外建 `coach` 帳號，直接用 root，但關掉密碼登入、
只允許金鑰（單人工具，省掉權限麻煩，安全性差別不大），所以下面寫
`/home/coach/...` 的路徑實際是 `/root/...`。

## 同一台主機上的預約網站（coaching-booking-site）

主網域 badmintonlemon.com 是另一個專案 coaching-booking-site（對學生開放註冊的
預約網站），獨立容器、獨立資料庫，部署步驟寫在那個 repo 的
`spec/cloud_deployment.md`。跟這裡的關係只有兩點：

- **共用這個 Caddy**：主機只能有一個程式佔 80/443，所以 `Caddyfile` 多一段
  `badmintonlemon.com → coaching-booking-site:8000`。
- **共用 Docker 網路 `badmintonlemon_web`**：Caddy 同時接在這個 compose 的預設
  網路跟 `badmintonlemon_web` 上，才連得到另一個 compose 的容器。這個網路要先
  `docker network create badmintonlemon_web` 建好，**否則 Caddy 起不來、admin
  網站也會一起掛掉**。

預約網站的容器沒開或掛掉時，只有 badmintonlemon.com 回 502，admin 不受影響。

## 之後要更新網站（改功能、修 bug）

1. 在本機的 Claude Code（這個專案資料夾）說要改什麼。改好後會先在本機用
   「資料庫複本＋臨時埠」測試，不會動到正式資料，測過才 commit、push 到 GitHub。
2. SSH 連進主機，執行這一行把新版拉下來、重新建置並重啟：
   ```bash
   cd ~/coaching-record-tool && git pull && docker compose -f docker-compose.cloud.yml up -d --build
   ```
   大約 1 分鐘。資料庫、密碼、token 這些檔案不在 git 裡，更新不會動到。
3. 重新整理網頁確認。若更新後有問題，回報錯誤；要退回上一版可以
   `git log --oneline -5` 找到上一個 commit，`git checkout <commit>` 後再跑一次第 2 步的 compose 指令。

每次部署或更新後，**讀取跟寫入都要各驗一次**（2026-09-29 上線當天只驗了讀取，
結果所有寫入都因為容器內 /app 資料夾權限失敗了大半天，Dockerfile 已修正）：
```bash
cd ~/coaching-record-tool && docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -c "import sqlite3; c=sqlite3.connect('coaching.db'); c.execute('create table _write_test(x)'); c.execute('drop table _write_test'); c.commit(); print('寫入正常')"
```

看服務狀態與紀錄：
```bash
cd ~/coaching-record-tool && docker compose -f docker-compose.cloud.yml ps && docker compose -f docker-compose.cloud.yml logs --tail 50
```

---

## 步驟一：買網域（Cloudflare Registrar）— 你自己操作

1. 到 Cloudflare 註冊帳號、進「Domain Registration」買一個 `.com`
   網域（成本價，一年約 US$10）。
2. 買完後網域會自動掛在你的 Cloudflare 帳號下，先不用設定 DNS，等
   VPS 開好、拿到 IP 之後再回來設定。

## 步驟二：開 VPS（Vultr 或 DigitalOcean）— 你自己操作

1. 註冊帳號、新增付款方式。
2. 開一台最低規格主機：
   - 系統選 **Ubuntu 24.04 LTS**（Docker 官方支援最完整、教學最多）
   - 機房選 **Singapore** 或 **Tokyo**（離台灣近，延遲低）
   - 規格選最低階那檔（1 vCPU / 1GB RAM，約 US$5~6/月）就夠這個單人
     工具用
3. 開好之後記下這台主機的 **公開 IP**，之後步驟都會用到。
4. 主機商通常會給你一組 root 密碼或直接讓你上傳 SSH 公鑰——**強烈建議
   用 SSH 金鑰登入，不要用密碼**，密碼登入的主機在網路上幾分鐘內就會
   開始被掃描機器人猜密碼。如果本機還沒有 SSH 金鑰：
   ```
   ssh-keygen -t ed25519 -C "coaching-record-tool"
   ```
   開機時把 `~/.ssh/id_ed25519.pub` 的內容貼到主機商的「SSH Keys」欄位。

## 步驟三：DNS 指過去 — 你自己操作

回 Cloudflare，進剛買的網域的 DNS 設定，新增一筆：
- 類型：`A`
- 名稱：`@`（代表根網域）或你想要的子網域，例如 `coach`
- 內容：VPS 的公開 IP
- **Proxy status 先關掉（灰色雲朵，DNS only）**——因為等一下 Caddy
  要直接跟 Let's Encrypt 做驗證，中間多一層 Cloudflare 代理反而會卡
  住第一次拿憑證的過程。等網站跑起來、確認 HTTPS 正常之後，要不要
  再打開橘色雲朵（多一層 Cloudflare 的 CDN／防護）都可以，不影響現有
  設定。

DNS 設定通常幾分鐘內會生效，可以用 `nslookup 你的網域` 確認有指到
VPS 的 IP。

## 步驟四：VPS 基本安全設定 — 你自己操作（SSH 進去下指令）

```bash
# 建一個平常用的非 root 使用者（不要一直用 root 操作）
adduser coach
usermod -aG sudo coach
# 把剛剛的 SSH 公鑰也複製給這個新使用者，之後都用這個帳號登入

# 防火牆只開必要的 port：SSH、HTTP、HTTPS
sudo ufw allow OpenSSH
sudo ufw allow 80
sudo ufw allow 443
sudo ufw enable
```

## 步驟五：裝 Docker — 你自己操作（SSH 進去下指令）

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER
# 執行完這行要登出再登入一次，群組設定才會生效
```

## 步驟六：把專案搬上去

如果 GitHub repo 是 private，用 SSH 金鑰或 deploy token clone；如果
還沒推到 GitHub，也可以直接用 `scp` 把整個資料夾（不含 `venv/`）傳
上去。**特別注意：`coaching.db`、`booking_api_token.txt`、
`public_booking_api_token.txt`、`discord_webhook_url.txt`、
`scheduler_state.json`、`admin_password_hash.txt`、`session_secret.txt`
這七個檔案要一起帶上去**（2026-10 起多一個 `bank_info.txt`，見下方）——不是重新建立空的，是把你現在本機真實在用
的那幾份複製過去，不然資料會整個歸零、也登入不了。

後兩個是網站登入用的（見 `app/web_auth.py`）：網站放上網路一定要有登入，
不然知道網址的人都能看到、修改學生資料。上傳前先確認本機已經設過密碼
（專案資料夾裡有這兩個檔案）；沒有的話先在本機執行
`python -m app.set_password` 設定。**這七個檔案一定要先存在再啟動
容器**：Docker 掛載不存在的檔案時會自動建成「資料夾」，程式就讀不到了。

```bash
# 在 VPS 上
git clone <你的 repo 位址> coaching-record-tool
cd coaching-record-tool

# 在本機電腦（另開一個終端機），把七個真實資料檔案傳上去
scp coaching.db booking_api_token.txt public_booking_api_token.txt \
    discord_webhook_url.txt scheduler_state.json \
    admin_password_hash.txt session_secret.txt bank_info.txt \
    coach@<VPS的IP>:~/coaching-record-tool/
```

`bank_info.txt` 是課程訊息結尾附的匯款資訊（銀行帳號），repo 公開前從程式碼移出來，
多行純文字，網站登入後才讀得到（`GET /api/settings/bank-info`）。一樣要先建好再啟動容器：

```bash
cd ~/coaching-record-tool
nano bank_info.txt   # 貼上匯款資訊（例如「匯款資訊：」「XX銀行（代碼）」「帳號：…」三行），Ctrl+O 存檔、Ctrl+X 離開
chown 1000:1000 bank_info.txt
```

2026-12 起多一個 `mcp_api_token.txt`（外部助理 MCP 端點的備案 token，見 `MCP.md`）。
不用從本機帶上去，在 VPS 上建一個空檔即可，app 啟動時會自動產生內容：

```bash
cd ~/coaching-record-tool
touch mcp_api_token.txt
chown 1000:1000 mcp_api_token.txt
```

Google 行事曆同步（見 `GOOGLE_CALENDAR.md`）的服務帳戶金鑰放在 `google/` 資料夾，
整個資料夾唯讀掛進容器；同步模式等設定寫在 `.env`（`CALENDAR_SYNC_MODE`，預設 off）：

```bash
cd ~/coaching-record-tool
mkdir -p google   # 把金鑰存成 google/service_account.json
chown -R 1000:1000 google && chmod 700 google && chmod 600 google/service_account.json
```

要換密碼時，在 VPS 上執行（不用重開容器，下一次登入就生效，所有裝置
都要重新登入；MCP 的 OAuth 授權不受影響，要撤銷請用 `python -m app.mcp_admin`）：

```bash
docker compose -f docker-compose.cloud.yml exec coaching-record-tool python -m app.set_password
```

## 步驟七：設定網域、啟動服務

```bash
# 在 VPS 上，coaching-record-tool 目錄裡
cp .env.example .env
nano .env   # 把 DOMAIN 改成你買的那個網域

docker compose -f docker-compose.cloud.yml up -d --build
```

第一次啟動 Caddy 會需要幾十秒到一兩分鐘跟 Let's Encrypt 要憑證，之後
拿瀏覽器打 `https://你的網域` 應該就能看到行事曆頁面、網址列有鎖頭。

## 步驟八：別忘了動智館自動訂場系統的連線位址也要改

那套另外獨立在跑的動智館自動訂場系統，是打這個工具的
`GET /api/integrations/venue-schedule` 來查課表（見 `ARCHITECTURE.md`）。
它原本設定的網址是本機（例如 `http://127.0.0.1:8000/...` 或區網 IP），
搬去雲端之後要記得把那套系統的設定改成 `https://你的網域/api/...`，
**Bearer Token 不用換**——`booking_api_token.txt` 已經跟著步驟六一起
複製到 VPS 上了，內容是同一組。這步很容易漏掉：漏改的話，那套系統
會繼續打你本機那台（如果本機 Windows 排程還沒關的話還能動，但看到
的是本機那份舊資料），或本機一旦關掉之後直接連不上、訂場排程整個
停擺卻不會有明顯錯誤訊息。

**實際遇到的狀況（2026-09-29）**：動智館訂場是 Claude Desktop 的排程在跑。
它在自動模式下「用程式把 Bearer Token 送到外部網域」會被 Anthropic 的資料
外洩防護擋下（連本機 127.0.0.1 時不會）。解法：`venue-schedule` 這個唯讀
端點改成「Bearer Token 或網頁已登入」都放行（見 `app/auth.py` 的
`verify_booking_token_or_login`）。教練在 Desktop 內建瀏覽器登入網站一次，
Desktop 直接開 `https://admin.badmintonlemon.com/api/integrations/venue-schedule?...`
讀內容，不用送 token。登入 30 天到期，過期時 Desktop 要發 Discord 提醒重新登入。

## 步驟九：確認沒問題後，把舊的 Windows 排程退役

在雲端版本穩定跑過幾天、手機也實際連過確認沒問題、動智館那邊也確認
改連到新網址且正常運作之後，才把本機 Windows 工作排程器
（`CoachingRecordToolServer`／`run_server_hidden.vbs`）停用——不要一次
到位，留一個緩衝期比較保險。

---

## 常見問題：容器啟動後一直重開、log 顯示寫入 coaching.db 被拒絕

`Dockerfile` 裡讓容器用一個非 root 的 `appuser` 執行，這在 Windows 上
用 Docker Desktop 不會有事，但在**真正的 Linux 主機**上，bind mount
進去的 `coaching.db` 等檔案，權限是看「主機上這個檔案的擁有者」跟
「容器裡 `appuser` 的 UID」對不對得起來，兩者對不起來的話容器裡的
程式會沒有寫入權限。`docker compose logs coaching-record-tool` 如果
看到 `PermissionError` 或 `unable to open database file`，八成就是
這個問題。兩種修法擇一：

```bash
# 方法一：把主機上這幾個檔案的擁有者，改成跟容器裡 appuser 的 UID 一致
# （容器預設是 1000，可以用這行確認）
docker compose -f docker-compose.cloud.yml exec coaching-record-tool id appuser
sudo chown 1000:1000 coaching.db booking_api_token.txt public_booking_api_token.txt \
    discord_webhook_url.txt scheduler_state.json admin_password_hash.txt session_secret.txt bank_info.txt \
    mcp_api_token.txt

# 方法二：改用 root 執行（單人小工具、機器只有你在用，風險可接受的話
# 這樣最省事）——把 Dockerfile 裡 `RUN useradd --create-home appuser` 跟
# `USER appuser` 這兩行註解掉，改完要重新 build：
docker compose -f docker-compose.cloud.yml up -d --build
```

---

## 資料庫備份

`scripts/backup_db.sh` 每天把 `coaching.db` 複製一份到 `backups/`
目錄，保留最近 14 天，用 cron 排程執行：

```bash
# 在 VPS 上，設定每天凌晨 3 點自動備份
crontab -e
# 貼上這一行（記得把路徑換成你實際 clone 的位置；從 git 上抓下來的
# .sh 檔預設沒有執行權限，用 sh 開頭執行就不用另外 chmod +x）
0 3 * * * sh /home/coach/coaching-record-tool/scripts/backup_db.sh
```

實際設定（主機時鐘是 UTC，所以台灣凌晨 3 點要寫 19）：
```bash
(crontab -l 2>/dev/null; echo "0 19 * * * sh /root/coaching-record-tool/scripts/backup_db.sh") | crontab -
```

**這只是「同一台主機上」的備份，防不了這台 VPS 本身整台掛掉或被誤刪
的情況。** 建議自己額外設一個提醒，每隔一陣子（例如每月）手動把
`backups/` 目錄整個下載回本機電腦或雲端硬碟：

```bash
# 在本機電腦執行，把 VPS 上的備份整個拉回來
scp -r coach@<VPS的IP>:~/coaching-record-tool/backups ./coaching-record-tool-backups
```

---

## 異地備份（Cloudflare R2）

2026-10 加入。上面的每日備份跟 Vultr 快照都在同一家公司，帳號或主機出事會一起不見，
所以每天再自動上傳一份到 Cloudflare R2（S3 相容的物件儲存，免費額度 10GB，資料庫
才幾十 KB，用不完）。腳本是 `scripts/offsite_backup.sh`，R2 上保留 30 天，上傳失敗
會發 Discord 通知。

**一、在 Cloudflare 開 R2（自己操作）**
1. Cloudflare 後台左側 **R2 Object Storage** → 開通（會要求綁付款方式，免費額度內不收費）。
2. **Create bucket**，名稱 `coaching-backup`，其他預設。
3. **Manage R2 API Tokens → Create API token**：權限選 **Object Read & Write**，
   範圍只選 `coaching-backup` 這個 bucket。建立後記下 **Access Key ID**、
   **Secret Access Key** 與 **S3 endpoint**（`https://<帳號ID>.r2.cloudflarestorage.com`）。
   這三個只會顯示一次，**不要貼到任何對話或 repo 裡**。

**二、在主機上設定 rclone**
```bash
curl https://rclone.org/install.sh | bash
mkdir -p /root/.config/rclone
nano /root/.config/rclone/rclone.conf
```
貼上（三個值換成剛剛記下的）：
```
[r2]
type = s3
provider = Cloudflare
access_key_id = <Access Key ID>
secret_access_key = <Secret Access Key>
endpoint = <S3 endpoint>
acl = private
```
```bash
chmod 600 /root/.config/rclone/rclone.conf
rclone lsd r2:                       # 看得到 coaching-backup 就代表金鑰正確
cd ~/coaching-record-tool && sh scripts/offsite_backup.sh && rclone ls r2:coaching-backup/db
(crontab -l; echo "20 19 * * * sh /root/coaching-record-tool/scripts/offsite_backup.sh") | crontab -
crontab -l
```
排在每日備份（UTC 19:00）之後 20 分鐘，也就是台灣時間 03:20。

**三、需要還原時**
```bash
rclone ls r2:coaching-backup/db                          # 列出所有備份
rclone copy r2:coaching-backup/db/coaching_YYYYMMDD_HHMMSS.db ./restore/
```
拿到備份檔後，照下面「回退到本機」或直接覆蓋主機上的 `coaching.db`（先停容器、先備份現有檔案）。
主機整台不見的話，任何一台電腦裝 rclone、用同一組 R2 金鑰設定好就能下載。

---

## 回退到本機（雲端版本出問題、想先切回本機用的時候）

這次雲端化完全沒有動到本機現有的東西——本機的 `coaching.db`、
`run_server_hidden.vbs`、Windows 工作排程器都還在，隨時切得回來。
**唯一要注意的是資料會分岔**：雲端版本正式在用之後，你在雲端上新增/
修改的課程，本機那份 `coaching.db` 完全不知道、也不會自動同步。所以
回退前一定要先把雲端最新的資料抓回來，不能直接啟用本機那份舊資料，
不然雲端上新增的東西會憑空消失。

1. **先把雲端最新的 `coaching.db` 抓回本機、覆蓋掉本機那份舊的**：
   ```bash
   # 在本機電腦執行
   scp coach@<VPS的IP>:~/coaching-record-tool/coaching.db ./coaching.db
   ```
   如果不確定雲端服務還正不正常、`scp` 抓不到最新檔案，改抓
   `backups/` 目錄裡最新一份的備份也可以（見上面「資料庫備份」那節）。
2. 確認抓回來的資料是最新、沒有缺東西之後，再重新啟用 Windows 工作
   排程器（`CoachingRecordToolServer`）跑本機版本。
3. 之後如果要再切回雲端，記得反過來：把本機這段期間的異動再 `scp`
   回 VPS，一樣要先確認哪一份才是最新的，不要兩邊同時有人在用、
   互相蓋掉對方的資料。

---

## 之後要停用時（見 CLAUDE.md 的操作風險提醒，刪除前務必先備份）

1. 先跑一次 `scripts/backup_db.sh`（或直接 `scp` 把 `coaching.db` 抓
   回本機），確認本機電腦上有最新的一份資料。
2. 到 VPS 主機商後台把這台機器 Destroy／刪除，帳單就停了。
3. 到 Cloudflare 把網域的自動續約關掉（如果不打算繼續用這個網域）。
