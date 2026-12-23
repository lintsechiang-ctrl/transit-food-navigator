# 台灣通｜台灣大眾運輸與美食導航（Transit & Food Navigator Taiwan）

專為**全台灣大眾運輸旅遊**與**雙北日常通勤**打造的零廣告手機網頁 App（PWA，可加到主畫面，**完全不付費設計**）。

### 核心功能

- **🚄 台灣高鐵（12 站）**：每日僅查 1 次 TDX 全日表與整批票價於本機計算（不吃即時額度），含標準車廂／自由座成人票價、**全 12 站下車進市區轉乘指引＋一鍵跳轉台鐵／捷運**、班次複製分享給旅伴、站旁美食一鍵查詢
- **🚆 台灣鐵路（245 站）**：採用**台鐵官方 ODS 免金鑰全日時刻表**本機計算（不消耗 TDX 額度），支援**支線與跨線「轉乘一次」規劃**（例：台北 → 瑞芳 → 平溪、台中 → 二水 → 集集）、官方單程票價、站名快搜與熱門旅遊大站快捷、**「只看對號車」後端完整篩選**（新自強 3000／普悠瑪／太魯閣／自強／莒光）、已開標示與 90 秒共用誤點看板
- **🚇 全台 5 大捷運／輕軌**：台北捷運（含環狀線）、桃園機捷、台中捷運、高雄捷運、高雄輕軌；依路線與雙向分組即時進站倒數，北捷附出口 280m 轉乘公車
- **🚌 全台 22 縣市公車即時查詢**：
  - **雙北主力引擎**：全雙北 1,910 條路線站牌依行車方向分側顯示、即時 ETA 動態行車時間校正、指定車號＋手機 GPS 雙重下車提醒（含預估下車時刻）、指定站牌兩段式上車提醒、吵雜環境全螢幕脈衝警報＋震動語音（附響鈴測試）
  - **全台 20 縣市自動切換＋交界合併**：離開雙北或位於基隆／桃園交界區自動合併顯示當地公車，每縣市每日快取站牌與**「往 XX」終點站名**（大幅減少 TDX 用量）；全程式共用 5 次/分節流器，若遇限流自動退回舊快取並標示「約 X 分鐘前的資料」
- **🔀 多元路線規劃（含出發／抵達時間）**：支援「**現在出發／出發時間／抵達時間**」三種時間設定（反推建議出發時刻），涵蓋雙北直達、公車↔捷運、公車↔公車，以及**跨縣市（≥ 28 公里）自動推薦高鐵／台鐵方案並一鍵帶日期跳轉查班次**
- **🍜 全台 22 縣市美食實況驗證＋附近新店偵測**：營業中篩選、特別營業時間、歇業警示、臺北市衛生評核、AI 整理評論與台灣食記（必點、價格、近期差評原因）、**地圖看店切換**、**免費 OSM 巷弄補漏**、**摺疊同棟百貨**、**隨機抽一家**；「附近新店」支援最多 **4 個關注區域**（空著不耗額度）、首次掃描只當基準、評論太少或沒有門牌的可疑標記不列入與**「🔄 立即掃描」**手動更新
- **☁️ Google 登入與多裝置同步**（選用）：家／公司、收藏店家、吃過紀錄、常用路線透過 Firestore 自動同步

### 適用場景

- **日常通勤**：打開「站牌地圖」即看方向防呆站牌與常用路線，用「路線規劃」設抵達時間反推最晚出門時刻，上車後鎖定車牌＋GPS 防過站。
- **全台週末旅遊**：在「路線規劃」輸入起訖與出發日期 → 一鍵跳轉「軌道交通」查高鐵／台鐵班次（含平溪、集集、內灣等支線轉乘）與票價 → 複製傳給旅伴 → 看進市區轉乘指引並收藏站旁美食，抵達後直接看當地公車出發。

技術：後端 Flask（`backend/`）、前端原生 JavaScript PWA（`frontend/`）；
部署在 Google Cloud Run（後端）＋ Firebase Hosting（前端），也可以用自己的電腦當主機。

