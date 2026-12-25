# 台灣通（台灣大眾運輸與美食導航）— 給 Claude / AI 助手的專案說明

台灣全區旅遊與日常通勤用的 PWA：高鐵（12 站，全日表本機計算）、台鐵（245 站，官方 ODS 免金鑰全日時刻表與一次轉乘）、五大捷運／輕軌、全台 22 縣市公車（雙北主力方向防呆＋外縣市 TDX 合併）、跨縣市與出發／抵達時間路線規劃、周邊美食（含 AI 食記分析與 4 區新店偵測）。
使用者以繁體中文溝通，回覆請用繁體中文。擁有者個人的部署狀態、網址與偏好在 `CLAUDE.local.md`（不進版本控制，可能不存在）。

## 必守規則

1. **完全不付費。** 所有計費 API（Google Places、Gemini）都必須經過 `backend/places_budget.py`
   的 `places_budget` / `gemini_budget`，超過上限改用免費來源（OSM Overpass、Photon、Nominatim），
   不可繞過、不可調高預設上限。新增任何可能產生費用的功能前，先向使用者說明。
2. Gemini 金鑰應來自「沒綁帳單」的 AI Studio 專案；不要建議使用 AI Pro 的 Cloud 抵免額（需綁帳單、預付）。
3. 用模擬資料在瀏覽器測試時，店名標「【測試資料】」、地址用「測試路 N 號」，測完清掉 localStorage。
4. 不要叫使用者在 GCP / Firebase 按「升級」。不要在回覆中重複 `.env` 或部署指令檔裡的金鑰。
5. 修改前端檔案後，要提高 `frontend/sw.js` 的 `CACHE_NAME` 版本（目前 v74；`styles.css?v=74` 也要一起改）。
6. 後端要能在 Python 3.12 執行（Docker 用 3.12，本機是 3.14）。

## 架構

- 後端 Flask：`backend/app.py`（API ＋ 前端靜態檔）。`backend/config.py`：設定、快取 `CacheStore`
  （雲端 Firestore；本機 JSON，位置 `%LOCALAPPDATA%\tw-transit-food\cache`）、`HOST_ROLE`（home / cloud）。
  Firestore 文件的值（2026/12/21 起）存成 `value_json`（JSON 字串）或 >2KB 時 `value_gz`（gzip bytes，台鐵全日表 616KB→約 5KB），讀取也相容舊的 `value` 欄位；壓縮後仍 >1MB 只留記憶體。
