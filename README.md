# HKJC 亞盤高命中率 AI 投注助手

專為香港用戶設計的自動化亞盤（讓球盤）分析與 Telegram 推送助手。

## 核心運作方式
1. **馬會讓球盤場次過濾**：只追蹤馬會有開讓球盤（HDC）的比賽。
2. **精準賽事範圍**：
   - **歐洲五大聯賽（英超、西甲、意甲、德甲、法甲）**：全時段（包括香港凌晨場）。
   - **其他所有馬會讓球賽事**：香港時間 **07:00 – 23:59** 日間開賽場次（如澳職、日職、韓職、早場歐洲波等）。
3. **只看外圍大莊家 + 高命中率篩選**：
   - 開賽前 **50 分鐘** 抓取外圍大莊（Pinnacle、Bet365、Sbobet 等）亞盤快照。
   - 開賽前 **15 分鐘**（可於環境變數調整）複檢臨場盤口走勢，篩出「低水強勢＋大莊一致降水或升盤」場次，排除平手盤、盃賽輪換及臨場退盤地雷場。
4. **Gemini AI 排雷審查**：只針對通過量化初篩的場次抓取官方首發、傷停與聯賽近況，由 Gemini 擔任「一票否決官」，三方一致且無紅旗才推送至 Telegram。
5. **自動記賬與結算**：Telegram 卡片附帶「✅ 我已落注 / ⏭️ 略過這場」按鈕；賽後自動結算贏全／贏半／走盤／輸半／輸全，並於每週一早上推送命中率週報。

---

## 本機快速試跑（免任何 API Key）

```bash
cd hkjc-ai-assistant
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 零金鑰全流程模擬測試（會列印完整 Telegram 推薦卡片與模擬結算）
python3 main.py --mock
```

---

## 你需要準備的 3 組免費金鑰

### 1. Telegram Bot Token 與 Chat ID
1. 在 Telegram 搜尋 `@BotFather`，傳送 `/newbot`，按提示改名，取得 **Bot Token**。
2. 點進你剛建立的 Bot，按一次 **Start**。
3. 在 Telegram 搜尋 `@userinfobot`（或 `@RawDataBot`），按 Start，取得你的數字 **Id**（即 `TELEGRAM_CHAT_ID`）。

### 2. API-Football Key（外圍大莊賠率 + 首發 + 傷停）
1. 前往 [API-Football Dashboard](https://dashboard.api-football.com/register) 免費註冊（Free Plan 每日 100 次請求，系統已內建 SQLite 快取與批量查詢，一般每日僅用約 20–45 次）。
2. 登入後在 **Account → My Access** 複製你的 **API Key**（填入 `API_FOOTBALL_KEY`）。

### 3. AI API Key（香港原生可用，二選一即可）

#### 方案 A：OpenRouter（推薦，有免費模型，亦可透過它呼叫 Gemini）
1. 前往 [OpenRouter](https://openrouter.ai/) 註冊登入（香港直接可用）。
2. 點右上角頭像 → **Keys** → **Create Key**，複製金鑰填入 `AI_API_KEY`。
3. 環境變數設定：
   - `AI_PROVIDER=openai_compatible`
   - `AI_BASE_URL=https://openrouter.ai/api/v1`
   - `AI_MODEL=deepseek/deepseek-chat-v3-0324:free`（免費；若日後儲值幾美元，亦可改用 `google/gemini-2.5-flash` 或 `deepseek/deepseek-chat`）

#### 方案 B：DeepSeek 官方 API（繁體中文推理強、超便宜、香港直連）
1. 前往 [DeepSeek 開放平台](https://platform.deepseek.com/api_keys) 建立 API Key 填入 `AI_API_KEY`。
2. 環境變數設定：
   - `AI_PROVIDER=openai_compatible`
   - `AI_BASE_URL=https://api.deepseek.com/v1`
   - `AI_MODEL=deepseek-chat`

---

## 部署到 Zeabur（7×24 自動運作）

1. 將 `hkjc-ai-assistant` 資料夾上傳到你的 **GitHub 私人倉庫（Private Repository）**（切勿把 `.env` 上傳，`.gitignore` 已自動排除）。
2. 登入 [Zeabur](https://zeabur.com/)，建立新專案，地區建議優先選擇 **香港 / 東京 / 新加坡**（連線馬會較穩定）。
3. 點 **Add Service → Git**，選擇你剛上傳的倉庫。Zeabur 會自動偵測 `Dockerfile` 並建置。
4. 在服務的 **Variables（環境變數）** 分頁，貼上並填寫以下關鍵變數：
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID`
   - `API_FOOTBALL_KEY`
   - `AI_PROVIDER=openai_compatible`
   - `AI_API_KEY`
   - `AI_BASE_URL=https://openrouter.ai/api/v1`（如用 DeepSeek 改為 `https://api.deepseek.com/v1`）
   - `AI_MODEL=deepseek/deepseek-chat-v3-0324:free`（如用 DeepSeek 改為 `deepseek-chat`）
   - `DB_PATH=/data/assistant.db`
   - `NOTIFY_BEFORE_MINUTES=15`
5. （建議）在服務的 **Storage / Volumes** 分頁新增掛載路徑 `/data`，確保重新部署時歷史命中率紀錄不會消失。
6. 部署完成後，你的 Telegram 就會立即收到「🚀 亞盤高命中投注助手已啟動」通知！

---

## Telegram 常用互動指令
- `/status` — 查看系統目前追蹤中、即將開賽的馬會讓球賽事
- `/stats` — 查看近 7 日與歷史累計命中率、不輸盤率與盈虧統計
- `/scan` — 立即重新同步一次馬會讓球盤清單
- `/help` — 查看所有指令