**零付費防護設計：** 所有計費 API（Google Places 依 7 個 SKU 分帳、Gemini）都有內建免費額度八成上限、兩台共用 Firestore 即時計數與 BigQuery 官方帳單自動校正；超過上限自動改用免費來源（OpenStreetMap），正常使用不會扣款。

---

## 目錄

0. [安裝軟體與下載程式](#0-安裝軟體與下載程式)
1. [先在自己電腦試用](#1-先在自己電腦試用)
2. [金鑰與設定](#2-金鑰與設定)
3. [架到雲端（手機隨時能用）](#3-架到雲端手機隨時能用)
4. [Google 登入與多裝置同步（選用）](#4-google-登入與多裝置同步選用)
5. [日常維護](#5-日常維護)
6. [用自己的電腦當主機（進階）](#6-用自己的電腦當主機進階)
7. [檔案與資料放在哪裡](#7-檔案與資料放在哪裡)
8. [常見問題](#8-常見問題)
9. [開發](#9-開發)

---

## 0. 安裝軟體與下載程式

以下以 **Windows 10／11** 為例。指令都在 **PowerShell** 裡執行
（開始選單搜尋「PowerShell」→ 開啟「Windows PowerShell」）。

### 0-1. 需要的軟體

| 軟體 | 什麼時候需要 | 安裝方式 |
|---|---|---|
| Python 3.12 以上 | **一定要** | `winget install --id Python.Python.3.12`，或到 [python.org](https://www.python.org/downloads/) 下載安裝檔，安裝第一個畫面**務必勾選「Add python.exe to PATH」** |
| Git | 用 `git clone` 下載程式時（也可以改用下載 ZIP，不必裝） | `winget install --id Git.Git`，或 [git-scm.com](https://git-scm.com/download/win) |
| Node.js（LTS 版） | 架到雲端時（部署前端用） | `winget install --id OpenJS.NodeJS.LTS`，或 [nodejs.org](https://nodejs.org/) |
| Google Cloud SDK | 架到雲端時（部署後端用） | `winget install --id Google.CloudSDK`，或 [官方安裝檔](https://cloud.google.com/sdk/docs/install)（全部用預設選項即可） |

`winget` 是 Windows 內建的安裝工具；若顯示找不到，請到 Microsoft Store 更新「應用程式安裝程式」，或改用表格裡的網站下載。

**裝完軟體後，關掉 PowerShell 再開一個新的**，新的視窗才找得到剛裝的指令。確認是否裝好：

```powershell
py --version
node --version
gcloud.cmd --version
```

> Windows PowerShell 預設會擋 `.ps1` 腳本，所以本說明一律打 `gcloud.cmd`、`npx.cmd`（不是 `gcloud`、`npx`）。

### 0-2. 下載程式

建議放在**路徑簡單、沒有空格**的資料夾，例如 `C:\transit-food-navigator`（以下都用這個路徑舉例）。

方法 A：用 Git

```powershell
cd C:\
git clone https://github.com/lintsechiang-ctrl/transit-food-navigator.git
cd C:\transit-food-navigator
```

方法 B：不裝 Git — 在 GitHub 頁面按綠色「Code」→「Download ZIP」，
把 ZIP 解壓縮到 `C:\`，再把資料夾改名成 `transit-food-navigator`，然後：

```powershell
cd C:\transit-food-navigator
```

> 之後所有指令都要**先 `cd` 到這個資料夾**再執行。
> 也可以在檔案總管打開資料夾，在上方網址列輸入 `powershell` 按 Enter，就會在這個資料夾開啟 PowerShell。

---

## 1. 先在自己電腦試用

在 `C:\transit-food-navigator` 執行：

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
.\start_local.bat
```

- 第 1～2 行：建立這個專案專用的 Python 環境（資料夾 `.venv`）並安裝套件，約 1～3 分鐘。
- 第 3 行：建立設定檔 `.env`（之後金鑰填在這裡）。
- 第 4 行：啟動，會自動打開瀏覽器 http://localhost:8080 。要停止就關掉那個黑色視窗。

> 直接點兩下 `start_local.bat` 也可以：第一次會自動建立 `.venv` 並安裝套件。

**不填任何金鑰也能用台鐵全日時刻表（含一次轉乘）、雙北公車、轉乘規劃與 OpenStreetMap 美食**；想要更多功能再照下一節申請金鑰。

---

## 2. 金鑰與設定

金鑰都填在專案資料夾裡的 `.env`（例如 `C:\transit-food-navigator\.env`；不會進版本控制，**不要給任何人**）。
用記事本打開：在專案資料夾執行 `notepad .env`，填在 `=` 後面、存檔即可。全部都是選填：

| 設定 | 用途 | 沒填時 | 申請方式 |
|---|---|---|---|
| `APP_ACCESS_PIN` | 存取密碼，避免別人用掉你的額度 | 不需密碼 | 自己訂一組 6 位以上數字。**架到雲端時必填** |
| `TDX_CLIENT_ID` / `TDX_CLIENT_SECRET` | 全台捷運即時列車、高鐵全日時刻表與票價、台鐵票價與誤點、外縣市 20 縣市公車即時到站（內建 5 次/分共用節流＋靜態快取） | 台鐵時刻表仍可免金鑰使用；高鐵、捷運與外縣市公車無法查詢 | [TDX 運輸資料流通服務](https://tdx.transportdata.tw/) 註冊 → 會員中心 → API 金鑰 |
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

1. 確認已裝好 Node.js 和 Google Cloud SDK（見[第 0 節](#0-安裝軟體與下載程式)）。
2. 到 [Google Cloud Console](https://console.cloud.google.com/) 建立新專案，記下「專案 ID」（例如 `my-transit-123456`）。
3. 專案要綁定帳單帳戶（Cloud Run 和 Google 地圖 API 是 Google 規定要綁），本程式只用免費額度。
   建議到「帳單 → 預算與快訊」設一個小額預算（例如 NT$30）當提醒。
4. `.env` 至少填好 `APP_ACCESS_PIN`，其他金鑰照需要填。

### 3-2. 登入（只要做一次）

在專案資料夾執行，各會開瀏覽器，用你的 Google 帳號登入並按「允許」：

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
2. 第一次會要你「開始使用」：應用程式名稱填「台灣通」、目標對象選「外部」、聯絡資訊填自己的 email。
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

### 5-1. 帳單對帳（選用）

讓雲端每 6 小時讀一次 Google 帳單，在設定頁對照「程式計數」與「帳單次數」，並顯示本月實際扣款（應該是 0）。
不做也不影響使用（設定頁會顯示「帳單匯出尚未開啟」）。費用：BigQuery 每次查詢不到 1 MB，免費額度每月 1 TB。

1. 打開 [Google Cloud Console](https://console.cloud.google.com/)，右上角按「啟用 Cloud Shell」，貼上（把 `<專案ID>` 換成你的）：

   ```bash
   P=<專案ID>
   gcloud config set project $P
   gcloud services enable bigquery.googleapis.com
   bq --location=US mk --dataset $P:billing_export
   SA="$(gcloud projects describe $P --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
   gcloud projects add-iam-policy-binding $P --member="serviceAccount:$SA" --role="roles/bigquery.jobUser" --condition=None
   gcloud projects add-iam-policy-binding $P --member="serviceAccount:$SA" --role="roles/bigquery.dataViewer" --condition=None
   ```

2. 打開 [帳單](https://console.cloud.google.com/billing) → 點專案用的帳單帳戶 → 左邊「帳單匯出」→「BigQuery 匯出」分頁 →
   「標準用量費用」按「編輯設定」→ 專案選你的專案、資料集選 `billing_export` →「儲存」。
   （「詳細用量費用」和「定價」不用開；這只是匯出設定，不會改變帳單方案。）
3. 等幾個小時到一天，設定頁的「🧾 Google 帳單對帳」就會出現資料。

---

## 6. 用自己的電腦當主機（進階）

自己電腦開著時當主力（較快），雲端當備援：

1. 在專案資料夾執行 `.\install_autostart.bat`：開機自動啟動，並每 5 分鐘巡檢、當機自動重啟。
   - 會建立開機捷徑（`shell:startup` 資料夾裡的「台灣通背景自動啟動」）和工作排程器任務 `TwTransitFoodWatchdog`。
   - 停止：`.\stop_server.bat`；完全移除：`.\uninstall_autostart.bat`。
2. 安裝 Tailscale：`winget install --id Tailscale.Tailscale`，登入後執行
   `tailscale funnel --bg 8080`，把本機 8080 埠開成一個 https 網址
   （第一次會要你到 Tailscale 網頁後台開啟 Funnel；說明見 [Tailscale Funnel](https://tailscale.com/kb/1223/funnel)）。
3. 手機打開 App →「設定 → 進階設定」，填入那個 https 網址，按「儲存測試」。
4. `.env` 填 `GCP_PROJECT_ID`、`CLOUD_RUN_URL`，額度用完時會自動改用雲端；
   兩台共用額度需要這台電腦執行一次 `gcloud.cmd auth application-default login`。

---

## 7. 檔案與資料放在哪裡

以專案資料夾 `C:\transit-food-navigator` 為例：

| 位置 | 內容 |
|---|---|
| `C:\transit-food-navigator\.env` | 你的金鑰與設定（不要分享） |
| `C:\transit-food-navigator\.venv\` | 專案專用的 Python 環境（刪掉後重跑第 1 節即可重建） |
| `C:\transit-food-navigator\logs\` | 背景服務紀錄：`watchdog.log`、`server.err.log` |
| `%LOCALAPPDATA%\tw-transit-food\cache\` | 本機快取與本月額度計數（換新版程式資料夾也會保留；可用 `.env` 的 `TWTF_DATA_DIR` 改位置） |
| `C:\transit-food-navigator\.firebaserc` | 你的 GCP 專案 ID（`-Setup` 自動建立） |
| `firebase.json` | 雲端服務名稱與區域（預設 `tw-transit-food`、`us-west1`） |
| `backend\` | 後端程式（Flask） |
| `frontend\` | 前端網頁（PWA） |
| `tools\deploy_cloud.ps1` | `deploy_cloud.bat` 實際執行的部署腳本 |
| `tests\` | 自動測試 |

雲端部分：後端在 Cloud Run（`https://…run.app`，網址存在 `.env` 的 `CLOUD_RUN_URL`），前端在 `https://<你的專案ID>.web.app`，
雲端的快取與同步資料在你專案的 Firestore。

---

## 8. 常見問題

- **`deploy_cloud.bat` 停在「還沒登入」**：照畫面提示執行 `gcloud.cmd auth login` 或 `npx.cmd firebase-tools login`。
- **測試沒過、不部署**：畫面上會列出失敗的測試，修好再部署。
- **登入出現 `origin_mismatch`**：第 4-1 節第 4 點少加了你正在用的網址。
- **登入出現「存取遭封鎖」**：該 Gmail 不在「測試使用者」名單。
- **輸入 `py`、`node` 或 `gcloud.cmd` 顯示找不到**：軟體沒裝好，或裝完沒有重開 PowerShell；Python 安裝時要勾「Add python.exe to PATH」。
- **`.\.venv\Scripts\python.exe` 找不到**：還沒做第 1 節，或不是在專案資料夾裡執行（先 `cd C:\transit-food-navigator`）。
- **8080 埠被占用**：`.env` 的 `PORT=` 改成別的數字（例如 8081），網址也跟著改。
- **美食只有 OpenStreetMap 資料**：沒填 `GOOGLE_PLACES_API_KEY`，或本月免費額度已用完（設定頁可看）。

---

## 9. 開發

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