- `backend/services/`
  - `bus_service.py`：雙北公車開放資料（免費）、站牌分群、直達與公車轉乘、`reachable_pole_rides()`、
    即時 ETA 站間行車時間動態校正（`_update_live_segment_times` / `get_cum_min`）、班距說明與時刻表解析、
    端點迴轉（`loop_into`）與快速公車廊道自動偵測（`is_express_route`）。
    車號：GetBusData 的 RouteID 常是子路線 `pathAttributeId`，要經 `StaticBusIndex.path_routes` 對回路線；
    回程第一站的來車還在去程上，由 `_bus_before_terminal()` 補上。
  - `planner_service.py`：多元轉乘規劃（直達、捷運、公車↔捷運、公車↔公車），
    採用官方捷運站間時間與轉乘步行時間（`backend/data/mrt_travel_times.json`），
    服務時間（v65）：`plan_trip` 用 contextvar `_plan_clock`（出發時刻、是否指定時間）；`_usable_routes(routes, 到站分鐘)` 以 `bus_service.runs_at()`（首末班＋到該站車程，假日另計）濾掉收班路線，
    指定時間時把即時到站換成「約每 N 分」、不帶車號；捷運每一段（含轉乘）由 `_plan_runs`／`_metro_leg_runs` 用官方首末班車檢查（v69；淡海、安坑沒有官方資料才用約 06:00–24:00）並回 `service_notice`。每段 `reach_min`＝出發後幾分鐘到站，前端 `legEta()` 用它把轉乘站倒數改成「到站後 N 分」。
    `_bus_reachable_hubs()` 依公車路線自動找轉乘站，`_select_diverse_plans()` 控制顯示多樣性。
    起站即時倒數：班距長的路線（如 660）信任到 min(60, 班距×1.5) 分，超過才視為異常改用班距估；前端在建議路線列顯示「即時 X 分（疑似異常，依班距估約 Y 分）」。
  - 班表（v69）：`backend/data/timetable/`（進 git，約 1.6MB，不需呼叫 TDX）＝20 縣市公車 `bus_*.json.gz`、公路客運 `bus_InterCity.json.gz`、捷運首末班與班距 `metro.json.gz`。
    `transit_timetable.py` 讀取（服務日 03:00 換日、00:30→1470；星期遮罩一=1…日=64、假日 128；最多留 3 個檔在記憶體）。更新：`tools/build_transit_data.py`（TDX 原始檔→輸出）→ `tools/update_timetable_data.py <輸出資料夾>`，建議每月一次。
    外縣市公車 `_with_timetable()`：有即時就用即時，否則用該站班表（ETA `status: timetable`），收班或要等超過 120 分就不列；沒有班表的路線只在 05:30–22:00 建議。TDX 下載失敗時 `_bundled_index()` 用這份站序頂上。
    `coach_service.py`：公路／國道客運，12 公里以上的行程由 `_build_coach_plans` 列最多 3 案（車程依站距估算）。
    `transit_alerts.py`＋`/api/transit/alerts?systems=`：捷運、高鐵、台鐵異常通知（快取 10 分，取不到時回 `unavailable`，不會說成正常）；前端 `transit-alerts.js`。
    `MrtGraph` 節點是（車站, 服務），支線（新北投、小碧潭、蘆洲、藍海線）分開算，轉乘次數才正確；三鶯線 LB、淡海 V、安坑 K 併在雙北路網，V／K 車程為估算。
  - 快速道路車速（v71）：`StaticBusIndex.long_gaps`（站距 ≥1.1km）記下走同一段的其他路線，`_update_live_segment_times` 自己沒有即時資料、或有 3 條以上可參考時用中位數；換算時速不在 8–100 km/h 的視為兩班不同的車，不採用。
  - 站牌分側（v70）：畫面不寫往東／往西（一般人看不懂），一律用「下一站」標示。`geo.with_next_stop()` 把 `compass.label` 改成「下一站 X」，並帶 `next`／`wrong_next`（對面那側的下一站）；`side_check()` 是單一路線的版本，前端 `sideCheckHtml()` 顯示「下一站是 X 就對了／寫的是 Y 就站錯邊」。角度仍留在 `deg`、`arrow` 給地圖用。
  - `city_transit_service.py`（v58）：雙北以外的市內完整規劃（桃園、台中、台南、高雄；`CITY_CONFIGS` 加縣市框線＋捷運系統即可擴充）。 另有 16 個只有公車的縣市（基隆、新竹市／縣、苗栗、彰化、南投、雲林、嘉義市／縣、屏東、宜蘭、花蓮、台東、澎湖、金門、馬祖，`secondary`）：框線可與四都重疊，`city_candidates` 先列四都、其餘依框面積由小到大，`detect_city` 一找到兩端附近有站牌的城市就不再下載重疊縣市；TDX 限流失敗 60 秒後重試（其他錯誤 15 分）。
    兩端落在同一縣市框內（桃園邊界兩端都有雙北站牌時仍走雙北）就改用它：`plan_trip` 不再跑雙北公車／北捷那幾段。
    靜態資料：TDX `Bus/StopOfRoute/City/{City}` 每縣市 1 次呼叫，精簡成站點表＋站序（`compact_stop_of_route`），存 `LOCAL_CACHE_DIR/city_transit/stop_of_route_{代碼}.json.gz`
    （不進 cache_store／Firestore），20 小時後背景更新、14 天內舊檔照用、下載失敗 15 分鐘不重試；規劃時不呼叫靜態 TDX。
    捷運／輕軌用 `backend/data` 的站點與官方站間秒數建 `CityMetroGraph`（高捷紅橘、環狀輕軌含 C37↔C1 環線、台中綠線、機捷；
    `_code_order` 處理 R4A／G8a／OT1／RK1；相距 380m 內不同線的站自動建站外轉乘），班距等車依 `LINE_META`。
    公車：同名且約 40m 內的站合成站牌；車程用 `geo.bus_hop_min()` 依站距查表（v71；雙北約 4.2 萬段官方到站預估的中位數，平日 9 點，長站距＝快速道路），繞一大圈的搭法（`is_sane_ride`）不算；排除「測試」「公車式小黃」「預約」路線。
    起站即時到站沿用 `tw_bus_service.get_nearby_with_status`（RouteUID＋去返程＋StopUID 對應），沒資料時班距 15 分估；轉乘後的公車等車依班距估。
    planner 端：`_build_city_plans` 重用 `_build_bus_direct_plans`、`_bus_to_bus_from_groups`、`_pick_best_pole_option`，另有 `_city_metro_plans`／`_city_bus_to_metro_plans`／`_city_metro_to_bus_plans`；回傳 `city`（代碼、名稱、`notices`、`live_eta`）。
    前端：route 帶 `nationwide` 時不開雙北路線頁、不給下車提醒，改折疊「經過 N 站」（`via_stops`）；`city` 存在時不顯示「有車提醒上車」；
    捷運段徽章用 `badge`、標題與站名用 `plan-format.js`（`metroStationLabel`／`metroLegTitle`／`viaStopsHtml`）；「看進站倒數」帶 `system`。
  - `tw_bus_service.py`：全台 20 縣市公車 TDX 空間查詢備援（雙北以外自動切換，`/api/bus/nearby` 無縫回傳與雙北相同的分側站牌與即時到站格式）。
  - `mrt_service.py` / `rail_service.py` / `tdx_service.py`：捷運（`line_groups` 依路線→兩個方向分組、各方向依到站排序，沒車顯示「暫無進站列車」；TDX，分鐘格式解析＋北捷無進站列車時依官方站間時間與上游即時列車推估各方向到站時間；TDX 429 具單飛鎖與 180 秒舊快取容錯）＋高鐵（12 站起訖時刻表與官方票價）＋台鐵（245 站起訖時刻表與即時誤點 LiveBoard）。
  - 跨縣市接駁（v55）：`_timed_egress`／`_timed_access` 依真實時間檢查進出車站那段。高鐵六家／豐富／台中／台南／左營站用台鐵接駁線真實下一班（`rail_service.next_departures`，`THSR_TRA_LINKS`，轉乘 5 分、少於 8 分提醒），收班改計程車；其他 23:30–05:30 的公車／捷運段改計程車估算（前端 🚕）。
  - `food_service.py`：美食（Google Places → 失敗或額度用完改 OSM）、AI 分析（Gemini；2.5 系列已對新用戶停用，免費方案改用 3.5-flash-lite 只整理 Google 評論、不上網搜尋，`GEMINI_USE_SEARCH=true` 才搜尋）、
    歇業警示、必點摘要、`is_food_place()` 排除非餐飲。Google 每次最多 20 家：一般搜尋用「熱門＋（範圍 ≥650m 時）內圈 500m 熱門＋最近」最多 3 次；「最近」那一輪（v57 起）一律用 Pro 欄位、記 `nearby_pro`（免費 5,000 次），沒有評分／營業時間／價位，卡片標「⭐ 未取評分」（`basic_info`），同一家若其他輪也有就用完整資料（`_merge_tracks`），快取鍵 `places_nearby:v9`；
    使用者按「掃描周邊更多店家」（`more=1`）才再查周圍 6 個子區域（`_expand_with_tiles`，每區 1 次額度）。搜尋結果快取 1 天；`open_now` 每次讀取依每週營業時間重算，沒有營業時間的店超過 3 小時就不顯示 Google 給的 openNow。
    OSM 本機資料（v54）：`tools/build_osm_food.py` 下載 Geofabrik 台灣 PBF（約 330MB）用 pyosmium（`requirements-tools.txt`，只給工具用，雲端不裝）
    取出餐飲 POI → `backend/data/osm_food_tw.json.gz`（不進 git、部署時會上傳；ODbL，前端標「© OpenStreetMap 貢獻者」）。
    `osm_local.py` 的 `osm_local_index.nearby()` 以約 1km 格子查詢、回 Overpass 格式；`_search_osm_preview` 與 enrich `osm_area` 先用它（不寫快取），沒檔才走 Overpass。
    家裡主機裝了 osmium 時每 7 天背景重建（`start_auto_rebuild`，`OSM_LOCAL_REBUILD=0` 關閉）；雲端要部署才會更新資料。測試（`TESTING=1`）預設不讀真實檔。
    含評分的額度（Enterprise／Atmosphere）用完時（v65），`_search_google_basic` 先改用 Pro 欄位再查一次 Google（`basic_fallback`，沒有評分但會排除歇業），Pro 也用完才用 OSM；「免費補齊巷弄」不補入 `maybe_closed` 的店。
    OSM 備援：Overpass 用 GET，依序 overpass-api.de → private.coffee → maps.mail.ru（慢約 13 秒但最穩，逾時給 18 秒）→ kumi；
    回 `remark: runtime error` 也算失敗。
    Overture 歇業比對（v61）：OSM 在台灣留著很多已收的店。`tools/build_overture_food.py`（`overturemaps` 套件，只給工具用）直接讀 Overture Maps 雲端 Parquet 的台灣範圍
    （本島、澎湖；金門馬祖只收地址國別 TW），取餐飲類＋無分類店家的座標、正規化店名（`overture_local.norm_name`：NFKC、異體字 亀→龜 麺→麵、去標點與「分店／門市」）與非 open 的 `operating_status`
    → `backend/data/overture_food_tw.json.gz`（約 31 萬家、5.8MB，不進 git、部署時上傳；CDLA-Permissive-2.0）。Overture 每月發布，每月手動重建。
    `overture_local_index.check()` 在 120m 內找同名店（相同、包含且至少 3 字、或相似度 ≥0.75；v65 收緊）：`open`／`closed`／`missing`，沒檔回 None。`_osm_preview_items` 把 `missing`／`closed` 記成 `maybe_closed`，
    前端 `closureReason()` 給「其他免費地圖找不到，可能已歇業」→ 排進「其他」（摺疊說明「含 N 家可能已歇業」）、「幫我抽一家」不抽，來源行加 Overture 標註。
    實測西門、市府一帶各約 40% 的 OSM 店被標（含中英文店名對不上的誤判，只標示不刪）。資料檔是逐行格式（第一行 metadata JSON，之後每家一行 `lat\tlon\tstatus\t店名\x1f店名`），約 550m 一格、每格存成一個字串，查詢時才拆開（最近 256 格留解析結果）：常駐約 29MB、載入峰值約 67MB、3 秒（雲端 512MB 平時已用約 70%）。每個區域（約 200m 格）最後一次成功結果留 7 天，全部伺服器掛掉時顯示並標「較舊資料」（`osm_stale`）。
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
    分析視窗 `analysisSeq` 防舊回應覆蓋；新搜尋開始清 `lastListData`；路線規劃「現在出發」每 30 秒自動重查（v67 起 `keepPlanOrder` 保持畫面上方案的順序；每次算進每 10 分 40 次的規劃限流），最後一次手動查詢 15 分鐘後停止；`twtf:synced` 時美食頁重讀隱藏店名並重繪。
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
    美食改版（v66）：AI 讀每則評論最多 1500 字（`REVIEW_PROMPT_CHARS`），評論／食記編號 R1／A1，每道菜回 `evidence`，`_clean_dishes` 核對出處（編號存在、中文資料要含菜名字詞）後記 `review_mentions`／`article_mentions` 並依此排序；
    ≥2 處才標「必點」、1 處「有人推薦」、0 處不上卡片；舊快取沒有這些欄位就只寫「推薦」。`source_type` 已移除。卡片預設只留重點，地址／標籤／差評／吃過／「已倒閉」收在「更多」。
    「已倒閉，別再顯示」存在 `twtf_food_notes` 的 `closed`（含店名座標，會同步），`isMarkedClosed()` 同 key 或 80m 內同名都算，從清單整個拿掉；可在「★ 收藏」面板復原。
    評估後不做：累積 Google 評論（Places 政策不允許儲存評論等內容，只有 place_id 可長期保存）。
    評估後不做：用美食搜尋結果餵新店偵測（不省額度，還會誤報或漏報新店）；本機快取檔延後寫入（store.json 只有約 117KB，改步行快取後已足夠）。
  - `walking_service.py`：真實步行距離（免費 FOSSGIS OSRM），失敗退回直線估算。
  - `new_shop_service.py`：關注區域新店偵測（最多 4 區，支援手動立即掃描）。第一次掃描只當基準，「評論少」不算新店（實測 73 家有 69 家是這樣誤報），只報搜尋「新開幕」找到的；之後新出現且 <60 則評論才報。評論 <3 則或地址沒有門牌（惡作劇標記）先不報、也不記入 seen，之後夠了再報；舊規則留下的在 `_load()` 時由 `_drop_unreliable_shops` 清掉。
    前端（v62）依關注區域分組：`new-shops-group.js` 的 `groupShopsByArea()`（純函式）分段＋上方區域篩選按鈕（記在 `twtf_new_shops_area`，不同步），每區顯示家數與未看數；區域列表點區名也能切換。
    關注區域、結果與上次掃描時間兩台共用一份（2026/12/24，`backend/shared_state.py`，Firestore `shared_state/new_shops`）：由家裡建立，雲端等它存在才加入；掃描前先 `claim()`，同一區不會被兩台各掃一次；連不上時只顯示舊資料、不掃描也不能改區域。
  - `geocode_service.py`：地點搜尋（打字預覽只用 Photon，明確搜尋才用 Google）。快取鍵 `geocode:v4` 用 `_query_key` 正規化（臺/台、空白、結尾標點）；Google 結果另存不分區域的 `geocode:v4:any:`（7 天），別區搜同一詞且結果有 60km 內的就直接用、不再扣額度。
  - `alert_service.py`：上車／下車提醒與 Web Push（有效提醒會持久化至 `cache_store`，重啟自動恢復）。
    v68：下車分三段（預設前 3 站／剩 1 站或 600m／進站 360m），距離先扣掉公車定位資料的延遲（`data_age_s`）；緊急通知沒確認會再推 2 次（`REPEAT_*`，`POST /api/alerts/ack` 用提醒自己的隨機 token、免 PIN，給 sw.js 用）；
    公車或即時資料消失 90 秒會通知；開啟時送測試通知，前端收到才顯示已確認。`alerts.js` 提醒期間循環播放 `/audio/keepalive.wav`，縮小後頁面才能繼續查詢並播 `/audio/alarm.wav`（可在提醒視窗關閉，`twtf_alert_bg_sound`）。
    通知檢查（v73）：`push-check.js`（設定頁與提醒列 ⚠️ 旁的按鈕）逐步檢查 支援→允許→登記→送出→收到，再測「切到別的畫面」；`POST /api/alerts/test-push`（可延遲最多 30 秒）回 `push_state`，
    `rejected`（401／403＝登記用的是別組 VAPID 金鑰）或 `gone` 就重新登記再試一次。`getPushSubscription()` 開提醒時也會比對金鑰，不符自動重新登記。
