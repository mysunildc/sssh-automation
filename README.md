# sssh-automation

臺北市公文系統自動化：登入、簽收、承辦、結案存查、上網公告，一支 `main.py` 跑完。

## 功能

把資訊組每天在 **edoc 公文系統** 的例行操作全自動化。執行一次 `main.py`，它會依序：

1. **登入** — 用自然人憑證（讀卡機 + PIN）登入台北市單一身分驗證 → TAIPEION → edoc 公文系統。
2. **簽收** — 自動處理催辦訊息、把「待簽收」公文全選簽收。
3. **承辦中公文** — 點開公文 → 下載 zip → 解壓 → 餵 LLM 產出「總結」（含存查分類、承辦文字、動作）
   → 依總結自動填「擬辦文字」並存檔（動作=陳會才送陳會、none 則留在承辦中）。
4. **結案存查** — 迴圈處理「待結案」清單：確認主管已「如擬」核可 → 下載歸檔 →
   填存查表單（檔號／案次號）→ PIN 簽章 → 寫存查標記，直到清空。
5. **上網公告** — 結案後若該公文總結判定要「於官網公告」，自動登入校網、發佈到
   **圖書館公告**（標題=主旨、內容=條列摘要、附上公文主檔與 `*ATTCH*` 附件、置頂、
   依分類同步至「最新消息」研習資訊／處室公告）。附件顯示名稱：主檔＝主旨前 32 字（結尾標點去掉）、
   `ATTCHn`＝「主檔名稱-附件n」（校網無障礙檢查擋系統檔名）；跳出「存檔前建議先修正」抽屜時，
   無「建議必改」（如個資審查）就按「仍要存檔」，有必改則停下。

另有手動發佈校網公告的小工具（見下方「手動發佈校網公告」）。

## 重點

> 全程盡量無人值守；只有 **螢幕解鎖** 這類實體動作需要你本人(待驗證，列為下個改進點)。
> 下載專案後只要做兩件事就能用：**裝相依套件**(這讓你的AI先幫你看完專案幫你做就好) + **建立 `env.env` 帳密檔**（見下方「環境需求」）。
> 由於做公文總結需要 LLM，使用順序可在 `env.env` 的 `summarize_llm_order` 設定；沒設定時用程式預設順序（`summarize_doc.py` 的 `DEFAULT_LLM_ORDER`）:
> 1. **Antigravity `agy` CLI**(Google 帳號 OAuth、免費 — 取代已被 Google 於 2026-06-18 停用免費 OAuth 的舊 gemini CLI)
> 2. **Google AI Studio(Gemini)API key**(免費層，key 依序取 `env.env` 的 `google_ai_studio_api_key`、環境變數 `GEMINI_API_KEY`、`~/.claude/shared-credentials.md`)
> 3. **本機 claude.ai 訂閱**(`claude -p`)
> 4. **Anthropic API key**(`env.env` 的 `anthropic_api_key` 或環境變數 `ANTHROPIC_API_KEY`)
>
> 注意：`env_example.env` 範本填的順序是 `claude` 第一，照範本複製成 `env.env` 就以範本順序為準。

- **「陳會」送出不可復原**：程式點「陳會」會把公文真的送給下一關；測試程式修正時不要讓完整 `main.py` 跑進會送出的後段。結案存查可復原。
- `env.env`（PIN、校網帳密）已在 `.gitignore`，不進 git；本 repo 是公開的。

## 環境需求

- Windows 10(**必須在螢幕未鎖定、且桌面 Active 的狀態執行** — 鎖屏會阻擋 HiCOS 讀卡;RDP 斷線後 SendInput 全被拒,`main.py` 起手會自動偵測並 STOP)
- 讀卡機接在**主機**上,而你**透過遠端桌面(RDP)操作**時,請先讀下方「遠端桌面(RDP)與讀卡機」一節
- Python 3.12+（結案存查用到 3.12 才有的 `shutil.rmtree(onexc=...)`；建議與原作者一樣用 3.14，以 Windows `py` 啟動器執行）
- Google Chrome
- HiCOS 自然人憑證跨平台元件 + 讀卡機 + 卡片
- 公文系統 KdApp 本地元件(已隨 edoc 安裝;監聽 `http://127.0.0.1:16888`)

### 遠端桌面(RDP)與讀卡機

讀卡機接在主機、你用 RDP 連進來操作時，Windows 會把「在 RDP 連線中才啟動的程式」的讀卡重導到你這端，造成「有時讀得到卡、有時讀不到」。
`main.py` 起手會自動把簽章元件 `TCGServiSign` 切到 session 0（`servisign_utils.ensure_servisign`）；要讓不跑 `main.py` 時也生效，以系統管理員身分執行一次
`scripts\install_servisign_watchdog.ps1` 安裝常駐守護排程。原理、限制與遇到 STOP 訊息怎麼辦見 [docs/RDP與讀卡機.md](docs/RDP與讀卡機.md)。

