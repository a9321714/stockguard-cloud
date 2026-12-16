# StockGuard-Cloud｜0 元雲端全自動 50 萬 AI 台股模擬實戰盤

電腦關機也能 24 小時在雲端連續跑幾個月！每逢台股週一至週五下午 `16:35`，GitHub Actions 自動醒來抓 30 檔主流台股盤後價量、6 條排雷紅旗與最新台灣財經新聞，執行 **起始 50 萬元＋每月 5 號自動入帳 2 萬元** 的 AI 模擬買賣，並與「同期無腦定期買 0050」同場 PK，自動更新手機友善傻瓜戰報網頁。

## 3 分鐘啟用 0 元全自動雲端運行
1. 在您的 GitHub 建立一個專屬新倉庫（例：`stockguard-cloud`）。
2. 將本資料夾 `d:\Projects\StockGuard-Cloud` 推送到該倉庫的 `main` 分支：
   ```powershell
   Set-Location d:\Projects\StockGuard-Cloud
   git init -b main
   git add .
   git commit -m "feat: initialize StockGuard-Cloud 50w AI paper trader"
   git remote add origin https://github.com/<您的帳號>/stockguard-cloud.git
   git push -u origin main
   ```
3. 到 GitHub 倉庫頁開啟兩個開關：
   - **Settings ➔ Pages**：Source 選 `Deploy from a branch`，Branch 選 `main`、資料夾選 `/docs`，按下 Save ➔ 1 分鐘後即可拿到您的手機專屬戰報網址 `https://<您的帳號>.github.io/stockguard-cloud/`！
   - **Actions**：確認啟用 `StockGuard 每日盤後 AI 50萬模擬盤` 工作流（並可隨時點 `Run workflow` 手動觸發）。

## 如何增減 AI 操盤的台股名單
直接編輯 [config/universe_30.json](./config/universe_30.json)，加入或移除台股代號（可直接在 GitHub 網頁版線上修改儲存），隔天 16:35 就會自動生效。