- `backend/places_budget.py`：每日／每月上限；`backend/google_usage.py`：每 30 分鐘同步 Google 官方用量；
  `backend/shared_budget.py`：兩台共用的 Firestore 計數器；`backend/billing_export.py`：BigQuery 帳單匯出對帳。
- 前端 `frontend/js/`：`app.js`（入口、設定頁）、`bus.js`（規劃與路線）、`map.js`、`mrt.js`、
  `food.js` / `food-rank.js`（排序與篩選，純函式）/ `food-personal.js`（收藏、吃過）、
  `location.js`（持續定位、指南針）、`theme.js`（淺色／深色／跟隨系統，`data-theme` 加上 styles.css 結尾的深色覆寫）、`new-shops.js`、`alerts.js`、`api.js`、
  `nav-history.js`（手機返回手勢：先關面板→詳細頁→上一個分頁，首頁要連滑兩次才離開）、
  `place-picker.js`（選地點面板：設定家／公司、新增新店關注區域都用它搜尋地點，不再只用目前基準點）。
  距離標示一律用 `location.js` 的 `distanceFromLabel()`（距你／距預設位置／距「選的地點」）。台鐵站清單排除「臺北-環島」「潮州基地」（`NON_PASSENGER_MARKERS`）。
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
- 使用者設定步驟：README.md 第 4 節。`apiFetch` 的 401 只有 `code` 以 PIN 開頭才跳 PIN 視窗（登入失效是 `LOGIN_EXPIRED`）。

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
- **帳單對帳與自動校正**：雲端每 6 小時（背景執行緒）查 BigQuery `billing_export.gcp_billing_export_v1_*` 的 Places 各 SKU 本月用量與扣款，
  並自動校正 Firestore 共用計數器（`calibrate_shared_counters`：往上一律自動，取 max(計數, 帳單總數, 帳單前幾天＋今天即時)；往下要 `down_guards` 全過——帳單 36 小時內、帳單用量已涵蓋今天 03:00（昨天結清）、不在每月 1–2 號、無不明 SKU、無扣款，且各方法調降後不低於 Cloud Monitoring 官方數；`calibrate_counter` 再要求差距 >max(5, 5%)、每天最多一次（`calibrated_down_day`）、留 max(3, 2%) 餘裕）；
  家裡從雲端 `/api/health` 取得；`reconcile()` 比對共用計數，帳單明顯比計數多就標 ⚠️。帳單出現 Places 費用（`charge`＝費用＋非試用抵免，試用抵免額吸收的也算）時 `places_billing_stop()` 讓所有 Places 呼叫當月停用、改免費來源，並警告。
  （`BILLING_EXPORT=0` 可關閉；設定步驟見 README「帳單對帳」。）
  同一次也查「所有服務」本月費用（`build_services_query`／`summarize_services`：免費額度抵掉、超出免費額度（`beyond_free`，試用期由試用金付）、實際應付 `owed`），設定頁 `frontend/js/cost-watch.js` 顯示並提醒；`.env` 的 `FREE_TRIAL_ENDS`（YYYY-MM-DD，擁有者自己從 Console 帳單總覽抄）顯示試用倒數，14 天內警告。
