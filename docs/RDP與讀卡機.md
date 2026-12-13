# 遠端桌面(RDP)與讀卡機

從 README 搬出的詳細說明（2026-12-14）。

讀卡機接在主機、你用 RDP 連進來操作時,會遇到「有時讀得到卡、有時讀不到」。這不是卡片壞,
是 Windows 的設計([Smart Card and Remote Desktop Services](https://learn.microsoft.com/en-us/windows/security/identity-protection/smart-cards/smart-card-and-remote-desktop-services)、
[Why can't I see my local smartcard readers when I connect via RDP?](https://learn.microsoft.com/en-us/archive/blogs/instan/why-cant-i-see-my-local-smartcard-readers-when-i-connect-via-rdp)):

- `winscard.dll` 在**被載入的那一刻**決定走向:程式在 **RDP session 內**載入它 → 所有讀卡呼叫
  **重導到你連進來的那台電腦**,永遠看不到主機上的讀卡機;在 **console** 載入 → 本機處理。
- 已經載入的程式**不受之後 RDP 連線影響**。所以簽章元件 `TCGServiSign` 只要是在本機語境
  (開機登入時的啟動項、或 RDP **已斷線**時)被拉起並一直活著,之後 RDP 連進來照樣能讀主機的卡
  —— 這就是平常能用的原因。
- 會壞的情境:`TCGServiSign.exe` 主程式偶爾會自己掉(實測 RDP 重連後容易發生)。掉了之後若在
  **RDP 連線中**被重新拉起,新的讀卡 context 就走重導 → 登入頁一直「重新檢測」、PIN 欄位不出現。

**解法(2026-09-24 實機驗證,`main.py` 起手自動做,`servisign_utils.ensure_servisign`)**:
在 RDP 語境下,程式會把簽章元件的主程式 `TCGServiSign.exe 0` 以 **SYSTEM 身分啟動到 session 0**
(透過排程工作;`scripts/servisign_session0.ps1`,需提權 —— 本機 UAC 設為提權不提示,全自動;其他
機器會跳 UAC 要按「是」)。session 0 的 winscard 走本機 PC/SC,所以**同一個 RDP 連線下登入頁就能偵測到
卡**(實測:元件在使用者 session → 停在「請確認已接上讀卡機」;切到 session 0 → 「登入」按鈕出現)。
- 只啟動主程式、不啟動 Monitor:Monitor 在沒有桌面的 session 0 會立刻退出。
- 登入啟動項的 Monitor 之後在使用者 session 起來時,看到 56420 已被 session 0 持有就不會再拉第二份,
  兩者可並存(實測)。
- console 語境維持原本 Monitor 方式重啟,並用 WinSCard 實測讀卡機可見。**WinSCard 檢查只在 console
  有意義**:RDP 下任何新程序自己的 winscard 也被重導、清單必為空,不能拿來判元件能不能讀卡。

**常駐守護排程(2026-10-21 起,不跑 `main.py` 也生效)**:只靠 `main.py` 起手式不夠 —— 廠商 Monitor 在每次
登入 / RDP 重連時會把主程式重拉回使用者 session(實測 2026-10-21 重連後 1 秒內全部重啟),手動用瀏覽器
登入時就又讀不到卡。以系統管理員身分執行一次 `scripts\install_servisign_watchdog.ps1`,會註冊 SYSTEM 排程
`TCGServiSign_Session0_Watchdog`:開機、每次登入/RDP 連線/重連後 15 秒、以及每 2 分鐘檢查一次,
56420 不是 session 0 的 `TCGServiSign` 持有就呼叫 `servisign_session0.ps1` 切回去(log:
`%ProgramData%\TCGServiSign_Session0\watchdog.log`)。搬移 repo 後要重跑安裝;`-Uninstall` 移除。
SYSTEM 排程以一般權限的 `Get-ScheduledTask` 看不到,要在系統管理員視窗查。

**限制(微軟設計,無法繞過)**:讀卡機廠商的「智慧卡讀卡機自我檢測程式」、HiCOS 卡片管理工具這類
**在 RDP 視窗裡新開的程式**,讀卡一律被重導到 RDP 用戶端 → 在 RDP 下永遠顯示「讀卡機尚未正確安裝」。
這不代表網頁登入/簽章不能用(那走 session 0 的簽章元件)。要在 RDP 下讓這類工具也讀到卡,只能把讀卡機
改插在 RDP **用戶端**電腦並在遠端桌面連線的「本機資源 → 智慧卡」打勾(用戶端也要裝讀卡機驅動)。

遇到 STOP 訊息時:

| 狀況 | 怎麼做 |
|---|---|
| 「RDP 語境下無法把簽章元件切到 session 0…提權腳本回傳 1」 | 在 UAC 對話框按「是」後重跑;或以系統管理員身分手動執行 `scripts\servisign_session0.ps1`(細節見 `%TEMP%\servisign_session0.log`);或到主機 console 跑。提權前程式不會殺任何進程,UAC 被拒時元件維持原狀 |
| 「桌面狀態 = Disconnected」 | RDP 斷線了,KdApp 對話框的鍵盤輸入會全被拒;連回並保持連線、不鎖屏 |
| console 下仍讀不到讀卡機 | 真的是硬體/HiCOS 問題:拔插讀卡機、用 HiCOS 卡片管理工具檢測 |

另外兩個只能靠人的實體條件:**桌面不能鎖屏**(鎖屏擋 HiCOS 讀卡),以及跑到 KdApp「匯出公文資料」
對話框那一段(log 有 `等「匯出公文資料」對話框出現`)時**不要動鍵盤滑鼠**(那段用實體鍵盤輸入)。
