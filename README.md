# ✈️ 台北出發・多航空低價機票雷達（免費雲端個人版）

使用 **GitHub Actions（免費排程抓價）＋ GitHub Pages（免費靜態網站）** 打造，免租主機、手機隨時可查，並支援手動一鍵即時更新。

## 追蹤航空公司
- **廉價航空（LCC）**：台灣虎航（IT）、樂桃航空（MM）
- **傳統航空（FSC）**：國泰航空（CX）、中華航空（CI）、長榮航空（BR）、星宇航空（JX）

## 3 分鐘免費部署到 GitHub

1. **建立儲存庫**：登入 GitHub，點右上角 `+` → `New repository`，建立一個新的 **Public** 儲存庫（例如 `my-flight-radar`；Public 儲存庫享有免費 GitHub Pages 與免費 Actions 額度）。
2. **上傳檔案**：將解壓縮後的所有檔案（包含隱藏資料夾 `.github/workflows/update_fares.yml`）上傳或 `git push` 至 `main` 分支。
3. **開啟 GitHub Pages**：
   - 進入儲存庫 `Settings` → 左側 `Pages`
   - `Build and deployment` → `Source` 選 `Deploy from a branch`
   - `Branch` 選 `main`，資料夾選 `/docs`，按 **Save**
   - 等待約 1 分鐘即可取得專屬網址：`https://<你的帳號>.github.io/<儲存庫名稱>/`
4. **開啟自動寫入權限**：
   - 進入 `Settings` → `Actions` → `General`
   - 最下方 `Workflow permissions` 勾選 **Read and write permissions**，按 **Save**
5. **手動執行第一次抓價**：
   - 點上方 `Actions` → 左側選 **Update Flight Fares** → 點右側 **Run workflow**
   - 執行完成後重新整理你的 GitHub Pages 網址，就會看到真實即時票價（預設之後每 6 小時自動更新一次）。

## 客製化與進階設定

- **增減航線與掃描天數**：直接編輯 `config.json` 中的 `routes`（將 `enabled` 改為 `true` 或 `false`）與 `scan_days_ahead`（預設 90 天）。
- **單一航線即時刷新**：在 GitHub `Actions` → `Run workflow` 填入航點代碼（例如 `NRT` 或 `FUK`），1 分鐘內即可單獨刷新該航線。
- **備援高穩定引擎（可選）**：預設使用免費免 Key 的 `fast-flights`；若未來遇到 Google 限流，可至 SerpApi 申請免費帳號，並到儲存庫 `Settings` → `Secrets and variables` → `Actions` 新增名為 `SERPAPI_API_KEY` 的 Secret，腳本會自動切換成 SerpApi 引擎。
