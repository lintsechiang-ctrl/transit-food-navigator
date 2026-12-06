# 雙北通（大眾運輸與美食導航）

個人自用的 PWA：雙北公車（方向防呆、站牌分側）、捷運到站、公車＋捷運多元轉乘規劃、周邊美食（含 AI 整理評論）。

- 後端：Flask（`backend/`），前端：原生 JS PWA（`frontend/`）
- 部署：Google Cloud Run（後端）＋ Firebase Hosting（前端），也可以用自己的電腦當主機
- 費用：所有計費 API（Google Places、Gemini）都有內建上限，只用免費額度

## 架設

每個人要用自己的 Google Cloud 專案與金鑰。步驟見：

- [給別人架設的安裝說明.txt](給別人架設的安裝說明.txt)：第一次安裝（`deploy_cloud.bat -Setup`）
- [設定Google登入與同步.txt](設定Google登入與同步.txt)：選用的 Google 登入與多裝置同步

之後更新：`deploy_cloud.bat`（檢查 → 測試 → 確認 → 部署 → 驗證）；換金鑰：`deploy_cloud.bat -SyncEnv`。

## 開發

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env   # 填入自己的金鑰
.\start_local.bat        # http://localhost:8080
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

架構與開發規則見 [CLAUDE.md](CLAUDE.md)。

## 資料來源

臺北市／新北市公車開放資料、TDX 運輸資料流通服務、臺北市餐飲衛生分級評核（data.taipei）、
OpenStreetMap（Overpass、Photon、Nominatim、OSRM）、Google Places API（選用）、Gemini（選用）。

## 授權

[MIT License](LICENSE)：可以自由使用、修改、再散布（含商業用途），只需保留版權聲明；不提供任何保證。
