# 雙北通（大眾運輸與美食導航）— 給 Claude / AI 助手的專案說明

個人自用的 PWA：雙北公車（方向防呆、站牌分側）、捷運、公車＋捷運多元轉乘規劃、周邊美食（含 AI 食記分析）。
使用者以繁體中文溝通，回覆請用繁體中文。擁有者個人的部署狀態、網址與偏好在 `CLAUDE.local.md`（不進版本控制，可能不存在）。

## 必守規則

1. **完全不付費。** 所有計費 API（Google Places、Gemini）都必須經過 `backend/places_budget.py`
   的 `places_budget` / `gemini_budget`，超過上限改用免費來源（OSM Overpass、Photon、Nominatim），
   不可繞過、不可調高預設上限。新增任何可能產生費用的功能前，先向使用者說明。
2. Gemini 金鑰應來自「沒綁帳單」的 AI Studio 專案；不要建議使用 AI Pro 的 Cloud 抵免額（需綁帳單、預付）。
3. 用模擬資料在瀏覽器測試時，店名標「【測試資料】」、地址用「測試路 N 號」，測完清掉 localStorage。
4. 不要叫使用者在 GCP / Firebase 按「升級」。不要在回覆中重複 `.env` 或部署指令檔裡的金鑰。
5. 修改前端檔案後，要提高 `frontend/sw.js` 的 `CACHE_NAME` 版本（目前 v34；`styles.css?v=34` 也要一起改）。
6. 後端要能在 Python 3.12 執行（Docker 用 3.12，本機是 3.14）。

## 架構

- 後端 Flask：`backend/app.py`（API ＋ 前端靜態檔）。`backend/config.py`：設定、快取 `CacheStore`
  （雲端 Firestore；本機 JSON，位置 `%LOCALAPPDATA%\tw-transit-food\cache`）、`HOST_ROLE`（home / cloud）。