另外兩個只能靠人的實體條件:**桌面不能鎖屏**(鎖屏擋 HiCOS 讀卡),以及跑到 KdApp「匯出公文資料」
對話框那一段(log 有 `等「匯出公文資料」對話框出現`)時**不要動鍵盤滑鼠**(那段用實體鍵盤輸入)。

### 安裝相依套件

```powershell
py -m pip install pillow pyautogui selenium pywin32 pyyaml pywinpty pypdf psutil
py -m pip install pytest      # 跑單元測試用
```

- `pyautogui`:主流程登入時把 Chrome 拉到前景、讀像素判斷並點「允許」對話框(`taipeion_login_selenium.py`);備援像素版登入 (FEATURES[1]) 也用
- `pillow`:備援像素版登入截圖(`browser_utils.py` 的 `ImageGrab`)
- `selenium`:主力 DOM 版登入 + 公文系統流程
- `pypdf`:公文總結時抽主檔 PDF 的文字(沒裝就產不出總結)
- `pyyaml`:`fill_in_draft.py` 讀 `fill_in_draft.yaml` 擬辦模板與預設值
- `pywin32`:下載解壓後最小化/關閉開在下載目錄的檔案總管視窗(選用,沒裝只印 WARN)。「匯出公文資料」對話框是用 Python 內建的 `ctypes` 呼叫 Win32 `SendInput` 處理,不靠 pywin32
- `psutil`:刪目錄被鎖時,找出把工作目錄卡在那裡的程序(選用)
- `pywinpty`:公文總結 antigravity backend 用 — 把 `agy` CLI 包進 ConPTY(agy 在 non-TTY 下會把回應從 stdout 丟掉,需偽終端機取回)
- 選用:`anthropic`(anthropic backend 才需要);`claude`、`agy` 是外部 CLI,用到對應 backend 才要裝

Selenium Manager 會自動下載匹配的 ChromeDriver,不需手動安裝。

### 建立 env.env(帳密設定檔)

`env.env` 為 key=value 一行一筆,`#` 開頭整行為註解。範例:

```
# 帳密設定:# 開頭整行忽略
pin=你的6位數PIN
sssh_account=校網帳號
sssh_password=校網密碼
sssh_publisher=系管師R
sssh_publish_unit=網管中心
```

- `pin`:自然人憑證 PIN(edoc 登入用)
- `sssh_account` / `sssh_password`:松高校網帳密登入用(上網公告 document_closure_post_web)
- `sssh_publisher`:上網公告表單「發布者」欄要填的名稱(校網該欄必填、自動化開表單時為空)
- `sssh_publish_unit`:上網公告表單「發布單位」下拉要選的單位(擇一,須與站上該下拉**實際**選項文字一致)。可選項由校網後台的帳號群組決定、會變動(2026-09-23 實測 robot 帳號只剩「圖書館」「網管中心」);填錯時程式不會發佈,會在 run.log 印出「站上可選=[...]」,照那份清單改即可。

- 公文總結的 LLM 設定(`summarize_llm_order`、各 backend 的模型與 key)見 `env_example.env` 的說明;用 `claude` backend 時建議釘住 `summarize_claude_model`,否則會跟著 Claude Code 全域預設模型換。

> env.env 已在 .gitignore,**絕對不會推上 GitHub**。下載專案後**必須自己手動建立這個檔**(可把 `env_example.env` 複製改名後再改值)並填入上述值。

## 執行方式

```powershell
py main.py          # 預設跑 FEATURES[0](Selenium + 點公文 + 公文系統處理)
py main.py 2        # 跑 FEATURES[1](pyautogui 像素版備援,只到登入)
py main.py 3        # 跑 FEATURES[2](Selenium + 點公文 + 結案存查)
```

執行前會用 `scripts\close-profile2-chrome.ps1` 關掉自動化用的 Chrome(命令列帶 `Chrome-Selenium`、`--remote-debugging-port`、`--test-type=webdriver` 或 `Profile 2` 的 chrome.exe)與所有 `chromedriver.exe`;一般個人 Chrome 不會被關,但用「Profile 2」開的會一起被關。接著做起手式檢查(輸入法切英文 → 桌面狀態 → 簽章元件),跑完即退出回 shell。

### 階段測試入口

各階段也可獨立跑。這些入口**不會接手既有 Chrome**:會先關掉自動化用 Chrome、重開一個直接到 edoc 首頁,沿用 profile 裡的登入狀態(`session 過期會提示去跑 main.py 重登`);不做 edoc 二次 PIN 登入與起手式檢查,細節見 [ONBOARDING.md](ONBOARDING.md) §5。