- Gemini 家裡 30/300、雲端 15/100。
- **Muse 版共用同一份上限**（2026/12/24）：Muse 的 Worker（`taiwan-tong-proxy`）自己不連 Google 店家與 Gemini，`/v1/food/*` 轉給雲端的 `/api/food/*`，
  用標頭 `X-Food-App-Token`＝`.env` 的 `FOOD_APP_TOKEN`（至少 32 字，只開 `/api/food/`，留白＝不啟用；雲端與 Worker 的秘密要一樣）。用量看 `/api/food/usage`。
- **外部程式共用 Gemini 金鑰（例如自己的 Apps Script）**：
  每次叫 Gemini 前 POST `/api/usage/gemini-external`（標頭 `X-Usage-Token` ＝ `.env` 的 `EXTERNAL_USAGE_TOKEN`，不經 PIN 閘門），
  記在 `gemini_mail_budget`（`SharedApiBudget`，Firestore 文件 `gemini_mail`）：自己的份額兩台合計 15/天、450/月
  （`GEMINI_MAIL_*`；共用計數連不上時家裡 10/300、雲端 5/150），不吃美食 AI 分析的份額。設定頁顯示「外部程式」與當天合計；沒設 `EXTERNAL_USAGE_TOKEN` 時 `/api/health` 的 `gemini_mail` 為 null、設定頁不顯示。
  台灣通都連不上時外部程式照樣呼叫（金鑰沒綁帳單）。