- `backend/services/`
  - `bus_service.py`：雙北公車開放資料（免費）、站牌分群、直達與公車轉乘、`reachable_pole_rides()`、
    即時 ETA 站間行車時間動態校正（`_update_live_segment_times` / `get_cum_min`）、班距說明與時刻表解析、
    端點迴轉（`loop_into`）與快速公車廊道自動偵測（`is_express_route`）。
    車號：GetBusData 的 RouteID 常是子路線 `pathAttributeId`，要經 `StaticBusIndex.path_routes` 對回路線；
    回程第一站的來車還在去程上，由 `_bus_before_terminal()` 補上。
  - `planner_service.py`：多元轉乘規劃（直達、捷運、公車↔捷運、公車↔公車），
    採用官方捷運站間時間與轉乘步行時間（`backend/data/mrt_travel_times.json`），
    `_bus_reachable_hubs()` 依公車路線自動找轉乘站，`_select_diverse_plans()` 控制顯示多樣性。
    起站即時倒數：班距長的路線（如 660）信任到 min(60, 班距×1.5) 分，超過才視為異常改用班距估；前端在建議路線列顯示「即時 X 分（疑似異常，依班距估約 Y 分）」。
  - `mrt_service.py` / `tdx_service.py`：捷運（`line_groups` 依路線→兩個方向分組、各方向依到站排序，沒車顯示「暫無進站列車」；TDX，分鐘格式解析＋北捷無進站列車時依官方站間時間與上游即時列車推估各方向到站時間；TDX 429 具單飛鎖與 180 秒舊快取容錯）。
  - `food_service.py`：美食（Google Places → 失敗或額度用完改 OSM）、AI 分析（Gemini；2.5 系列已對新用戶停用，免費方案改用 3.5-flash-lite 只整理 Google 評論、不上網搜尋，`GEMINI_USE_SEARCH=true` 才搜尋）、
    歇業警示、必點摘要、`is_food_place()` 排除非餐飲。Google 每次最多 20 家：一般搜尋用「熱門＋最近」2 次，
    使用者按「掃描周邊更多店家」（`more=1`）才再查周圍 6 個子區域（`_expand_with_tiles`，每區 1 次額度）。搜尋結果快取 1 天；`open_now` 每次讀取依每週營業時間重算，沒有營業時間的店超過 3 小時就不顯示 Google 給的 openNow。
    OSM 備援：Overpass 用 GET，依序 overpass-api.de → private.coffee → maps.mail.ru（慢約 13 秒但最穩，逾時給 18 秒）→ kumi；
    回 `remark: runtime error` 也算失敗。每個區域（約 200m 格）最後一次成功結果留 7 天，全部伺服器掛掉時顯示並標「較舊資料」（`osm_stale`）。
  - `search_service.py`：免費網路食記搜尋（Exa → Tavily，各有 `exa_budget` / `tavily_budget`，快取 7 天），摘要交給 Gemini 整理；Apify 太慢（>60 秒）未使用。
    先只搜台灣平台（`TW_FOOD_SITES`：愛食記、痞客邦、PTT、Dcard、窩客島、PopDaily），少於 2 篇才再花 1 次額度不限網站搜；每篇帶 `site` 平台名。
  - `enrich_service.py`（2026/12/05，v30）：店家卡片的免費補充資料，`POST /api/food/enrich`（最多 80 家）。
    臺北市衛生局「餐飲衛生管理分級評核」CSV（data.taipei，每月背景更新，存 `LOCAL_CACHE_DIR/taipei_hygiene.csv`，用 地址路段門牌＋店名相似度比對）；
    OSM 菜系／素食／網站／營業時間（200m 格快取 7 天；Overpass 最多等 6 秒，慢的在背景跑完下次用，回 `osm_pending`；失敗的區域 10 分鐘不重試）。
    評估後不用：食藥署全國優良餐飲（停在 2014）、新北（只有 PDF）、觀光署餐飲（雙北只有 42 家且都在北海岸）。
  - 倒店：Google 看到 `CLOSED_PERMANENTLY` 的店（搜尋與詳細資料）記進 `closed_places:v1`（店名＋座標，留 1 年），
    OSM 備援清單用它濾掉（60m 內店名相似），收藏／吃過與清單卡片經 enrich 標「⛔ Google 標示永久歇業」（`closure_flag.source = google`）。
    有 place_id 的店只用自己的 id 比對（重新開幕／同品牌分店不誤標）；Google 再看到營業中就從紀錄移除（`note_business_status`）。
  - 省額度（2026/12/05 v31）：關鍵字搜尋快取不分分類；`/api/food/nearby` 前端等 28 秒（避免逾時改問雲端重扣額度）；
    AI 分析帶 `defer_if_quota`，這台 Gemini 份額用完時不查店家詳細資料、直接讓另一台做（`deferred`），另一台也不行才回頭只查 Google 部分；
    新店偵測改每 3 天（`SCAN_MIN_INTERVAL_SECONDS`），暫停營業的店記為已看過；OSM 備援 `out center 400` 再取最近 20 家。
  - 前端：`food-rank.js` `chainedEnd()` 串接相鄰營業時段（跨午夜、24 小時）；「不再回訪」排進「其他」；`daysSince` 用台灣日曆日；
    分析視窗 `analysisSeq` 防舊回應覆蓋；新搜尋開始清 `lastListData`；`twtf:synced` 時美食頁重讀隱藏店名並重繪。
  - 格子快取（v32）：Google 附近／關鍵字搜尋改從約 200m 格子中心查（`_grid`，1/500 度），半徑加 `GRID_SLACK_M`=150m，
    快取鍵 `places_nearby:v6:{tier}:{格}:{分類}:{關鍵字}:{半徑}`，讀取時 `_localize()` 依使用者真實位置重算距離並濾掉半徑外；
    同格有較大半徑的快取且過濾後仍 ≥ 20 家就直接用（`:radii` 記錄已查過的半徑）。掃描更多（tiles）也用同一格子。
    步行距離快取改成每個起點一筆（`walk2:`）。前端切換模式時，資料相同（非聚餐↔聚餐、範圍與分類不變）只重新排序不重查；
    手動選過步行範圍後，切模式不再改範圍。Gemini 免費模式要求 JSON 回應（`responseMimeType`），格式錯誤的結果只快取 6 小時；
    食記搜尋查無結果快取 2 天；沒有 place_id 的分析快取鍵含座標。
  - C 組（v33）：欄位改取 `places.currentOpeningHours`（同 Enterprise 計費），`place_hours()` 把未來 7 天含日期的時段
    存成 `hours.current`（`valid_until`、`special_dates`），`effective_hours()`／前端 `effectiveHours()` 在有效期間優先用，
    當天是特別營業日顯示「（特別營業時間）」。評論數歷史 `review_history:v1`（新搜尋時每店每天一筆，留 60 天），
    `review_growth`（滿 7 天才算）→ 排序「近期熱門」與卡片「🔥 近 30 天約 +N 則評論」（≥15）。
    `dish_note.complaint`：AI 分析裡仍近期被提的差評原因，卡片「👎 近期常被提」。
    沒有 Google 營業時間時用 enrich 的 OSM `opening_hours`（`parseOsmHours`，只支援簡單格式），徽章標「・OSM」。
    收藏快照存每週營業時間，面板顯示營業狀態；沒有 GPS 時距離標「距預設位置」。美食視窗 role=dialog、Esc 關閉、焦點移入／移回，圖示按鈕 40px。
    評估後不做：用美食搜尋結果餵新店偵測（不省額度，還會誤報或漏報新店）；本機快取檔延後寫入（store.json 只有約 117KB，改步行快取後已足夠）。
  - `walking_service.py`：真實步行距離（免費 FOSSGIS OSRM），失敗退回直線估算。
  - `new_shop_service.py`：關注區域新店偵測（最多 2 區）。
  - `geocode_service.py`：地點搜尋（打字預覽只用 Photon，明確搜尋才用 Google）。
  - `alert_service.py`：上車／下車提醒與 Web Push（有效提醒會持久化至 `cache_store`，重啟自動恢復）。
