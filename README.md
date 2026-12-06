# 雙北通（大眾運輸與美食導航）

雙北（臺北市＋新北市）通勤與覓食用的手機網頁 App（PWA，可加到主畫面）。

- **公車**：附近站牌依方向分側顯示、即時到站、搭錯方向防呆、上下車提醒
- **捷運**：附近車站、各方向即時列車
- **轉乘規劃**：直達、公車↔捷運、公車↔公車多元方案，依即時到站估算
- **周邊美食**：附近店家、營業中篩選、歇業警示、臺北市衛生評核、AI 整理評論（必點、差評原因）
- **Google 登入同步**（選用）：收藏、吃過紀錄、常用路線在多台裝置同步

技術：後端 Flask（`backend/`）、前端原生 JavaScript PWA（`frontend/`）；
部署在 Google Cloud Run（後端）＋ Firebase Hosting（前端），也可以用自己的電腦當主機。

**費用：** 所有計費 API（Google Places、Gemini）都有內建上限，只用免費額度的八成，超過就改用免費資料來源（OpenStreetMap），正常使用不會扣款。

---

## 目錄

1. [先在自己電腦試用](#1-先在自己電腦試用)
2. [金鑰與設定](#2-金鑰與設定)
3. [架到雲端（手機隨時能用）](#3-架到雲端手機隨時能用)
4. [Google 登入與多裝置同步（選用）](#4-google-登入與多裝置同步選用)
5. [日常維護](#5-日常維護)
6. [用自己的電腦當主機（進階）](#6-用自己的電腦當主機進階)
7. [常見問題](#7-常見問題)
8. [開發](#8-開發)

---

## 1. 先在自己電腦試用

需要 Windows、[Python 3.12 以上](https://www.python.org/downloads/)。在專案資料夾開 PowerShell：

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
.\start_local.bat
```

瀏覽器打開 http://localhost:8080 。**不填任何金鑰也能用公車、轉乘規劃與 OpenStreetMap 美食**；
想要更多功能再照下一節申請金鑰。

---

## 2. 金鑰與設定

金鑰都填在 `.env`（不會進版本控制，**不要給任何人**）。全部都是選填：

| 設定 | 用途 | 沒填時 | 申請方式 |
|---|---|---|---|
| `APP_ACCESS_PIN` | 存取密碼，避免別人用掉你的額度 | 不需密碼 | 自己訂一組 6 位以上數字。**架到雲端時必填** |
| `TDX_CLIENT_ID` / `TDX_CLIENT_SECRET` | 捷運即時列車 | 捷運沒有即時倒數 | [TDX 運輸資料流通服務](https://tdx.transportdata.tw/) 註冊 → 會員中心 → API 金鑰 |
| `GOOGLE_PLACES_API_KEY` | 美食用 Google 地圖（評分、評論、營業時間） | 改用 OpenStreetMap，店家資料較少 | GCP 專案「API 和服務 → 憑證」建立 API 金鑰，限制只能用 Places API (New)（專案需綁帳單，本程式只用免費額度） |
| `GEMINI_API_KEY` | AI 整理評論、必點、差評原因 | 沒有 AI 分析 | [Google AI Studio](https://aistudio.google.com/)，**請用沒綁帳單的專案建立**，超過免費額度只會失敗、不會扣款 |
| `EXA_API_KEY` / `TAVILY_API_KEY` | 網路食記搜尋，給 AI 參考 | AI 只看 Google 評論 | [Exa](https://exa.ai/)、[Tavily](https://tavily.com/) 免費註冊，不用綁卡 |
| `GOOGLE_OAUTH_CLIENT_ID` / `AUTH_SESSION_SECRET` | Google 登入與同步 | 沒有登入功能 | 見[第 4 節](#4-google-登入與多裝置同步選用) |

其他設定（`.env.example` 裡都有說明，通常不用改）：

- `PLACES_DAILY_LIMIT` / `PLACES_MONTHLY_LIMIT`、`GEMINI_DAILY_LIMIT` / `GEMINI_MONTHLY_LIMIT`：只能**調低**的額外上限
- `GCP_PROJECT_ID` / `CLOUD_RUN_URL`：雲端備援的專案與網址（`deploy_cloud.bat -Setup` 會自動寫入）
- `ALLOWED_LOGIN_EMAILS`：只允許這些 Gmail 登入
- `WALKING_ROUTES=0`：關閉真實步行距離（改用直線估算）

改完 `.env` 要重新啟動（關掉 `start_local.bat` 的視窗再開一次）。

---

## 3. 架到雲端（手機隨時能用）

完成後手機打開 `https://<你的專案ID>.web.app` 就能用。第一次約 30 分鐘。

### 3-1. 準備

1. 安裝 [Node.js（LTS）](https://nodejs.org/) 和 [Google Cloud SDK](https://cloud.google.com/sdk/docs/install)。
2. 到 [Google Cloud Console](https://console.cloud.google.com/) 建立新專案，記下「專案 ID」（例如 `my-transit-123456`）。
3. 專案要綁定帳單帳戶（Cloud Run 和 Google 地圖 API 是 Google 規定要綁），本程式只用免費額度。
   建議到「帳單 → 預算與快訊」設一個小額預算（例如 NT$30）當提醒。
4. `.env` 至少填好 `APP_ACCESS_PIN`，其他金鑰照需要填。

### 3-2. 登入（只要做一次）

```powershell
gcloud.cmd auth login
npx.cmd firebase-tools login
```

> Windows PowerShell 預設會擋 `.ps1` 指令，所以要打 `gcloud.cmd`、`npx.cmd`。

### 3-3. 第一次安裝

```powershell
.\deploy_cloud.bat -Setup
```

它會問專案 ID、列出要做的事，輸入 `Y` 後自動：

1. 啟用 Cloud Run、Cloud Build、Artifact Registry、Firestore、Monitoring、Places API
2. 建立 Firestore 資料庫（和 Cloud Run 同區 `us-west1`）
3. 給 Cloud Run 讀用量、寫 Firestore 的權限
4. 把專案加入 Firebase
5. 部署後端（把 `.env` 的金鑰帶上去，最多 2 個執行個體）與前端
6. 把 `GCP_PROJECT_ID`、`CLOUD_RUN_URL` 寫回 `.env`

完成後手機打開 `https://<你的專案ID>.web.app`，允許定位、輸入 PIN 即可。
服務名稱與區域在 `firebase.json` 的 `/api/**` 轉址設定（預設 `tw-transit-food`、`us-west1`）。

---

## 4. Google 登入與多裝置同步（選用）

收藏站牌／路線／餐廳、吃過紀錄、筆記、家與公司、常用路線、自訂隱藏店名，會同步到同一個 Google 帳號的所有裝置。
資料存在你自己專案的 Firestore，每個帳號一份；Google 登入只拿 email 與名字，不讀 Gmail 或雲端硬碟。免費。

### 4-1. 建立用戶端 ID

1. 打開 [Google 驗證平台](https://console.cloud.google.com/auth/overview)，上方選你的專案。
2. 第一次會要你「開始使用」：應用程式名稱填「雙北通」、目標對象選「外部」、聯絡資訊填自己的 email。
3. 左邊「目標對象」：**發布狀態保持「測試中」**，在「測試使用者」加入要登入的 Gmail（只有名單內的人登得進來）。
4. 左邊「用戶端」→「建立用戶端」→ 類型「網頁應用程式」，「已授權的 JavaScript 來源」加入（結尾不要加 `/`）：
   - `https://<你的專案ID>.web.app`
   - `.env` 裡 `CLOUD_RUN_URL` 的網址
   - `http://localhost:8080`、`http://localhost`
   - 有用自己電腦當主機的話，再加那個 https 網址
5. 複製「用戶端 ID」（`xxxx.apps.googleusercontent.com`），用戶端密鑰用不到。

### 4-2. 填進 .env 並更新雲端

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))"
```

把結果和用戶端 ID 填進 `.env`：

```
GOOGLE_OAUTH_CLIENT_ID=xxxx.apps.googleusercontent.com
AUTH_SESSION_SECRET=上面產生的隨機字串
```

再同步到雲端：`.\deploy_cloud.bat -SyncEnv`（只列出變動的項目名稱，輸入 `Y` 才更新）。

### 4-3. 使用

App →「設定」→「👤 Google 帳號同步」→「使用 Google 帳戶登入」。
出現「Google 尚未驗證這個應用程式」按「繼續」即可（自己的 App 在測試中才會這樣）。

---

## 5. 日常維護

| 要做的事 | 指令 |
|---|---|
| 更新雲端（改完程式後） | 點兩下 `deploy_cloud.bat`：檢查登入 → 跑測試 → 問你 `Y` → 部署 → 確認版本 |
| 換金鑰 | 改好 `.env` 後 `.\deploy_cloud.bat -SyncEnv` |
| 只檢查不部署 | `.\deploy_cloud.bat -Check` |
| 只部署後端／前端 | `.\deploy_cloud.bat -BackendOnly`、`-FrontendOnly` |

一般部署沿用雲端現有的金鑰，不會讀取或顯示 `.env`。
App 的「設定」頁可以看到各項免費額度用了多少。

---

## 6. 用自己的電腦當主機（進階）

自己電腦開著時當主力（較快），雲端當備援：

1. `install_autostart.bat`：開機自動啟動，並每 5 分鐘巡檢、當機自動重啟（停止用 `stop_server.bat`，移除用 `uninstall_autostart.bat`）。
2. 用 [Tailscale Funnel](https://tailscale.com/kb/1223/funnel) 把 8080 埠開成 https 網址。
3. App「設定 → 進階設定」填入那個網址。
4. `.env` 填 `GCP_PROJECT_ID`、`CLOUD_RUN_URL`，額度用完時會自動改用雲端；
   兩台共用額度需要這台電腦執行一次 `gcloud.cmd auth application-default login`。

---

## 7. 常見問題

- **`deploy_cloud.bat` 停在「還沒登入」**：照畫面提示執行 `gcloud.cmd auth login` 或 `npx.cmd firebase-tools login`。
- **測試沒過、不部署**：畫面上會列出失敗的測試，修好再部署。
- **登入出現 `origin_mismatch`**：第 4-1 節第 4 點少加了你正在用的網址。
- **登入出現「存取遭封鎖」**：該 Gmail 不在「測試使用者」名單。
- **美食只有 OpenStreetMap 資料**：沒填 `GOOGLE_PLACES_API_KEY`，或本月免費額度已用完（設定頁可看）。

---

## 8. 開發

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

測試不呼叫任何外部服務。架構、設計與開發規則見 [CLAUDE.md](CLAUDE.md)。
修改前端檔案後要提高 `frontend/sw.js` 的 `CACHE_NAME` 版本。

## 資料來源

臺北市／新北市公車開放資料、[TDX 運輸資料流通服務](https://tdx.transportdata.tw/)、
臺北市餐飲衛生管理分級評核（[data.taipei](https://data.taipei/)）、
OpenStreetMap（Overpass、Photon、Nominatim、OSRM）、Google Places API（選用）、Gemini（選用）。

## 授權

[MIT License](LICENSE)：可以自由使用、修改、再散布（含商業用途），只需保留版權聲明；不提供任何保證。