```powershell
py document_system.py                       # 從 edoc 公文系統入口往下跑(會跑進擬辦/陳會)
py pending_doc_handler.py                   # 同 document_system 路徑,只是訊號燈擺在閱覽器分頁(會跑進擬辦/陳會)
py document_closure\document_closure.py     # 只跑結案存查
```

## 手動發佈校網公告（不走公文流程）

自己指定標題與內文，發到校網「圖書館公告」並同步「最新消息」。

```
python scripts\post_announcement.py --title "標題" --body-file 內文.txt
python scripts\post_announcement.py --title "標題" --body "第一段
第二段" --category 重要消息 --category 處室公告
```

- 預設：同步「最新消息-重要消息」、置頂、效期 1 個月（`--expire-months N` 調整）、發布單位／發布者取 `env.env`。
- `--no-pin` 不置頂；**`--dry-run` 只填表單並讀回欄位、不按發布**，用來先確認。內文每行一段。
- 會先關掉 Selenium 專用 Chrome 再自己開一個；登入沿用既有的校網帳密流程。
- 發布後工具不會再回頭驗證，請到校網首頁確認已上架（2026-11-04 首次使用時是用首頁與圖書館公告列表比對標題）。

## 故障排除

| 症狀 | 解法 |
|------|------|
| `session not created: Chrome instance exited` | 跑 `scripts\close-profile2-chrome.ps1` 清殘留與 lock 檔 |
| Chrome 跳「要儲存密碼嗎」對話框 | 按「不用了,謝謝」一次,Chrome 會永久記住 |
| 鎖屏下執行失敗 | **正常** — Windows 鎖屏會阻擋 HiCOS 讀卡,必須未鎖定 |
| PIN 一直填不進去 | 確認 env.env 存在且含 `pin=六位數字` |
| 公文下載對話框沒被自動填路徑 | 路徑是用 `SendInput` 模擬鍵盤打進去的:看 run.log 有沒有 `SendInput 被拒(ERROR_ACCESS_DENIED)`(RDP 斷線或鎖屏);那段執行中不要動鍵盤滑鼠;若手動操作正常但程式失敗,先確認沒切到列印預覽分頁(會搶焦點) |
| 解壓後內容中文檔名亂碼 | Python < 3.11 不支援 `metadata_encoding`;本程式整體需要 Python 3.12+,升級即可 |
| zip 內頂層出現新的殼層資料夾名 | 把新名稱加進 `pending_doc_handler.py` 的 `_FLATTEN_CANDIDATE_NAMES` |
| 結案存查 pinCode 填不進去 | 不會中止 — 自己手動把 PIN 填完按確定,verify 階段給 30s 仍會自動寫標記檔 |
| 結案存查迴圈跑不停 | `process_document_closure` 有 `max_iterations=30` 保險;正常情況 待結案=0 就會結束 |
| 找不到 `*總結*.md` 可讀檔號 | 確認承辦中那輪 `summarize_doc` 有跑成功(`document_download/<doc_no>/` 內要有總結檔) |
| 4-2 沒填辦理文字 / 沒按鈕 | 跑 `fill_in_draft._dump_candidates` 重新鎖定選擇器;確認公文閱覽器分頁已載入辦理區 |
| 4-2 填了字但動作不對 | 動作直接取自總結檔第 3 行 `### <承辦方式>`(由 `summarize_doc.md` 對應表決定),檢查總結檔內容;沒有總結檔或缺欄時走 `fill_in_draft.yaml` 的 `default`(遵照辦理、動作 none)。`fill_in_draft.yaml` 的舊 rules 查表已棄用 |

## 目前狀態

- 例行流程用 `py main.py` 執行，全程盡量無人值守；只有螢幕解鎖這類實體動作需要人。
- 2026-12-01 校網新上線無障礙／個資審查抽屜，上網公告已配合：自動改附件名稱並處理抽屜。
- 過程紀錄在 `工作紀錄/`。

## 相關文件

- [docs/程式說明.md](docs/程式說明.md)：專案結構（各模組做什麼）、FEATURES 各流程的逐步說明、新增功能的方法
- [docs/RDP與讀卡機.md](docs/RDP與讀卡機.md)：RDP 下讀卡機的行為、session 0 解法、守護排程、STOP 訊息處理
- [flowchart.md](flowchart.md)：Mermaid 全流程圖
- [ONBOARDING.md](ONBOARDING.md)：給接手者（與其 Claude Code）的交接手冊，含 README 沒寫、換機器一定會撞到的事
- [summarize_doc.md](summarize_doc.md)：公文總結的 LLM 規格
- `工作紀錄/`：實機排查與修改過程