- `backend/places_budget.py`：每日／每月上限；`backend/google_usage.py`：每 30 分鐘同步 Google 官方用量；
  `backend/shared_budget.py`：兩台共用的 Firestore 計數器；`backend/billing_export.py`：BigQuery 帳單匯出對帳。
- 前端 `frontend/js/`：`app.js`（入口、設定頁）、`bus.js`（規劃與路線）、`map.js`、`mrt.js`、
  `food.js` / `food-rank.js`（排序與篩選，純函式）/ `food-personal.js`（收藏、吃過）、
  `location.js`（持續定位、指南針）、`theme.js`（淺色／深色／跟隨系統，`data-theme` 加上 styles.css 結尾的深色覆寫）、`new-shops.js`、`alerts.js`、`api.js`、
  `nav-history.js`（手機返回手勢：先關面板→詳細頁→上一個分頁，首頁要連滑兩次才離開）、
  `place-picker.js`（選地點面板：設定家／公司、新增新店關注區域都用它搜尋地點，不再只用目前基準點）。
  `location.js` 的 `setManualLocation()`／「📍 選擇我的位置」按鈕：定位失敗時用選的地點當位置（只在這次開啟有效，GPS 一恢復自動取代）。
  `api.js` 的 `routesWithClosedFold()`：站牌路線清單把「末班已過／未營運」收進「另 N 條今日已收班」。
  捷運首頁只列最近 5 站（「顯示更多車站」展開）；捷運站附近公車站牌只展開最近 3 根；設定頁主機網址與 PIN 收在「進階設定」。
  `sync.js`：Google 登入＋個人資料同步（見下方「帳號同步」）。
  美食頁沒有內建「隱藏連鎖店」（使用者不要），只保留自訂隱藏店名；排序（推薦／最近／高分／熱門）只在前端重排、不花額度。

## 帳號同步（2026/12/05，v29）

- Google 登入用 Google Identity Services（`accounts.google.com/gsi/client`，popup）拿 ID token，
  `POST /api/auth/google` 驗證（`google.oauth2.id_token`，aud＝`GOOGLE_OAUTH_CLIENT_ID`）後發自己的工作階段
  （HMAC，`AUTH_SESSION_SECRET`，180 天，兩台要一樣）；前端存 `twtf_session`／`twtf_user`，只在 `/api/sync` 帶 `X-User-Session`。
  兩個設定都有才啟用（`features.google_login`）。可用 `ALLOWED_LOGIN_EMAILS` 再限制；OAuth 同意畫面維持「測試中」＋測試使用者名單。
- 資料：Firestore `user_data/<Google sub>`，欄位 `data`＝JSON 字串 `{key: {item id: {t, v}}}`（`v: null`＝刪除，保留 120 天）。
  `backend/user_sync.py` 的 `merge_items()` 每筆取較新的；同步的 key 只有 `SYNC_KEYS`（外觀、地圖圖層不同步）。
  前端 `sync.js`：`twtf_sync_shadow` 記上次同步內容，和 localStorage 比出變更；第一次同步的本機項目用極小時間（伺服器上較新的編輯／刪除優先）；
  攔 `localStorage.setItem/removeItem` 偵測變更，4 秒後上傳；回到前景超過 60 秒也同步。比較時忽略物件欄位順序（Flask 會排序）。
- 使用者設定步驟：`設定Google登入與同步.txt`（通用版）。`apiFetch` 的 401 只有 `code` 以 PIN 開頭才跳 PIN 視窗（登入失效是 `LOGIN_EXPIRED`）。

## 免費額度設計