- 額度用完自動改用另一台：某台自己的份額用完（但兩台合計還有剩）時，`/api/food/nearby`、`/api/food/analyze` 回傳 `quota_exhausted_here: true`，前端 `api.js` 只把這次請求改送另一台（家裡的另一台是 `PEER_API_URL`，預設 Cloud Run；雲端的另一台預設是 `.env` 的 `HOME_PUBLIC_URL`，由 `deploy_cloud.ps1` 同步上去，雲端也因此接受家裡網址的 CORS）。
- 網站後端失聯自動改用另一台：沒手動填主機網址時，前端記住這個網站自己後端在 `/api/health` 給的 `peer_url`（`twtf_peer_api`，只記同源回應給的），之後這個網站後端連不上、回 502/503/504 或非 JSON 錯誤頁就改送另一台，失聯的那台 3 分鐘內略過（`originDownUntil`）。演練過：關掉網站後端後公車查詢與設定頁由另一台接手。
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
  node --test tests\frontend_unit.test.mjs
  ```
  目前後端 389 項、前端 27 項全過（3.14 與 3.12 都過）（另有語法檢查 `node --check frontend\js\*.js` 與 `frontend\sw.js`）。
- 改版本號：`.venv\Scripts\python.exe tools\bump_version.py`（sw.js、index.html、CLAUDE.md 一次改齊）；`tests/test_release_consistency.py` 檢查版本號、sw.js 預快取清單、`firebase.json` 與 `backend/app.py` 的 CSP 是否一致。
- 工具：`tools/plan_probe.py [網址] [名稱篩選…]`（實測路線規劃，含高雄／台中／台南／桃園四條市內路線）。
- 金鑰只放 `.env`（不進版本控制）。不要在回覆中重複其中的值。

## 部署

- 安裝與設定說明都在 README.md（給一般使用者看，步驟要完整、含路徑）。
- **一鍵部署（2026/12/06）**：`deploy_cloud.bat` → `tools/deploy_cloud.ps1`（檢查登入→測試→確認 Y→`gcloud run deploy --source .`→`npx firebase-tools deploy --only hosting`→比對雲端 sw.js 版本）。
  不帶環境變數，沿用 Cloud Run 現有金鑰；專案 ID 讀 `.firebaserc`、服務與區域讀 `firebase.json` 的 `/api/**` 轉址（不綁死專案，之後給別人架也能用）。
  上傳排除清單在 `.gcloudignore`（排除 `.env`、含「金鑰」檔、tests、tools、`*.txt` 等）。`-Check` 只檢查不部署。
  使用者需先各登入一次 `gcloud.cmd auth login`、`npx.cmd firebase-tools login`。
  `-SyncEnv`：比對 `.env` 與雲端（`$CloudEnvKeys`），只列名稱，確認後用 `--env-vars-file`（暫存 YAML，用完刪）整份寫回，其他雲端變數保留；不經命令列傳金鑰（gcloud.cmd 會吃掉 ^ | &）。
  `-Setup`：給別人在自己專案第一次安裝（建 .firebaserc、啟用 API、Firestore、IAM、addfirebase、首次部署帶 .env 金鑰＋USE_FIRESTORE／REQUIRE_PIN，寫回 `.env` 的 GCP_PROJECT_ID／CLOUD_RUN_URL）；服務已存在時拒絕。尚未在全新專案實測。
  一般部署每次帶 `--update-env-vars GCP_PROJECT_ID=<專案>`（雲端靠它算 CORS 的 web.app 來源）。安裝與設定說明都在 README.md。
- **不綁死擁有者（2026/12/06）**：`CLOUD_RUN_URL`、`GCP_PROJECT_ID` 改由 `.env` 設定（預設空白＝沒有雲端備援／用憑證所屬專案），
  `CORS_ALLOWED_ORIGINS` 留白時自動用 CLOUD_RUN_URL、<專案>.web.app、firebaseapp.com、localhost。