- **Google Places 依計費項目（SKU）分開計算**（2026/12/04 經使用者同意改版；免費額度依 Google 價目表：Pro 5,000、Enterprise 1,000、Enterprise + Atmosphere 1,000 次/月）。
  `places_budget.PLACES_SKUS` 列出 7 個項目：附近搜尋 Enterprise（美食預設＋新店偵測）／Atmosphere（聚餐）／Pro（只用基本欄位時）、
  關鍵字搜尋 Enterprise／Atmosphere／Pro（地點搜尋）、店家詳細 Enterprise + Atmosphere（評論）。一次請求依欄位遮罩最高等級算一個項目，
  新增 Places 呼叫時必須依欄位傳對 `sku=`。每項上限 = 免費額度 × 0.8，家裡 7 成、雲端 3 成，每日 = 每月 ÷ 4
  （例：Enterprise 家裡 140/天、560/月，雲端 60/240；Pro 家裡 700/2800）。
- Google 官方統計只分得出 API 方法（SearchNearby / SearchText / GetPlace），不分 SKU：`google_usage.py` 回報 `by_method`，
  兩台合計檢查以「該方法所有項目合計上限」為準；舊格式（沒有 `by_method`）時把總數當成每個方法的用量（保守）。
- 舊的單一計數器 `places_budget:v1` 當月用量會算進每個新項目（保守過渡）。
- **兩台共用即時計數**（2026/12/05）：`SharedApiBudget` 每次呼叫用 Firestore 交易（集合 `shared_budgets`，文件 `places_<sku>`）
  在同一個計數器上加一，上限是該項目兩台合計（免費額度八成），任一台都能用完整份。家裡電腦靠
  `gcloud auth application-default login` 的憑證連 Firestore（專案 `GCP_PROJECT_ID`，留白＝憑證所屬專案）；
  沒憑證＝`mode: local`（照舊固定 7:3）；連不上＝`shared_offline`：以最後看到的共用數字＋離線期間用量對照自己的固定份額，恢復後補記。
  共用文件第一次建立時，以「這台本月計數」與「Google 官方該方法本月用量」較大者起算。`SHARED_BUDGET=0` 可關閉。
- **帳單對帳**：雲端每 6 小時（背景執行緒）查 BigQuery `billing_export.gcp_billing_export_v1_*` 的 Places 各 SKU 本月用量與扣款，
  家裡從雲端 `/api/health` 取得；`reconcile()` 比對共用計數，帳單明顯比計數多就標 ⚠️，有實際扣款也警告。
  （`BILLING_EXPORT=0` 可關閉；擁有者的設定步驟檔見 CLAUDE.local.md。）
- Gemini 家裡 30/300、雲端 15/100。
- **外部程式共用 Gemini 金鑰（例：擁有者的「信件整理通知」Apps Script）**：
  每次叫 Gemini 前 POST `/api/usage/gemini-external`（標頭 `X-Usage-Token` ＝ `.env` 的 `EXTERNAL_USAGE_TOKEN`，不經 PIN 閘門），
  記在 `gemini_mail_budget`（`SharedApiBudget`，Firestore 文件 `gemini_mail`）：自己的份額兩台合計 15/天、450/月
  （`GEMINI_MAIL_*`；共用計數連不上時家裡 10/300、雲端 5/150），不吃美食 AI 分析的份額。設定頁顯示「AI 信件整理」與當天合計。
  雙北通都連不上時 Apps Script 照樣呼叫（金鑰沒綁帳單），總覽註明「沒有同步」。
- 額度用完自動改用另一台：某台自己的份額用完（但兩台合計還有剩）時，`/api/food/nearby`、`/api/food/analyze` 回傳 `quota_exhausted_here: true`，前端 `api.js` 只把這次請求改送另一台（家裡的另一台是 `PEER_API_URL`，預設 Cloud Run）。
- 環境變數可調低：`PLACES_DAILY_LIMIT`、`PLACES_MONTHLY_LIMIT`（套用到每個 Places 項目的額外上限，留白＝不另設）、`GEMINI_*`。`PLACES_TOTAL_*` 已移除。
- 其他開關：`WALKING_ROUTES=0`、`GOOGLE_USAGE_SYNC=0`、`TWTF_DATA_DIR`、`TRUSTED_PROXY_HOPS`。

## 開發與測試

- 主機分工：家裡電腦（Tailscale Funnel）當主力兼開發機，雲端 Cloud Run 當備援；也可以只用雲端。
- 常駐服務：`install_autostart.bat` 設定開機自動啟動＋工作排程器每 5 分鐘巡檢（`TwTransitFoodWatchdog`），
  由 `start_background.vbs` → `watchdog.ps1` 守護 `backend\app.py`，當機自動重啟。
  停止用 `stop_server.bat`（會留 `logs\manual_stop.flag`，巡檢不會再拉起）；
  手動前景執行用 `start_local.bat`。紀錄在 `logs\`（watchdog.log、server.err.log）。
  改完後端要讓服務載入新程式：先 `stop_server.bat`，再 `install_autostart.bat --no-pause` 或 `start_local.bat`。
- 測試（`TESTING=1` 時不讀 `.env`、不呼叫外部服務），一次全跑：
  ```powershell
  .\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
  ```
  目前 218 項全過（另有 `frontend/js/sync.js` 純函式可用 Node 匯入測）。
- 前端 `food-rank.js` 沒有自動測試，用瀏覽器手動驗證。
- 工具：`tools/make_packages.py`（產生雲端包／家裡電腦包 ZIP；雲端包已不需要，部署改用 `deploy_cloud.bat`，輸出到上一層資料夾；檔名含「金鑰」的檔案和 `文件\` 不打包）、`tools/plan_probe.py`（實測路線規劃）。
- `文件\`：臺北捷運 API 申請文件（.odt），不屬於程式。
- 金鑰只放 `.env`（不進版本控制）。不要在回覆中重複其中的值。

## 部署

- 部署步驟給使用者看時請用 `.txt`。版本控制用 git；commit 前先問使用者。
- **一鍵部署（2026/12/06）**：`deploy_cloud.bat` → `tools/deploy_cloud.ps1`（檢查登入→測試→確認 Y→`gcloud run deploy --source .`→`npx firebase-tools deploy --only hosting`→比對雲端 sw.js 版本）。
  不帶環境變數，沿用 Cloud Run 現有金鑰；專案 ID 讀 `.firebaserc`、服務與區域讀 `firebase.json` 的 `/api/**` 轉址（不綁死專案，之後給別人架也能用）。
  上傳排除清單在 `.gcloudignore`（排除 `.env`、含「金鑰」檔、tests、tools、`*.txt` 等）。`-Check` 只檢查不部署。
  使用者需先各登入一次 `gcloud.cmd auth login`、`npx.cmd firebase-tools login`。
  `-SyncEnv`：比對 `.env` 與雲端（`$CloudEnvKeys`），只列名稱，確認後用 `--env-vars-file`（暫存 YAML，用完刪）整份寫回，其他雲端變數保留；不經命令列傳金鑰（gcloud.cmd 會吃掉 ^ | &）。
  `-Setup`：給別人在自己專案第一次安裝（建 .firebaserc、啟用 API、Firestore、IAM、addfirebase、首次部署帶 .env 金鑰＋USE_FIRESTORE／REQUIRE_PIN，寫回 `.env` 的 GCP_PROJECT_ID／CLOUD_RUN_URL）；服務已存在時拒絕。尚未在全新專案實測。
  一般部署每次帶 `--update-env-vars GCP_PROJECT_ID=<專案>`（雲端靠它算 CORS 的 web.app 來源）。說明檔 `給別人架設的安裝說明.txt`。
- **不綁死擁有者（2026/12/06）**：`CLOUD_RUN_URL`、`GCP_PROJECT_ID` 改由 `.env` 設定（預設空白＝沒有雲端備援／用憑證所屬專案），
  `CORS_ALLOWED_ORIGINS` 留白時自動用 CLOUD_RUN_URL、<專案>.web.app、firebaseapp.com、localhost。
  擁有者的個人文件（`DEPLOY_GCP.*`、`HANDOFF_*`、日期結尾的 `設定*.txt` 等）列在 `.gitignore`，只留在擁有者電腦。
  舊的 `.github/workflows/deploy-gcp.yml`（`--set-env-vars` 會清掉雲端金鑰）已移出版本控制，只留擁有者本機。
- **GitHub**：公開 repo `lintsechiang-ctrl/transit-food-navigator`（MIT 授權，2026/12/06 由 shuang-bei-tong 改名），推的是「單一 commit 的乾淨快照」（`git commit-tree HEAD^{tree}`），本機 `main` 保留完整歷史；更新時：`git commit-tree HEAD^{tree} -p public -m 訊息` → `git branch -f public <新 commit>` → `git push`（`remote.origin.push` 已設成只推 `public:main`，接在上一版之後、不用強制推送）。不要直接推本機 `main`（舊歷史含個人文件）。
