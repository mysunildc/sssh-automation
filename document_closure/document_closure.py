"""
document_closure.py
結案存查功能主模組 — 假設 driver 已導航到 edoc 公文首頁（已登入）。

呼叫方式：
1) 從 main.py 串接（FEATURES[2]，python main.py 3）：
     process_document_closure(driver)
2) 單獨執行（跳過登入，直接開 Chrome 到 edoc）：
     py document_closure/document_closure.py
   session 過期時會提示跑 main.py 重新登入。
"""

import glob
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime

sys.stdout.reconfigure(encoding='utf-8')

# 注意:selenium 是這個 process 的硬性相依(driver 物件從 document_system 傳進來時
# Selenium 必定已 load),這裡 import By 提早到模組層級,避免 _has_approval_text
# 在 while 迴圈每輪都重複 import。
from selenium.webdriver.common.by import By  # noqa: E402

# 單獨執行（python document_closure/document_closure.py）時，Python 只把腳本所在的
# document_closure/ 加進 sys.path，找不到專案根目錄的 taipeion_login_selenium /
# document_system 等模組。把專案根目錄（本檔的上層目錄）插進 sys.path 才能 import。
# 從 main.py 以 package 形式 import 時根目錄已在 path，重複插入無害。
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

# edoc 公文首頁 URL（與 document_system.py 保持一致）
EDOC_HOME_URL = "https://edoc.gov.taipei/tcqb/home/default.jsp?inLine=Y"

# 結案存查下載目標 — 用絕對路徑(CDP setDownloadBehavior 要求絕對路徑)。
# 與承辦中流程的 document_download/ 分開,結案存查獨立存放在 document_download_closure/
CLOSURE_DOWNLOAD_DIR = os.path.normpath(os.path.join(_PROJECT_ROOT, "document_download_closure"))

# 結案存查判定關鍵字 — 公文閱覽器右側「核決」意見區出現此字串,代表主管已核可,
# 才執行下載+結案存查動作。其他狀態(如還在簽核、意見有異)保守不動作。
_APPROVAL_KEYWORD = "如擬"


def _copy_meta_files_from_pending(closure_dir):
    """從 document_download/<同公文文號>/ 找 *總結*.md + *內容.txt 複製到 closure_dir。

    結案存查時公文在承辦中流程通常已產生兩種 meta 檔(由 summarize_doc 產出):
    - *內容.txt:純文字版完整內容(發文日期/字號/主旨/說明/附件)
    - *總結.<LLM 模型名>.md:含分類標記 + LLM 摘要
    把兩類 meta 檔都歸檔到結案存查目錄,讓最終歸檔目錄包含完整脈絡(原始檔 +
    純文字內容 + LLM 摘要),不必兩個資料夾翻來翻去。

    流程:
    1. closure_dir basename = 公文文號(例 MWAA1156005236)
    2. pending_doc_handler.DOWNLOAD_DIR/<公文文號>/ glob *總結*.md + *內容.txt
    3. shutil.copy2 各檔到 closure_dir(保留 mtime)

    回成功複製的檔數(>=0)。源目錄不存在或無命中檔都印 WARN 回 0。
    """
    from pending_doc_handler import DOWNLOAD_DIR as _PENDING_DIR

    doc_no = os.path.basename(os.path.normpath(closure_dir))
    src_dir = os.path.join(_PENDING_DIR, doc_no)
    if not os.path.isdir(src_dir):
        print(f"      [WARN] 找不到承辦中目錄 {src_dir},無 meta 檔可複製")
        return 0

    # 收集 *總結*.md + *內容.txt;sorted 讓 log 順序可預測
    patterns = ["*總結*.md", "*內容.txt"]
    target_files = []
    for pat in patterns:
        target_files.extend(glob.glob(os.path.join(src_dir, pat)))
    target_files = sorted(target_files)

    if not target_files:
        print(f"      [WARN] {src_dir} 內無 *總結*.md 或 *內容.txt")
        return 0

    count = 0
    for src_path in target_files:
        dst_path = os.path.join(closure_dir, os.path.basename(src_path))
        try:
            shutil.copy2(src_path, dst_path)
            print(f"      OK:複製 {os.path.basename(src_path)} → {closure_dir}")
            count += 1
        except OSError as e:
            print(f"      x  複製 {src_path} 失敗:{type(e).__name__}: {e}")
    return count


# 獨立程序跳 MessageBox:標題/訊息從 argv 讀,不拼進程式碼字串(免引號跳脫問題)。
# 0x40 = MB_ICONINFORMATION、0x10000 = MB_SETFOREGROUND、0x40000 = MB_TOPMOST。
_MSGBOX_CODE = ("import ctypes,sys;"
                "ctypes.windll.user32.MessageBoxW(0,sys.argv[2],sys.argv[1],0x40|0x10000|0x40000)")
_DETACHED_PROCESS = 0x00000008
_CREATE_NEW_PROCESS_GROUP = 0x00000200


def _popup_notice(title, message):
    """跳一個置頂的 Windows 提示視窗給使用者看。用獨立程序開,**不擋**自動化流程,
    主程式結束後視窗仍在,等使用者按確定。失敗只印 WARN、回 False,絕不 raise。"""
    exe = sys.executable
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.isfile(pythonw):
        exe = pythonw  # 不帶主控台視窗
    try:
        subprocess.Popen([exe, "-c", _MSGBOX_CODE, title, message],
                         creationflags=_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP,
                         close_fds=True)
        print(f"      OK:已跳提示視窗「{title}」")
        return True
    except Exception as e:
        print(f"      [WARN] 跳提示視窗失敗:{type(e).__name__}: {e}")
        return False


def _notify_missing_pending_summary(doc_no):
    """待結案公文在本機承辦中找不到總結(可能使用者自己處理過、或在別台電腦處理)
    → 跳提示讓使用者知道(2026-11-30 使用者要求);流程照常補產總結、繼續存查。"""
    _popup_notice(
        "結案存查提示",
        f"待結案公文 {doc_no} 在本機承辦中資料夾找不到總結檔。\n\n"
        "可能是您自行處理過,或在別台電腦處理過承辦中。\n"
        "程式會在結案目錄重新產生總結,並依總結的存查分類繼續存查。\n\n"
        "如需核對,請看 run.log 的存查檔號。")


def _ensure_summary_in_closure_dir(closure_dir):
    """確保結案目錄有 *總結.*.md(存查分類檔號的來源);沒有就在結案目錄就地跑
    summarize_doc 補產。回 True = 目錄內已有總結。

    情境:公文沒走過本程式的承辦中流程(人工處理、程式上線前的舊公文、承辦中目錄
    已被清掉),複製不到 meta 檔 → 2026-11-30 MWAA1156012263 因此讀不到分類、
    待結案迴圈第 1 輪就中止。summarize_doc 遇已存在的總結+內容會自行略過 LLM。
    """
    pattern = os.path.join(closure_dir, "*總結.*.md")
    if glob.glob(pattern):
        return True
    print(f"      結案目錄無 *總結.*.md,就地跑 summarize_doc 補產:{closure_dir}")
    try:
        import summarize_doc
        summarize_doc.summarize_extracted(closure_dir)
    except Exception as e:
        print(f"      [WARN] summarize_doc 補產失敗:{type(e).__name__}: {e}")
    if glob.glob(pattern):
        print("      OK:已補產總結")
        return True
    print("      [ERROR] 補產後仍無 *總結.*.md")
    return False


# JS 用「公文文號」表頭 column-index 精確定位含 doc_no 的列,並回傳該列的
# checkbox web element。先前 XPath 版 (`//tr[.//td[contains(...)]]`) 實測抓到
# 錯的列(可能列文字含其他 doc 號的字串、或 td 內有 nested element 影響 contains
# 比對),改成 column-index 比對「公文文號」那一欄的值 === doc_no 才命中,最精準。
# 回 {ok, cb, rowText} 或 {ok: false, reason, diagnostics}。
_FIND_ROW_CHECKBOX_JS = r"""
var docNo = arguments[0];
// 找「公文文號」表頭 column index
var ths = document.querySelectorAll('th');
var docNoIdx = -1;
var docNoTh = null;
for (var i = 0; i < ths.length; i++) {
    var t = (ths[i].textContent || '').trim();
    if (t.indexOf('公文文號') === -1) continue;
    docNoTh = ths[i];
    var hr = ths[i].parentElement;
    for (var j = 0; j < hr.children.length; j++) {
        if (hr.children[j] === ths[i]) { docNoIdx = j; break; }
    }
    break;
}
if (docNoIdx === -1 || !docNoTh) {
    return {ok: false, reason: '找不到「公文文號」表頭'};
}
var table = docNoTh.closest('table');
if (!table) return {ok: false, reason: '找不到 table'};
var rows = table.querySelectorAll('tbody tr');
// diagnostic:列出每列的「公文文號」cell 文字,失敗時 print 出來
var rowSnapshot = [];
var matched = null;
var matchedRowText = '';
for (var k = 0; k < rows.length; k++) {
    var cells = rows[k].children;
    if (docNoIdx >= cells.length) continue;
    var cell = cells[docNoIdx];
    var txt = (cell.textContent || '').trim();
    rowSnapshot.push('[' + k + '] 公文文號 cell = ' + JSON.stringify(txt));
    if (matched === null && txt.indexOf(docNo) !== -1) {
        matched = rows[k];
        matchedRowText = txt;
    }
}
if (!matched) {
    return {ok: false, reason: '找不到含「' + docNo + '」的列',
            diagnostics: rowSnapshot};
}
var cb = matched.querySelector('input[type=checkbox]');
if (!cb) return {ok: false, reason: '該列無 checkbox',
                 diagnostics: rowSnapshot};
return {ok: true, cb: cb, rowText: matchedRowText, allRows: rowSnapshot};
"""


def _check_pending_closeout_row(driver, doc_no, timeout=10):
    """在待結案清單找含 doc_no 的列、勾選該列的 checkbox。

    流程:
    1. _switch_to_frame_with_xpath:切到含「公文文號」表頭的 frame(dTreeContent)
    2. _FIND_ROW_CHECKBOX_JS:JS column-index 精確定位列 + 抓 checkbox
    3. _try_check_checkbox:iCheck-相容的勾選策略
    4. 讀 JS verify 真的勾起來了(防 iCheck API 報成功但 UI 沒更新)

    為何用 JS column-index 而非 XPath:先前 XPath `//tr[.//td[contains(...)]]`
    實測抓到錯的列(可能某 cell 的子元素內容意外含其他 doc 號的子串)。column-index
    版本明確比對「公文文號」那一欄的值,排除其他欄位干擾。

    回 True = 已勾選並 verify 通過;False = 任一步失敗。
    """
    from document_system import _switch_to_frame_with_xpath, _try_check_checkbox

    sentinel_xpath = "//th[contains(normalize-space(), '公文文號')]"
    if not _switch_to_frame_with_xpath(driver, sentinel_xpath,
                                        "待結案清單(找「公文文號」表頭)",
                                        timeout=timeout):
        print("[ERROR] 找不到待結案清單 frame")
        return False

    try:
        result = driver.execute_script(_FIND_ROW_CHECKBOX_JS, doc_no)
    except Exception as e:
        print(f"[ERROR] JS find row checkbox 例外:{type(e).__name__}: {e}")
        return False

    if not result or not result.get('ok'):
        reason = (result or {}).get('reason', 'unknown')
        diag = (result or {}).get('diagnostics') or []
        print(f"[ERROR] JS 找列 checkbox 失敗:{reason}")
        for line in diag:
            print(f"        {line}")
        return False

    cb = result['cb']
    row_text = result.get('rowText', '')
    all_rows = result.get('allRows', [])
    print(f"      OK:JS 定位含「{doc_no}」的列(該列公文文號 cell = 「{row_text}」)")
    print(f"      [diag] 清單共 {len(all_rows)} 列,各列公文文號:")
    for line in all_rows:
        print(f"        {line}")

    if not _try_check_checkbox(driver, cb):
        print(f"[ERROR] 勾選「{doc_no}」列的 checkbox 失敗(_try_check_checkbox 回 False)")
        return False

    # Double check:JS 讀該列 checkbox 真的 checked(避免 iCheck API 報成功
    # 但實際 DOM state 沒更新、或勾到別的 checkbox 的 false positive)
    try:
        checked_now = driver.execute_script("return arguments[0].checked;", cb)
    except Exception:
        checked_now = None
    if not checked_now:
        print(f"[ERROR] 勾選後 cb.checked={checked_now} — 勾選未生效")
        return False
    print(f"      OK:cb.checked=True,勾選確認生效")
    return True


# 「存查」按鈕 XPath 候選 — 與 document_system.SIGNOFF_BUTTON_XPATHS 同套路:
# edoc 清單上方按鈕多半是 <input value="存查">,純文字搜尋抓不到,要 @value。
_ARCHIVE_BUTTON_XPATHS = [
    "//input[@value='存查']",
    "//*[@value='存查']",
    "//button[normalize-space()='存查']",
    "//a[normalize-space()='存查']",
    "//input[@type='button' and @value='存查']",
    "//input[@type='submit' and @value='存查']",
    "//*[normalize-space()='存查' and (self::button or @role='button')]",
    "//*[normalize-space()='存查']/ancestor::button[1]",
    "//*[normalize-space()='存查']/ancestor::a[1]",
]


def _click_archive_button(driver, timeout=15):
    """點清單上方的「存查」按鈕(_ARCHIVE_BUTTON_XPATHS 由窄到寬)。

    使用 JS click 繞遮罩,呼叫前 driver focus 應已在含按鈕的 frame
    (_check_pending_closeout_row 已切好)。

    成功 → True;timeout 內所有 XPath 都失敗 → False。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for xp in _ARCHIVE_BUTTON_XPATHS:
            try:
                els = driver.find_elements(By.XPATH, xp)
            except Exception:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'}); "
                        "arguments[0].click();", el)
                    print(f"      OK:點到「存查」按鈕(XPath: {xp})")
                    return True
                except Exception:
                    continue
        time.sleep(0.5)
    print("[ERROR] 找不到「存查」按鈕(全部 XPath 都失敗)")
    return False


# #存查分類: 行的 8 位檔號 regex。spec 規範:
#   #存查分類:<分類文字> <8位數字>
# 例:`#存查分類:資安 03750402`
# 為防 LLM 偶有空白/全形冒號變異,放寬冒號接受「:或：」+ 任意空白;
# 8 位數字必須精確 8 碼(spec 的對應表就是 8 碼:0375040x)。
_ARCHIVE_CATEGORY_LINE_RE = re.compile(
    r'#\s*存查分類\s*[:：]\s*\S+\s+(\d{8})'
)
# fallback:若 LLM 漏寫分類文字、只放數字
_ARCHIVE_CATEGORY_FALLBACK_RE = re.compile(
    r'#\s*存查分類\s*[:：]\s*(\d{8})'
)


def _read_archive_category_from_summary(doc_no):
    """從 document_download_closure/<doc_no>/*總結.*.md 讀 #存查分類: 的 8 位檔號。

    summarize_doc.md 規格:總結檔最上方一行為 #存查分類:<分類文字> <8位檔號>。
    本函式讀檔、regex 抓 8 位數字。

    回字串(成功;如 '03750402')或 None(找不到目錄/檔/格式不符)。
    """
    src_dir = os.path.join(CLOSURE_DOWNLOAD_DIR, doc_no)
    if not os.path.isdir(src_dir):
        print(f"      [ERROR] 找不到結案目錄 {src_dir}")
        return None
    summary_files = sorted(glob.glob(os.path.join(src_dir, "*總結.*.md")))
    if not summary_files:
        print(f"      [ERROR] {src_dir} 內無 *總結.*.md")
        return None
    md_path = summary_files[0]
    try:
        text = open(md_path, encoding='utf-8').read()
    except OSError as e:
        print(f"      [ERROR] 讀 {md_path} 失敗:{type(e).__name__}: {e}")
        return None
    m = _ARCHIVE_CATEGORY_LINE_RE.search(text) or _ARCHIVE_CATEGORY_FALLBACK_RE.search(text)
    if not m:
        print(f"      [ERROR] {os.path.basename(md_path)} 內找不到 #存查分類:... <8位數字>")
        # 印開頭 5 行供除錯
        for i, line in enumerate(text.splitlines()[:5]):
            print(f"           line{i+1}: {line!r}")
        return None
    cat = m.group(1)
    print(f"      OK:從 {os.path.basename(md_path)} 讀到 #存查分類 檔號 = {cat}")
    return cat


# 填表 JS:找 value '0115' 的 input(spec 用語為「檔號」第一格)再取它的「下一個」
# input(同 parent 內第二個 text input)填 category。用 native setter 繞 React/Vue
# 攔截過的 value setter,並 dispatch input + change 觸發框架的 dirty/validation。
_FILL_CATEGORY_JS = r"""
var cat = arguments[0];
var inputs = document.querySelectorAll(
    'input[type=text], input[type=""], input:not([type])');
function setValue(target, val) {
    var desc = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype, 'value');
    if (desc && desc.set) {
        desc.set.call(target, val);
    } else {
        target.value = val;
    }
    target.dispatchEvent(new Event('input', {bubbles: true}));
    target.dispatchEvent(new Event('change', {bubbles: true}));
}
for (var i = 0; i < inputs.length; i++) {
    var first = inputs[i];
    if ((first.value || '').trim() !== '0115') continue;
    // 嘗試 1:同 parent 內 input 序列的下一個
    var parent = first.parentElement;
    if (parent) {
        var sib = parent.querySelectorAll(
            'input[type=text], input[type=""], input:not([type])');
        for (var j = 0; j < sib.length - 1; j++) {
            if (sib[j] === first) {
                setValue(sib[j+1], cat);
                return {ok: true, where: 'parent siblings',
                        newValue: sib[j+1].value};
            }
        }
    }
    // 嘗試 2:document.querySelectorAll 序列的下一個
    if (i + 1 < inputs.length) {
        setValue(inputs[i+1], cat);
        return {ok: true, where: 'global next', newValue: inputs[i+1].value};
    }
    return {ok: false, reason: '找到 value=0115 的 input 但無 next input'};
}
return {ok: false, reason: '找不到 value=0115 的 input'};
"""


def _fill_archive_form_category_input(driver, category_num, timeout=10):
    """把 8 位 category_num 填到存查表單「檔號」第一格(0115)右側的第二個 input。

    DOM 結構未知,策略:先嘗試 top-level,再遍歷所有 iframe;在每個 frame 內跑
    _FILL_CATEGORY_JS:找 value '0115' 的 input → 取它的下一個 input → set value
    + fire input/change。成功即停。

    成功 → True(driver focus 留在成功填到的 frame,後續若有再填的動作可接續);
    失敗 → False(印 diagnostic)。
    """
    deadline = time.time() + timeout
    last_reason = None
    while time.time() < deadline:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        try:
            r = driver.execute_script(_FILL_CATEGORY_JS, category_num)
            if r and r.get('ok'):
                print(f"      OK:top-level 填「{category_num}」(策略: {r.get('where')}, "
                      f"newValue={r.get('newValue')!r})")
                return True
            if r:
                last_reason = r.get('reason')
        except Exception as e:
            last_reason = f"JS 例外:{type(e).__name__}: {e}"
        try:
            iframes = driver.find_elements(By.XPATH, "//iframe | //frame")
        except Exception:
            iframes = []
        for ifr in iframes:
            try:
                name = ifr.get_attribute("name") or ifr.get_attribute("id") or "?"
                driver.switch_to.default_content()
                driver.switch_to.frame(ifr)
                r = driver.execute_script(_FILL_CATEGORY_JS, category_num)
                if r and r.get('ok'):
                    print(f"      OK:frame '{name}' 填「{category_num}」(策略: "
                          f"{r.get('where')}, newValue={r.get('newValue')!r})")
                    return True
                if r:
                    last_reason = f"frame '{name}': {r.get('reason')}"
            except Exception:
                continue
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        time.sleep(0.5)
    print(f"      [ERROR] 所有 frame 都填不到「檔號」第二格 input(last reason: {last_reason})")
    return False


# 用 label 文字定位表單欄位的工具 JS — 給後續所有「找 案次號 / 保存年限 / 密等
# 等 label 旁的 select / input」共用,避免每次都複製貼上 DOM 走訪邏輯。
_LABEL_LOOKUP_HELPERS_JS = r"""
function findLabelLeafByText(text) {
    // 葉子驗證:找含 text 的最小元素(本身文字 <= 20 字、且沒子元素也含 text)
    var all = document.querySelectorAll('label, span, div, td, th, p, b, strong');
    for (var i = 0; i < all.length; i++) {
        var el = all[i];
        var t = (el.textContent || '').trim();
        if (t.length > 20 || t.indexOf(text) === -1) continue;
        var inner = el.querySelectorAll('*');
        var hasChild = false;
        for (var j = 0; j < inner.length; j++) {
            var st = (inner[j].textContent || '').trim();
            if (st.indexOf(text) !== -1 && st.length <= 20) {
                hasChild = true; break;
            }
        }
        if (hasChild) continue;
        return el;
    }
    return null;
}
function nearestControl(labelEl, selector) {
    // 由 label 往父層走最多 5 層,找第一個符合 selector 的控制元素
    if (!labelEl) return null;
    var node = labelEl.parentElement;
    for (var d = 0; d < 5 && node; d++) {
        var c = node.querySelector(selector);
        if (c) return c;
        node = node.parentElement;
    }
    return null;
}
"""

# 選「案次號」+ 讀「保存年限」 JS。
# 案次號 select 在使用者填好 檔號 後,系統會 dynamically populate options。
# 我們選 selectedIndex = 1(跳過 index 0 的「請選擇」placeholder)、dispatch change,
# 系統的 change handler 應該自動填「保存年限」。回傳當下讀到的值。
_SELECT_CASE_NO_JS = _LABEL_LOOKUP_HELPERS_JS + r"""
var caseSel = nearestControl(findLabelLeafByText('案次號'), 'select');
if (!caseSel) return {ok: false, reason: '找不到 案次號 select'};
if (caseSel.options.length <= 1) {
    return {ok: false, reason: '案次號 options 未載入 (option count=' +
            caseSel.options.length + ')'};
}
caseSel.selectedIndex = 1;
caseSel.dispatchEvent(new Event('change', {bubbles: true}));
var optionText = caseSel.options[1].text;

var retInput = nearestControl(findLabelLeafByText('保存年限'), 'input');
var retVal = retInput ? (retInput.value || '').trim() : '';
return {ok: true, optionText: optionText, retention: retVal};
"""

# 只讀「保存年限」值用的 JS(系統可能 async 填入,主流程 poll 時用)。
_READ_RETENTION_JS = _LABEL_LOOKUP_HELPERS_JS + r"""
var retInput = nearestControl(findLabelLeafByText('保存年限'), 'input');
return retInput ? (retInput.value || '').trim() : '';
"""


def _select_case_no_and_read_retention(driver, timeout=10, retention_poll_s=2.0):
    """選「案次號」第一個非 placeholder option、確認系統自動填「保存年限」。

    流程:
    1. 遍歷 top + 所有 iframe 跑 _SELECT_CASE_NO_JS
    2. 命中後:若回傳的 retention 為空,poll 該 frame 內「保存年限」值最多
       retention_poll_s 秒(系統可能 async 填)
    3. 印選到的 option text 與 保存年限 值

    成功 → True (即使 retention 仍空也回 True,讓後續步驟自己決定是否容忍);
    失敗 → False。
    """
    deadline = time.time() + timeout
    last_reason = None
    while time.time() < deadline:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        frames_to_try = [None]
        try:
            frames_to_try += driver.find_elements(By.XPATH, "//iframe | //frame")
        except Exception:
            pass
        for ifr in frames_to_try:
            try:
                if ifr is None:
                    driver.switch_to.default_content()
                    frame_label = "top"
                else:
                    name = ifr.get_attribute("name") or ifr.get_attribute("id") or "?"
                    driver.switch_to.default_content()
                    driver.switch_to.frame(ifr)
                    frame_label = f"frame '{name}'"
                r = driver.execute_script(_SELECT_CASE_NO_JS)
            except Exception as e:
                last_reason = f"{type(e).__name__}: {e}"
                continue
            if not r or not r.get('ok'):
                if r:
                    last_reason = r.get('reason')
                continue
            print(f"      OK:{frame_label} 選到「{r.get('optionText')}」")
            retention = r.get('retention') or ''
            # 系統可能 async 填入「保存年限」,給點時間 poll
            if not retention:
                end = time.time() + retention_poll_s
                while time.time() < end:
                    time.sleep(0.1)
                    try:
                        retention = (driver.execute_script(_READ_RETENTION_JS) or '').strip()
                    except Exception:
                        retention = ''
                    if retention:
                        break
            if retention:
                print(f"      OK:「保存年限」= {retention}")
            else:
                print("      [WARN] 「保存年限」載入後仍為空 — 後續若必填可能會擋")
            return True
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        time.sleep(0.5)
    print(f"      [ERROR] 案次號選取失敗(last reason: {last_reason})")
    return False


# 「確定存檔」按鈕 XPath 候選 — 同 _ARCHIVE_BUTTON_XPATHS 套路
_CONFIRM_SAVE_BUTTON_XPATHS = [
    "//input[@value='確定存檔']",
    "//*[@value='確定存檔']",
    "//button[normalize-space()='確定存檔']",
    "//a[normalize-space()='確定存檔']",
    "//input[@type='button' and @value='確定存檔']",
    "//input[@type='submit' and @value='確定存檔']",
    "//*[normalize-space()='確定存檔' and (self::button or @role='button')]",
    "//*[normalize-space()='確定存檔']/ancestor::button[1]",
    "//*[normalize-space()='確定存檔']/ancestor::a[1]",
]


# 存查表單上方「附件歸檔」按鈕(與「確定存檔」同一列)
_ATTACHMENT_ARCHIVE_BUTTON_XPATHS = [
    "//input[@value='附件歸檔']",
    "//*[@value='附件歸檔']",
    "//button[normalize-space()='附件歸檔']",
    "//a[normalize-space()='附件歸檔']",
    "//*[normalize-space()='附件歸檔' and (self::button or @role='button')]",
    "//*[normalize-space()='附件歸檔']/ancestor::button[1]",
    "//*[normalize-space()='附件歸檔']/ancestor::a[1]",
]

# 附件歸檔頁的 URL 特徵(實測:.../tcqb/tbkn/aosdd/AOSDD017F_s09.jsp?showBack=N)
_ATTACHMENT_ARCHIVE_URL_MARKS = ("aosdd", "AOSDD017F")


def _click_button_in_any_frame(driver, xpaths, label, timeout=10):
    """在 top-level + 所有 iframe 內找第一個可見的 xpaths 元素並點下去。

    為何要自己遍歷 frame:edoc 內容區在 dTreeContent iframe,而呼叫端的 frame focus
    不一定還在那裡(例如前一步用 _search_keyword_in_all_frames 驗證過欄位,它命中
    top-level 就會把 focus 留在 top)。既有的 _fill_archive_form_category_input 等
    函式都是自己遍歷 frame,這裡比照辦理,不依賴呼叫端的 focus 狀態。
    (2026-09-18 實機:附件歸檔按鈕明明存在於 dTreeContent,卻因 focus 在 top 而找不到。)

    成功 → True(focus 留在點到的那個 frame);timeout 內都沒點到 → False。
    """
    def _try_here():
        for xp in xpaths:
            try:
                els = driver.find_elements(By.XPATH, xp)
            except Exception:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'}); "
                        "arguments[0].click();", el)
                    print(f"      OK:點到「{label}」(XPath: {xp})")
                    return True
                except Exception:
                    continue
        return False

    deadline = time.time() + timeout
    while True:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        if _try_here():
            return True
        try:
            iframes = driver.find_elements(By.XPATH, "//iframe | //frame")
        except Exception:
            iframes = []
        for ifr in iframes:
            try:
                driver.switch_to.default_content()
                driver.switch_to.frame(ifr)
            except Exception:
                continue
            if _try_here():
                return True
        if time.time() >= deadline:
            return False
        time.sleep(0.5)


def _click_attachment_archive_and_close(driver, open_timeout=15):
    """存查前必經步驟:點「附件歸檔」→ 開新分頁 → 直接關掉 → 回存查表單。

    使用者指定的流程(2026-09-18):存查表單載入後,要先點一次上方的「附件歸檔」,
    系統會另開一個附件歸檔分頁(AOSDD017F_s09.jsp,頁尾寫明「確認附件歸檔資料無誤後,
    即可逕行關閉視窗」),不需在該頁做任何輸入,直接關掉回到存查表單,再照原流程填
    檔號存查。

    關分頁後 **必須重新切回 dTreeContent frame** —— switch_to.window 會把 frame
    focus 重置回 top document,不切回去的話後面填檔號會全部找不到元素。

    成功 → True(focus 回到存查表單所在 frame);任一步失敗 → False。
    """
    from document_system import _switch_to_frame_with_xpath

    try:
        main_handle = driver.current_window_handle
        before = set(driver.window_handles)
    except Exception as e:
        print(f"      x  讀 window_handles 失敗:{type(e).__name__}: {e}")
        return False

    if not _click_button_in_any_frame(
            driver, _ATTACHMENT_ARCHIVE_BUTTON_XPATHS, "附件歸檔"):
        print("[ERROR] 找不到「附件歸檔」按鈕(top + 所有 frame 都找不到)")
        return False

    # 等附件歸檔分頁開出來
    new_handle = None
    deadline = time.time() + open_timeout
    while time.time() < deadline:
        try:
            now = [h for h in driver.window_handles if h not in before]
        except Exception:
            now = []
        for h in now:
            try:
                driver.switch_to.window(h)
                url = driver.current_url or ""
            except Exception:
                continue
            if any(mark in url for mark in _ATTACHMENT_ARCHIVE_URL_MARKS):
                new_handle = h
                print(f"      OK:附件歸檔分頁已開啟 URL={url[:90]}")
                break
            # 分頁剛開可能還在 about:blank,留著下一輪再看
            new_handle = new_handle or None
        if new_handle:
            break
        time.sleep(0.5)

    if new_handle is None:
        print(f"[ERROR] {open_timeout}s 內沒有偵測到附件歸檔分頁")
        try:
            driver.switch_to.window(main_handle)
        except Exception:
            pass
        return False

    # 該頁不需任何輸入,直接關掉(頁尾:「確認附件歸檔資料無誤後,即可逕行關閉視窗」)
    try:
        driver.switch_to.window(new_handle)
        driver.close()
        print("      OK:已關閉附件歸檔分頁")
    except Exception as e:
        print(f"[ERROR] 關閉附件歸檔分頁失敗:{type(e).__name__}: {e}")
        return False

    try:
        driver.switch_to.window(main_handle)
    except Exception as e:
        print(f"[ERROR] 切回存查表單分頁失敗:{type(e).__name__}: {e}")
        return False

    # 切回存查表單所在 frame(switch_to.window 已把 frame focus 重置掉)
    if not _switch_to_frame_with_xpath(
            driver, "//*[@value='確定存檔']", "存查表單(回到附件歸檔前的畫面)"):
        print("[ERROR] 關閉附件歸檔分頁後切不回存查表單 frame")
        return False

    print("      OK:已回到存查表單,繼續填檔號")
    return True


def _click_confirm_save_button(driver, timeout=10):
    """點存查表單上方的「確定存檔」按鈕。

    **重要**:此按鈕送出表單、把公文真正存查歸檔,無 admin 介入無法復原。
    呼叫端必須先 verify 必填欄位齊備、確認 doc_no 正確,再呼叫本函式。

    成功 → True;失敗 → False。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        for xp in _CONFIRM_SAVE_BUTTON_XPATHS:
            try:
                els = driver.find_elements(By.XPATH, xp)
            except Exception:
                continue
            for el in els:
                try:
                    if not el.is_displayed():
                        continue
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'}); "
                        "arguments[0].click();", el)
                    print(f"      OK:點到「確定存檔」按鈕(XPath: {xp})")
                    return True
                except Exception:
                    continue
        time.sleep(0.5)
    print("[ERROR] 找不到「確定存檔」按鈕(全部 XPath 都失敗)")
    return False


# 一次讀回三必填欄位的 JS
_READ_REQUIRED_FIELDS_JS = _LABEL_LOOKUP_HELPERS_JS + r"""
function getArchiveCategoryValue() {
    // 找 value '0115' input、回它「下一個」input 的 value
    var inputs = document.querySelectorAll(
        'input[type=text], input[type=""], input:not([type])');
    for (var i = 0; i < inputs.length; i++) {
        if ((inputs[i].value || '').trim() !== '0115') continue;
        var parent = inputs[i].parentElement;
        if (parent) {
            var sib = parent.querySelectorAll(
                'input[type=text], input[type=""], input:not([type])');
            for (var j = 0; j < sib.length - 1; j++) {
                if (sib[j] === inputs[i]) {
                    return (sib[j+1].value || '').trim();
                }
            }
        }
        if (i + 1 < inputs.length) return (inputs[i+1].value || '').trim();
        return '';
    }
    return '';
}
var arch = getArchiveCategoryValue();
var caseSel = nearestControl(findLabelLeafByText('案次號'), 'select');
var caseVal = caseSel ? (caseSel.value || '').trim() : '';
var caseText = caseSel && caseSel.selectedIndex >= 0
    ? (caseSel.options[caseSel.selectedIndex].text || '').trim() : '';
var retInput = nearestControl(findLabelLeafByText('保存年限'), 'input');
var retVal = retInput ? (retInput.value || '').trim() : '';
return {arch: arch, caseVal: caseVal, caseText: caseText, retention: retVal};
"""


def _verify_required_fields_filled(driver, expected_category, timeout=5):
    """確認必填欄位齊備:檔號(第二格)= expected_category、案次號已選非 placeholder
    option。任一未齊備 → return False。

    保存年限由系統依案次號自動填入,不在驗證範圍(讀出來只給 log 看)。

    遍歷 top + iframe,任一 frame 都符合就 True。printf 印 diagnostic 值
    讓 log 可看到實際讀到啥。
    """
    deadline = time.time() + timeout
    last_snapshot = None
    while time.time() < deadline:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        frames = [None]
        try:
            frames += driver.find_elements(By.XPATH, "//iframe | //frame")
        except Exception:
            pass
        for ifr in frames:
            try:
                if ifr is not None:
                    driver.switch_to.default_content()
                    driver.switch_to.frame(ifr)
                r = driver.execute_script(_READ_REQUIRED_FIELDS_JS)
            except Exception:
                continue
            if not r:
                continue
            arch = r.get('arch', '')
            case_text = r.get('caseText', '')
            ret = r.get('retention', '')
            last_snapshot = r
            # 案次號:顯示文字不能是「請選擇」placeholder、必須有其他文字
            # (不依賴 select.value — 部分系統 option 未設 value 屬性時 value 可能空)
            case_ok = bool(case_text) and case_text != '請選擇'
            if arch == expected_category and case_ok:
                # 保存年限 不在驗證範圍,只印出來供 log 參考
                print(f"      OK:必填欄位齊備 — 檔號={arch}, 案次號={case_text!r}"
                      f"(保存年限={ret!r},僅供參考、不驗證)")
                return True
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        time.sleep(0.3)
    print(f"[ERROR] 必填欄位未齊備,最後讀到:{last_snapshot!r}")
    print(f"        期望:檔號={expected_category!r}、案次號 != '請選擇'")
    return False


# pinCode input XPath 候選(KdApp localhost:16888/doPostMsg popup)
_PINCODE_INPUT_XPATHS = [
    "//input[@id='pinCode']",
    "//input[@name='pinCode']",
    "//input[contains(@placeholder, 'pinCode')]",
    "//input[contains(@placeholder, 'PIN')]",
    "//input[@type='password']",
    "//input[@type='text']",  # fallback
]

# pinCode popup 內「確定」按鈕 XPath 候選
_PINCODE_CONFIRM_XPATHS = [
    "//button[normalize-space()='確定']",
    "//input[@value='確定']",
    "//*[normalize-space()='確定' and (self::button or @role='button')]",
    "//a[normalize-space()='確定']",
    "//*[@value='確定']",
]


def _fill_pincode_robust(driver, pincode_input, pin):
    """多策略填 PIN — Chrome popup 剛開時 send_keys 常因 input 還沒 interactable
    而拋 InvalidElementStateException;改用多策略提升成功率。

    策略順序(任一成功立即回 True):
    1. JS focus → Selenium clear + send_keys
    2. Selenium click → clear + send_keys
    3. 純 JS:focus → native setter → dispatch input/change(繞 framework value tracker)

    每策略後讀回 el.value 比對,值符合才視為成功。全部失敗 → False。
    """
    # Strategy 1: JS focus + Selenium send_keys
    try:
        driver.execute_script("arguments[0].focus();", pincode_input)
        time.sleep(0.2)
        pincode_input.clear()
        pincode_input.send_keys(pin)
        v = driver.execute_script("return arguments[0].value;", pincode_input) or ''
        if v == pin:
            print("      OK:已填入 PIN(策略: JS focus + send_keys)")
            return True
    except Exception as e:
        print(f"      [WARN] JS focus + send_keys 失敗:{type(e).__name__}: {str(e)[:120]}")

    # Strategy 2: click + send_keys
    try:
        pincode_input.click()
        time.sleep(0.2)
        pincode_input.clear()
        pincode_input.send_keys(pin)
        v = driver.execute_script("return arguments[0].value;", pincode_input) or ''
        if v == pin:
            print("      OK:已填入 PIN(策略: click + send_keys)")
            return True
    except Exception as e:
        print(f"      [WARN] click + send_keys 失敗:{type(e).__name__}: {str(e)[:120]}")

    # Strategy 3: 純 JS native setter(避開 Selenium element interactability 檢查)
    try:
        ok = driver.execute_script("""
            var el = arguments[0];
            var v = arguments[1];
            el.focus();
            var desc = Object.getOwnPropertyDescriptor(
                window.HTMLInputElement.prototype, 'value');
            if (desc && desc.set) {
                desc.set.call(el, v);
            } else {
                el.value = v;
            }
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return el.value === v;
        """, pincode_input, pin)
        if ok:
            print("      OK:已填入 PIN(策略: JS native setter)")
            return True
    except Exception as e:
        print(f"      [WARN] JS native setter 失敗:{type(e).__name__}: {str(e)[:120]}")

    return False


# KdApp pinCode popup「簽章已自動完成」的判定(2026-09-23 實機 dump):
# KdApp 勾過「記住 PIN」(#remeber)後,popup 會自動帶入 PIN 直接簽章,**不顯示輸入框**
# (#pinCode 有值但 offsetParent=null、#signButton 也隱藏),進度文字一路跑到
# 「…公文文號：MWAAxxxx更新SI檔完成」就停在那裡,視窗**不會自動關**。
# 舊邏輯只找「可見的」pinCode input → 15s 後報「找不到 pinCode input」,但存查其實已成功
# (待結案清單當場消失、公文已歸檔)—— 是誤報。這裡把「完成態」認出來並主動關掉視窗。
#
# 2026-10-07 回歸(MWAA1156009939 連失 28 輪):記住 PIN 模式下 popup **一開始**就是
# 「#pinCode 有值、輸入框/確定鈕隱藏」,但 body 還停在「執行中請勿關閉此視窗 … 已取得憑證卡號
# / 取得pincode資料」= 簽章**進行中**。先前把這個狀態也算完成態、立刻關窗 → 簽章被中斷、
# 公文留在待結案。所以「完成」只認結尾詞;「隱藏+已填」只是 signing(進行中),要繼續等。
_PINCODE_DONE_JS = r"""
var body = (document.body && document.body.innerText) || '';
var pin = document.getElementById('pinCode');
var btn = document.getElementById('signButton');
var pinVisible = !!pin && pin.offsetParent !== null;
var pinHidden = !!pin && pin.offsetParent === null;
var pinFilled = !!pin && ((pin.value || '').length > 0);
var btnHidden = !btn || btn.offsetParent === null;
var failed = /失敗|錯誤|不正確|鎖卡|取消/.test(body);
// 只認「結尾詞」:popup 一開始就會印「初始化完成」,若只比對「完成」,等輸入 PIN 的畫面
// 也會被誤判成完成而關掉 → 存查真的失敗。輸入框還可見時一律不算完成。
var finished = /更新SI檔完成|簽章完成|存查完成|歸檔完成/.test(body);
var done = !failed && !pinVisible && finished;
var signing = !failed && !pinVisible && !finished && pinHidden && pinFilled && btnHidden;
var why = failed ? 'body 含失敗/錯誤字樣'
        : pinVisible ? '輸入框仍可見(等使用者/程式輸入 PIN)'
        : finished ? 'body 含「更新SI檔完成/簽章完成」'
        : signing ? '自動簽章進行中(記住 PIN:pinCode 已填且輸入框/確定鈕皆隱藏,尚無完成詞)'
        : '尚未完成';
return {done: done, signing: signing, failed: failed, why: why, tail: body.slice(-80)};
"""


def _pincode_popup_state(driver):
    """讀目前 focus 的 pinCode popup 狀態。回 (state, why),state ∈
    'done'(簽章完成)/ 'signing'(記住 PIN 自動簽章進行中,**不可關窗**)/
    'failed'(body 出現失敗/錯誤/鎖卡/取消)/ 'pending'(其他)。
    任何例外(popup 正在跳轉、DOM 未就緒)一律回 ('pending', ...),交給呼叫端繼續等。"""
    try:
        r = driver.execute_script(_PINCODE_DONE_JS) or {}
    except Exception as e:
        return "pending", f"execute_script 例外:{type(e).__name__}"
    tail = (r.get("tail") or "").strip()[-60:]
    if r.get("done"):
        return "done", f"{r.get('why')};結尾文字:{tail!r}"
    if r.get("failed"):
        return "failed", f"{r.get('why')};結尾文字:{tail!r}"
    if r.get("signing"):
        return "signing", f"{r.get('why')};結尾文字:{tail!r}"
    return "pending", r.get("why") or "尚未完成"


def _wait_pincode_popup_finish(driver, new_handle, original_handle, timeout, label,
                               timeout_result=True):
    """等 pinCode popup 自己關掉、或畫面跑到完成態(再由程式關掉)。
    回 True = popup 已不在/已關;timeout 內既沒關也沒完成 → 回 timeout_result
    (預設 True「可能仍處理中」,維持按確定後的舊語意:陳會路徑把 False 當「公文未送出」,
    簽章只是慢不能誤報);popup 一律保留,不替使用者關。
    進行中(signing)只會繼續等 — 關窗會中斷簽章(2026-10-07 實證)。"""
    deadline = time.time() + timeout
    last_why = ""
    while time.time() < deadline:
        try:
            current_handles = driver.window_handles
        except Exception:
            # driver 暫時性錯誤(popup 跳轉中)不等於視窗已關,下一輪再看
            time.sleep(0.3)
            continue
        if new_handle not in current_handles:
            print(f"      OK:pinCode 視窗已自行關閉(系統完成簽章){label}")
            try:
                driver.switch_to.window(original_handle)
            except Exception as e:
                print(f"      [WARN] 切回主 window 失敗:{type(e).__name__}: {e}")
            return True
        state, why = _pincode_popup_state(driver)
        if state == "done":
            print(f"      OK:pinCode 視窗顯示簽章完成但未自動關閉:{why}")
            print("      → 主動關閉 pinCode 視窗、切回主 window")
            _close_pincode_popup(driver, new_handle, original_handle)
            return True
        # state=='failed' 只記錄、不提早退出:failed regex 掃整個 body,popup 的「取消」鈕
        # 等字樣也會命中;真失敗的話視窗不會關,等到 timeout 由下方 WARN 帶出最後狀態。
        if why != last_why:
            print(f"      … pinCode 視窗狀態:{state}({why})")
            last_why = why
        time.sleep(0.3)
    print(f"      [WARN] pinCode 視窗 {timeout}s 內沒關閉也沒出現完成詞(最後狀態:{last_why}),"
          "可能仍處理中;不替使用者關窗、保留供檢查")
    try:
        driver.switch_to.window(original_handle)
    except Exception:
        pass
    return timeout_result


def _close_pincode_popup(driver, new_handle, original_handle):
    """主動關掉 pinCode popup 並切回主分頁。回 True 表示已關(或早已不在)。"""
    try:
        if new_handle in driver.window_handles:
            driver.switch_to.window(new_handle)
            driver.close()
    except Exception as e:
        print(f"      [WARN] 關閉 pinCode 視窗失敗:{type(e).__name__}: {e}")
    try:
        driver.switch_to.window(original_handle)
        return True
    except Exception as e:
        print(f"      [WARN] 切回主 window 失敗:{type(e).__name__}: {e}")
        return False


def _handle_pincode_popup(driver, popup_timeout=15, close_timeout=20, sign_timeout=60):
    """處理「確定存檔」後跳出的 pinCode 視窗(URL: localhost:16888/doPostMsg)。

    流程(全自動,任一步失敗就停):
    1. 等新 window 出現(popup_timeout 秒),switch 過去
    2. 讀 PIN from env.env(失敗 → 停)
    3. 找 pinCode input(失敗 → 停)
       — 若 popup 是「記住 PIN 自動簽章進行中」(無可見輸入框),改成等它自己跑完
         (sign_timeout 秒;期間**絕不關窗**,關了簽章會中斷)
    4. _fill_pincode_robust 多策略填入 PIN(全部失敗 → 停)
    5. 點「確定」(失敗 → 停)
    6. 等 popup 關閉(close_timeout)

    回 True 表示 popup 已關閉(系統完成簽章);任一步失敗 → False,
    popup 保留供使用者手動完成,但主流程結束、不會走後續寫存查標記。
    """
    from taipeion_login_selenium import _read_pin

    try:
        original_handle = driver.current_window_handle
        original_handles = set(driver.window_handles)
    except Exception as e:
        print(f"[ERROR] 讀 window_handles 失敗:{type(e).__name__}: {e}")
        return False

    # Fast-path:先掃既有 window,若已有 localhost:16888 的 popup 直接接手。
    # (4-2 陳會場景:陳會點下去後 popup 可能在本函式被呼叫前就開了;
    #  4-結案存查場景:popup 通常是本函式內等的「新 window」,fast-path 不會命中。)
    new_handle = None
    for h in list(original_handles):
        try:
            driver.switch_to.window(h)
            if "16888" in (driver.current_url or ""):
                new_handle = h
                print(f"      OK:接手既有 pinCode 對話框 url={driver.current_url}")
                break
        except Exception:
            continue
    if not new_handle:
        # 切回原 window 後再等新 popup,避免 next loop 在錯誤 handle 上跑
        try:
            driver.switch_to.window(original_handle)
        except Exception:
            pass
        # 等新 window 出現
        deadline = time.time() + popup_timeout
        while time.time() < deadline:
            try:
                handles = driver.window_handles
            except Exception:
                time.sleep(0.3)
                continue
            diff = set(handles) - original_handles
            if diff:
                new_handle = next(iter(diff))
                break
            time.sleep(0.3)
    if not new_handle:
        print(f"[ERROR] {popup_timeout}s 內沒有偵測到 pinCode 視窗")
        return False

    try:
        driver.switch_to.window(new_handle)
        time.sleep(0.5)
        cur_url = driver.current_url
        print(f"      OK:切到 pinCode 視窗 URL={cur_url}")
    except Exception as e:
        print(f"[ERROR] 切到 pinCode 視窗失敗:{type(e).__name__}: {e}")
        return False

    if "16888" not in cur_url:
        print(f"      [WARN] 視窗 URL 不像 pinCode popup,繼續嘗試:{cur_url}")

    pin = _read_pin()
    if not pin:
        print("[ERROR] 讀不到 PIN(env.env 不存在/無 pin=),popup 保留供手動處理。")
        try:
            driver.switch_to.window(original_handle)
        except Exception:
            pass
        return False

    # 找 pinCode input — timeout 拉長到 15s,popup 從 about:blank 切到實際 form
    # 可能要幾秒,DOM ready 的時機難精準預測
    pincode_input = None
    start = time.time()
    input_deadline = start + 15
    signing_seen = False
    last_why = ""
    while time.time() < input_deadline and not pincode_input:
        # popup 自己關掉(KdApp 簽完自動關)→ 成功;切回主 window 失敗只警告,不可吞掉後
        # 繼續對已不存在的 handle 查狀態空等到 timeout
        try:
            popup_gone = new_handle not in driver.window_handles
        except Exception:
            popup_gone = False
        if popup_gone:
            print("      OK:pinCode 視窗已自行關閉(系統完成簽章)")
            try:
                driver.switch_to.window(original_handle)
            except Exception as e:
                print(f"      [WARN] 切回主 window 失敗:{type(e).__name__}: {e}")
            return True
        # 先看是不是「KdApp 記住 PIN → 已自動簽章完成」的完成態:那種畫面沒有可見輸入框,
        # 繼續找 input 只會等到 timeout 然後誤報失敗(2026-09-23 MWAA1156009472)。
        # 「進行中」(signing)也沒有可見輸入框 → 把等待拉長到 sign_timeout 讓它自己跑完;
        # **不可關窗**(2026-10-07 在此關窗導致簽章中斷、公文留在待結案連失 28 輪)。
        # 期間仍持續找可見輸入框:若 KdApp 拒絕記住的 PIN、改要求重輸,下面照常接手填。
        state, why = _pincode_popup_state(driver)
        if state == "done":
            print(f"      OK:pinCode 視窗顯示簽章已自動完成(記住 PIN 模式):{why}")
            print("      → 主動關閉 pinCode 視窗、切回主 window")
            _close_pincode_popup(driver, new_handle, original_handle)
            return True
        if state == "signing" and not signing_seen:
            signing_seen = True
            input_deadline = start + sign_timeout
            print(f"      OK:pinCode 視窗為記住 PIN 自動簽章進行中:{why}")
            print(f"      → 不填 PIN、不關窗,等它自己完成(最多 {sign_timeout}s)...")
        if why != last_why:
            if state != "signing":
                print(f"      … pinCode 視窗狀態:{state}({why})")
            last_why = why
        for xp in _PINCODE_INPUT_XPATHS:
            try:
                els = driver.find_elements(By.XPATH, xp)
            except Exception:
                continue
            for el in els:
                try:
                    if el.is_displayed():
                        pincode_input = el
                        print(f"      OK:找到 pinCode input(XPath: {xp})")
                        break
                except Exception:
                    continue
            if pincode_input:
                break
        if not pincode_input:
            time.sleep(0.3)

    if not pincode_input:
        if signing_seen:
            print(f"[ERROR] 記住 PIN 自動簽章 {sign_timeout}s 內沒完成也沒關窗(最後狀態:{last_why}),"
                  "popup 保留供檢查,不替使用者關窗。")
        else:
            print(f"[ERROR] 找不到 pinCode input(最後狀態:{last_why}),popup 保留供手動處理。")
        try:
            driver.switch_to.window(original_handle)
        except Exception:
            pass
        return False

    if not _fill_pincode_robust(driver, pincode_input, pin):
        print("[ERROR] 所有自動填 PIN 策略都失敗,停止流程。popup 保留,請手動完成。")
        try:
            driver.switch_to.window(original_handle)
        except Exception:
            pass
        return False

    # 點「確定」
    clicked = False
    for xp in _PINCODE_CONFIRM_XPATHS:
        try:
            els = driver.find_elements(By.XPATH, xp)
        except Exception:
            continue
        for el in els:
            try:
                if not el.is_displayed():
                    continue
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center'}); "
                    "arguments[0].click();", el)
                print(f"      OK:點到 pinCode「確定」(XPath: {xp})")
                clicked = True
                break
            except Exception:
                continue
        if clicked:
            break
    if not clicked:
        print("[ERROR] 找不到 pinCode 視窗「確定」按鈕,popup 保留供手動處理。")
        try:
            driver.switch_to.window(original_handle)
        except Exception:
            pass
        return False

    # 等 popup 關閉(或畫面跑到「…更新SI檔完成」再由程式關掉);沒關也沒完成 → False
    return _wait_pincode_popup_finish(driver, new_handle, original_handle,
                                      close_timeout, "(按確定後)")


# 找 doc_no 在可見 <tr>(待結案清單的列)的 JS — 比通用 _FIND_KEYWORD_JS 更精確:
# 通用版會掃 innerText + 所有 input.value + 所有 attribute,即使 doc_no 已從清單
# 消失,仍可能誤命中(系統殘留的 hidden form field、attribute、system message 等),
# 導致 verify 誤判失敗。
# 本 JS 只看「可見 <tr>」是否含 doc_no — 與使用者視覺感知一致(看不到 row 就算成功)。
#
# 2026-10-07 回歸:點「確定存檔」後畫面是**存查表單**(清單根本沒顯示),「可見列找不到
# doc_no」恆真 → 簽章其實被中斷、公文還在待結案,verify 卻連報 30 輪成功。所以要回報
# 「這個 document 是表單還是清單」:看得到「確定存檔」鈕 = 還在表單(state='form');
# 看得到「公文文號」表頭 = 清單(state='listing',附 found);都沒有 = 'none'。
_FIND_DOC_IN_VISIBLE_ROW_JS = r"""
var docNo = arguments[0];
function visible(el) { return !!el && el.offsetParent !== null; }
// 「確定存檔」鈕:與 _CONFIRM_SAVE_BUTTON_XPATHS 同範圍(input value / button / a / role=button)
var btns = document.querySelectorAll('input, button, a, [role="button"]');
for (var k = 0; k < btns.length; k++) {
    var b = btns[k];
    var label = ((b.value || '') + ' ' + (b.textContent || '')).replace(/\s+/g, '');
    if (label.indexOf('確定存檔') !== -1 && visible(b)) {
        return {state: 'form', found: false};
    }
}
// 清單表頭 = <th> 含「公文文號」(與 _check_doc_row_checkbox 的 sentinel 一致;存查表單的
// 「公文文號」是 label 不是 th,不會誤判成清單)
var hasHeader = false;
var ths = document.querySelectorAll('th');
for (var j = 0; j < ths.length; j++) {
    if (visible(ths[j]) && (ths[j].textContent || '').indexOf('公文文號') !== -1) { hasHeader = true; break; }
}
var found = false;
var trs = document.querySelectorAll('tr');
for (var i = 0; i < trs.length; i++) {
    var tr = trs[i];
    if (tr.offsetParent === null) continue;  // 不可見跳過
    if ((tr.textContent || '').indexOf(docNo) !== -1) { found = true; break; }
}
return {state: hasHeader ? 'listing' : 'none', found: found};
"""


def _scan_archive_listing_state(driver, doc_no):
    """在 top + 每個 iframe 跑 _FIND_DOC_IN_VISIBLE_ROW_JS,彙整回 (state, found):
    state='form' 只要任一 document 還顯示存查表單;否則 'listing'(有清單表頭)/'none'。
    found=任一可見列含 doc_no。結束時 focus 回 default_content。"""
    results = []

    def _run():
        try:
            r = driver.execute_script(_FIND_DOC_IN_VISIBLE_ROW_JS, doc_no)
            if isinstance(r, dict):
                results.append(r)
        except Exception:
            pass

    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    _run()
    try:
        iframes = driver.find_elements(By.XPATH, "//iframe | //frame")
    except Exception:
        iframes = []
    for ifr in iframes:
        try:
            driver.switch_to.default_content()
            driver.switch_to.frame(ifr)
        except Exception:
            continue
        _run()
    try:
        driver.switch_to.default_content()
    except Exception:
        pass
    states = {r.get("state") for r in results}
    found = any(r.get("found") for r in results)
    state = "form" if "form" in states else ("listing" if "listing" in states else "none")
    return state, found


def _verify_archive_success_by_listing(driver, doc_no, timeout=20, count_before=None):
    """確認公文真的離開「待結案」→ 存查成功。兩種成功證據(任一即可):
    1. sidebar「待結案(N)」比 count_before 小(簽章完成後系統會刷新;最可靠)
    2. 畫面已回到待結案**清單**(有「公文文號」表頭、沒有「確定存檔」鈕)且可見列無 doc_no

    畫面還停在存查表單(看得到「確定存檔」)= 簽章沒完成,**不算成功**(2026-10-07 之前
    把「清單上找不到」當成功,其實是清單沒顯示,連報 30 輪誤成功)。

    先看畫面:只要還看得到「確定存檔」就直接判「未成功」,sidebar 數字再怎麼變都不算
    (count_before 是本輪開頭讀的,可能含上一輪尚未刷新的舊值,不能單獨當證據)。

    每 1s 檢查一次;timeout 內都不符 → 印 WARN 回 False。
    """
    import document_system as _ds

    deadline = time.time() + timeout
    last_desc = ""
    while time.time() < deadline:
        state, found = _scan_archive_listing_state(driver, doc_no)
        count_now = -1
        # 表單還在、或清單上還看得到 doc_no → 這一輪一律不算成功(sidebar 數字不作數)
        if state != "form" and not found and count_before is not None and count_before >= 0:
            try:
                count_now = _ds._get_sidebar_paren_count(driver, "待結案", timeout=1)
            except Exception:
                count_now = -1
            if 0 <= count_now < count_before:
                print(f"      OK:畫面已離開存查表單且 sidebar 待結案 {count_before} → {count_now},"
                      f"公文「{doc_no}」存查成功")
                return True
        if state == "listing" and not found:
            print(f"      OK:畫面已回到待結案清單且可見列無「{doc_no}」,存查成功")
            return True
        desc = (f"畫面={state}, 列含doc_no={found}, sidebar待結案={count_now}"
                f"(送出前={count_before})")
        if desc != last_desc:
            print(f"      … 尚未確認成功:{desc}")
            last_desc = desc
        time.sleep(1)
    print(f"      [WARN] {timeout}s 內無法確認「{doc_no}」離開待結案(最後:{last_desc}),"
          "存查可能未成功")
    return False


# 公文主檔名 regex — 同 summarize_doc._MAIN_DOC_PATTERN(数字_数字[A-Z]?)
_MAIN_DOC_BASENAME_RE = re.compile(r'^(\d+_\d+[A-Z]?)')


def _find_main_doc_basename(closure_dir):
    """從 closure_dir 找公文主檔名(spec:数字_数字[A-Z]?,如 28708231_1150050003)。

    優先順序:
    1. *內容.txt(命名為「公文主檔名內容.txt」)→ 去掉「內容.txt」後綴
    2. 主檔 PDF (`數字_數字[A-Z]?.pdf`)→ 去掉「.pdf」後綴

    沒找到回 None。
    """
    # 先看 *內容.txt
    for p in sorted(glob.glob(os.path.join(closure_dir, "*內容.txt"))):
        m = _MAIN_DOC_BASENAME_RE.match(os.path.basename(p))
        if m:
            return m.group(1)
    # fallback: 主檔 PDF
    for p in sorted(glob.glob(os.path.join(closure_dir, "*.pdf"))):
        name = os.path.basename(p)
        m = re.match(r'^(\d+_\d+[A-Z]?)\.pdf$', name)
        if m:
            return m.group(1)
    return None


def _write_archive_marker(closure_dir):
    """在 closure_dir 寫存查完成標記檔 `<公文主檔名>已存查.txt`。

    內容為 ISO 8601 日期時間 + `_存查`(如 `2026-05-30T14:23:45_存查`),
    讓人類與 grep 都能識別「這份公文何時完成存查」。檔名不含日期 —
    一個公文只會存查一次,固定後綴「已存查」即可。

    成功 → 回檔案路徑;找不到主檔名/寫檔失敗 → None。
    """
    if not os.path.isdir(closure_dir):
        print(f"      [ERROR] closure 目錄不存在:{closure_dir}")
        return None
    main_basename = _find_main_doc_basename(closure_dir)
    if not main_basename:
        print(f"      [ERROR] {closure_dir} 內找不到公文主檔(*內容.txt 或 數字_數字[A-Z]?.pdf)")
        return None

    iso_str = datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    fname = f"{main_basename}已存查.txt"
    out_path = os.path.join(closure_dir, fname)
    content = f"{iso_str}_存查"
    try:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"      OK:已寫存查標記檔 {fname}(內容: {content!r})")
        return out_path
    except OSError as e:
        print(f"      [ERROR] 寫標記檔失敗:{type(e).__name__}: {e}")
        return None


def _close_doc_viewer_window(driver):
    """關閉當前 focus 的公文閱覽器分頁,切回主(待結案清單)分頁。

    流程:
    1. 讀 window_handles;只剩 1 個就跳過(避免關掉唯一 window 把 driver 弄掛)
    2. 記下 current handle、切回去用的 other handle
    3. driver.close() 關當前 window
    4. switch_to.window(other) 切回主分頁

    成功 → True;失敗(讀 handles 例外 / 找不到其他 window / close 例外)→ False。
    """
    try:
        handles = driver.window_handles
    except Exception as e:
        print(f"      x  讀 window_handles 失敗:{type(e).__name__}: {e}")
        return False

    if len(handles) <= 1:
        print("      [INFO] 只剩 1 個 window,不關閉(避免 driver session 失效)")
        return True

    try:
        current = driver.current_window_handle
        other = next((h for h in handles if h != current), None)
        if other is None:
            print("      [WARN] 找不到其他 window,不關閉")
            return False
        driver.close()
        driver.switch_to.window(other)
        print("      OK:已關閉公文閱覽器分頁,切回主分頁")
        return True
    except Exception as e:
        print(f"      x  關閉分頁失敗:{type(e).__name__}: {e}")
        return False


def _force_rmtree(path, attempts=3):
    """Windows-robust 版 shutil.rmtree。

    為何需要:KdApp 匯出的 zip 解壓後,內層「來文」殼層目錄常帶 **read-only**
    屬性。Windows 上 shutil.rmtree 砍 read-only 目錄/檔會拋 PermissionError
    (WinError 5 存取被拒) — 實測 MWAA1156005762 的承辦中目錄就因此整包刪不掉。

    對策:onexc handler 先清掉 read-only(os.chmod S_IWRITE)再重試該刪除動作;
    被其他程序短暫鎖住(WinError 32)則整體重試 attempts 次。

    成功 → True;重試到上限仍失敗 → 印 x 回 False。
    """
    def _onexc(func, p, exc):
        # rmtree 內某個 unlink/rmdir 失敗時被呼叫:清掉 read-only 再重試該動作。
        try:
            os.chmod(p, stat.S_IWRITE)
        except OSError:
            pass
        func(p)

    last_err = None
    for _ in range(attempts):
        try:
            shutil.rmtree(path, onexc=_onexc)
            print(f"      OK:已刪除承辦中目錄 {path}")
            return True
        except OSError as e:
            last_err = e
            time.sleep(0.5)
    winerr = getattr(last_err, "winerror", None)
    extra = ""
    if winerr == 32:
        extra = "(WinError 32:目錄正被另一程序開著 — 多半是檔案總管仍開在此目錄;" \
                "內容已清空,空殼資料夾待總管釋放 handle / 重開機後即可移除)"
    print(f"      x  刪除承辦中目錄失敗(重試 {attempts} 次):"
          f"{type(last_err).__name__}: {last_err}{extra}")
    return False


def _delete_pending_archive(closure_dir):
    """刪除 document_download/<同公文文號>/ 目錄。

    呼叫時機:結案存查已歸檔到 closure_dir + *總結*.md 已成功複製過去。
    此時承辦中目錄內容已完全在結案目錄,刪除節省空間、避免重複。

    安全前提:呼叫端應先確認 _copy_summary_from_pending 回傳 > 0,代表
    承辦中目錄存在且 *總結*.md 已成功複製;否則不該呼叫本函式(會誤刪
    尚未歸檔的內容)。

    刪除走 _force_rmtree(處理 read-only「來文」殼層,見其 docstring)。
    回 True 表示已刪除/不存在無需刪除;False 表示刪除失敗。
    """
    from pending_doc_handler import DOWNLOAD_DIR as _PENDING_DIR

    doc_no = os.path.basename(os.path.normpath(closure_dir))
    src_dir = os.path.join(_PENDING_DIR, doc_no)
    if not os.path.isdir(src_dir):
        print(f"      [INFO] 承辦中目錄 {src_dir} 不存在,無需刪除")
        return True

    # 刪除前先關掉開在此目錄(或其下)的檔案總管視窗,否則 Windows 會以 WinError 32
    # 擋住 os.rmdir(目錄被總管開著)→ 只清空內容、目錄殼層刪不掉(2026-06-17 回報)。
    try:
        from pending_doc_handler import _close_explorer_windows_in
        n = _close_explorer_windows_in(src_dir)
        if n:
            print(f"      關閉 {n} 個開在待刪目錄的檔案總管視窗,等其釋放 handle...")
            time.sleep(0.8)
    except Exception as e:
        print(f"      [WARN] 關閉檔案總管視窗失敗(續行刪除):{type(e).__name__}: {e}")
    return _force_rmtree(src_dir)


# 文號→doSno、清殘留分頁、挑對應閱覽器分頁:與承辦中流程共用同一份實作
# (pending_doc_handler),避免兩邊漂移(2026-10-13 承辦中因逾時警告分頁切錯分頁,
# 修法要同時套到這裡)。
from pending_doc_handler import (  # noqa: E402
    _doc_no_to_sno,
    _close_stale_windows as _close_stale_viewer_windows,
    _find_doc_viewer_window,
)


def _switch_to_doc_viewer_window(driver, expect_doc_no=None, timeout=10):
    """點待結案公文後，新分頁(公文閱覽器)會開啟，把 driver focus 切到該分頁。

    **必須確認切到的是「剛點的那件公文」**:傳入 expect_doc_no 時,只接受 URL 帶
    `doSno=<該文號的數字部分>` 的分頁;找不到就回 False 並印出所有候選分頁 URL,
    **不拿殘留分頁硬幹** —— 那會下載到別件公文的內容,拿去給這件公文結案(2026-09-16
    實機踩過,見 _close_stale_viewer_windows 的說明)。「操作時間逾時警告」分頁一律
    不算閱覽器。

    expect_doc_no=None(或文號抽不出數字)時退回舊行為:切到任一非主(非逾時警告)分頁。

    成功 → driver focus 留在該公文閱覽器分頁，回 True;失敗 → 切回主分頁後回 False。
    """
    try:
        main_handle = driver.current_window_handle
    except Exception as e:
        print(f"[document_closure] 讀 current_window_handle 失敗：{type(e).__name__}: {e}")
        return False

    want_sno = _doc_no_to_sno(expect_doc_no)
    target = _find_doc_viewer_window(driver, main_handle, expect_doc_no, timeout=timeout)
    if target is None:
        return False

    # 公文閱覽器載入 PDF + JS 需要幾秒
    time.sleep(2)
    try:
        print(f"[document_closure] 切到公文閱覽器分頁，URL={driver.current_url}")
        print(f"[document_closure] 標題={driver.title}")
        if want_sno:
            print(f"[document_closure] ✓ 已確認分頁對應公文 {expect_doc_no}(doSno={want_sno})")
    except Exception as e:
        print(f"[document_closure] 讀狀態失敗：{type(e).__name__}: {e}")
    return True


# 在當前 frame 內搜尋 keyword 的 JS:innerText 只看純文字節點,看不到 <input>
# 與 <textarea> 的 value(實測「如擬」是核決區的 input value,innerText 抓不到)。
# 補:also check element.value、value attr、title/placeholder/aria-label 屬性。
# 命中時連帶回傳命中來源(供 diagnostic),沒命中回 false。
_FIND_KEYWORD_JS = """
var kw = arguments[0];
if (document.body && document.body.innerText.indexOf(kw) !== -1) {
    return 'innerText';
}
// <input> / <textarea> 的 value(form field 內顯示的文字)
var fields = document.querySelectorAll('input, textarea, select');
for (var i = 0; i < fields.length; i++) {
    var v = fields[i].value || '';
    if (v.indexOf(kw) !== -1) return 'input.value';
}
// 屬性兜底:title / placeholder / aria-label / value attribute(有些 UI
// 把可見文字塞屬性)
var attrs = ['title', 'placeholder', 'aria-label', 'value', 'data-value'];
var all = document.querySelectorAll('*');
for (var i = 0; i < all.length; i++) {
    var el = all[i];
    for (var j = 0; j < attrs.length; j++) {
        var a = el.getAttribute && el.getAttribute(attrs[j]);
        if (a && a.indexOf(kw) !== -1) return 'attr:' + attrs[j];
    }
}
return false;
"""


def _find_keyword_in_current_frame(driver, keyword):
    """在當前 frame 找 keyword(回傳命中來源字串或 None)。"""
    try:
        result = driver.execute_script(_FIND_KEYWORD_JS, keyword)
        return result if result else None
    except Exception:
        return None


def _search_keyword_in_all_frames(driver, keyword, timeout=10):
    """在 top-level + 所有 iframe 內搜尋 keyword(reuse _FIND_KEYWORD_JS,
    會檢 innerText、input/textarea/select.value、title/placeholder/aria-label
    等屬性)。

    每輪 0.5s 一次直到 timeout，讓非同步載入的內容也能命中。命中時印命中來源
    與 frame name,方便將來除錯。

    回 True 表示頁面任一處有 keyword、False 表示 timeout 內都找不到。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        hit = _find_keyword_in_current_frame(driver, keyword)
        if hit:
            print(f"      OK：top-level frame 找到「{keyword}」(來源: {hit})")
            return True
        try:
            iframes = driver.find_elements(By.XPATH, "//iframe | //frame")
        except Exception:
            iframes = []
        for ifr in iframes:
            try:
                name = ifr.get_attribute("name") or ifr.get_attribute("id") or "<unnamed>"
                driver.switch_to.default_content()
                driver.switch_to.frame(ifr)
                hit = _find_keyword_in_current_frame(driver, keyword)
                if hit:
                    print(f"      OK：frame '{name}' 找到「{keyword}」(來源: {hit})")
                    driver.switch_to.default_content()
                    return True
            except Exception:
                continue
        try:
            driver.switch_to.default_content()
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _has_approval_text(driver, keyword=_APPROVAL_KEYWORD, timeout=10):
    """檢查公文閱覽器頁面是否含結案存查判定關鍵字（預設「如擬」）。

    Delegate 到 _search_keyword_in_all_frames(通用搜尋)。本函式只是給「如擬」
    判定一個語義明確的入口。
    """
    return _search_keyword_in_all_frames(driver, keyword, timeout)


def _dump_frames_diagnostic(driver, keyword=_APPROVAL_KEYWORD):
    """『如擬』找不到時，dump 每個 frame 的關鍵狀態：URL、body 前 200 字、
    input/textarea value 前幾個，方便看是哪個 frame 沒進去、或關鍵字實際長啥樣。
    """
    try:
        driver.switch_to.default_content()
    except Exception:
        pass

    def _dump_here(label):
        try:
            info = driver.execute_script("""
                var inputs = document.querySelectorAll('input, textarea, select');
                var values = [];
                for (var i = 0; i < inputs.length && values.length < 8; i++) {
                    var v = (inputs[i].value || '').trim();
                    if (v) values.push(v.substring(0, 60));
                }
                return {
                    url: document.URL || '',
                    title: document.title || '',
                    body: document.body
                        ? document.body.innerText.substring(0, 200) : '',
                    inputs: values,
                };
            """) or {}
            print(f"      [{label}] URL = {(info.get('url') or '')[:120]}")
            print(f"             title = {info.get('title')!r}")
            print(f"             body 前 200 字 = {(info.get('body') or '')!r}")
            for j, v in enumerate(info.get('inputs') or []):
                print(f"             input[{j+1}] value = {v!r}")
        except Exception as e:
            print(f"      [{label}] dump 失敗：{type(e).__name__}: {e}")

    print(f"[document_closure] [diagnostic] 找不到「{keyword}」,dump 各 frame:")
    _dump_here("top")
    try:
        iframes = driver.find_elements(By.XPATH, "//iframe | //frame")
    except Exception:
        iframes = []
    for i, ifr in enumerate(iframes):
        try:
            name = ifr.get_attribute("name") or ifr.get_attribute("id") or f"#{i+1}"
            driver.switch_to.default_content()
            driver.switch_to.frame(ifr)
            _dump_here(name)
        except Exception as e:
            print(f"      [#{i+1}] 進 frame 失敗：{type(e).__name__}: {e}")
    try:
        driver.switch_to.default_content()
    except Exception:
        pass


def process_document_closure(driver, max_iterations=30):
    """迴圈處理「待結案」清單,直到清空或失敗。

    每輪先讀 sidebar「待結案(N)」:
    - N = 0:全部處理完畢,return True(畫面停在待結案清單)
    - N < 0:無法判讀(可能 driver 在錯的頁面),return False
    - N > 0:呼叫 _process_one_pending_closure_doc 處理第一筆沒試過的公文;
            成功則繼續下一輪;**某筆失敗 → 跳窗通知、記下文號、下一輪跳過它繼續**
            (2026-11-30 使用者要求)。清單只剩本次試過的公文 → 結束。
            還沒選到公文就失敗(頁面/清單讀不到)→ 無從跳過,跳窗並停止。
    回 True = 全部成功;有任何一筆失敗回 False。

    max_iterations(預設 30)是 runaway 保險:若 count 因某種理由沒下降,
    達到上限就強制停止,避免無限迴圈。

    給 standalone __main__、main.py FEATURES[2]、document_system.pending_closeout_doc
    delegate 共用同一入口。
    """
    from document_system import _get_sidebar_paren_count

    # 跑流程開頭先清掉上次留下的「空 MW* 殘留目錄」(結案刪承辦中目錄時被檔案總管
    # 鎖住 handle、只清空沒刪殼;此時 explorer 多半已放手,補刪即可)。
    try:
        from pending_doc_handler import _sweep_empty_pending_dirs
        _sweep_empty_pending_dirs()
    except Exception as e:
        print(f"[document_closure] 殘留目錄清理略過：{type(e).__name__}: {e}")

    try:
        main_handle = driver.current_window_handle
    except Exception:
        main_handle = None
    attempted = set()  # 本次執行已試過(失敗或略過)的文號,下一輪不再挑
    failed = []

    for i in range(1, max_iterations + 1):
        count = _get_sidebar_paren_count(driver, "待結案")
        if count == 0:
            print(f"\n[document_closure] ✓ 待結案 = 0,全部處理完畢(共跑了 {i - 1} 輪)")
            return not failed
        if count < 0:
            print("\n[document_closure] [ERROR] 無法判讀待結案數,中止迴圈")
            return False
        print(f"\n[document_closure] ═══ 第 {i} 輪(待結案剩 {count} 筆)═══")
        state = {}
        try:
            ok = _process_one_pending_closure_doc(
                driver, skip_doc_nos=frozenset(attempted), state=state)
        except Exception as e:
            print(f"[document_closure] [ERROR] 第 {i} 輪例外:{type(e).__name__}: {e}")
            ok = False
        if state.get("exhausted"):
            print(f"\n[document_closure] 待結案剩下的 {count} 筆都是本次已試過的 "
                  f"{sorted(attempted)},結束迴圈。")
            return not failed
        doc_no = state.get("doc_no")
        if doc_no:
            attempted.add(doc_no)  # 成功的會離開清單;失敗/略過的留著,下一輪跳過
        if ok:
            continue
        if not doc_no:
            # 還沒選到公文就失敗(讀不到頁面/frame/清單)→ 沒有可跳過的對象,停
            print(f"\n[document_closure] 第 {i} 輪在選公文前就失敗,中止迴圈(剩 {count} 筆)")
            _notify_closure_failure(None, stopped=True)
            return False
        failed.append(doc_no)
        if state.get("after_confirm") and _pincode_window_open(driver, main_handle):
            # 已按「確定存檔」、pinCode 視窗還開著(使用者可能正在手動輸入 PIN)。
            # 繼續下一輪會關掉它、中斷簽章 → 停下讓使用者完成。
            print(f"\n[document_closure] 公文 {doc_no} 存查簽章未完成且 pinCode 視窗仍開著"
                  " → 跳窗通知並停止,不跳下一筆(避免中斷手動 PIN)")
            _notify_closure_failure(doc_no, pin_pending=True)
            return False
        print(f"\n[document_closure] 第 {i} 輪公文 {doc_no} 結案失敗 → 跳窗通知、跳過,繼續下一筆")
        _notify_closure_failure(doc_no)
        _recover_to_main_window(driver, main_handle)
    print(f"\n[document_closure] [WARN] 達到 max_iterations={max_iterations},強制停止")
    return False


def _pincode_window_open(driver, main_handle):
    """是否還有 KdApp pinCode 視窗(localhost:16888)開著。讀不到就保守當作開著。
    focus 最後切回主分頁。"""
    try:
        handles = list(driver.window_handles)
    except Exception:
        return True
    found = False
    for h in handles:
        if h == main_handle:
            continue
        try:
            driver.switch_to.window(h)
            if "localhost:16888" in (driver.current_url or ""):
                found = True
                break
        except Exception:
            continue
    try:
        if main_handle:
            driver.switch_to.window(main_handle)
    except Exception:
        pass
    return found


def _notify_closure_failure(doc_no, stopped=False, pin_pending=False):
    """結案失敗跳提示視窗(2026-11-30 使用者要求:失敗要跳窗,並跳過繼續下一筆)。"""
    if pin_pending:
        msg = (f"待結案公文 {doc_no} 已按「確定存檔」,但簽章未完成,pinCode 視窗仍開著。\n\n"
               "為避免中斷簽章,程式已停止,不繼續下一筆。\n"
               "請在 pinCode 視窗手動完成(或取消),再重跑程式處理其餘待結案。")
    elif stopped:
        msg = ("結案存查在選取公文前就失敗(讀不到待結案清單或頁面異常),\n"
               "無法跳過,已停止處理其餘待結案。\n\n請看 run.log 的 ERROR 訊息。")
    else:
        msg = (f"待結案公文 {doc_no} 結案存查失敗,公文仍留在待結案。\n\n"
               "程式已跳過這筆,繼續處理下一筆。\n"
               f"請手動處理;失敗原因請在 run.log 搜尋 {doc_no}。")
    _popup_notice("結案存查失敗", msg)


def _recover_to_main_window(driver, main_handle):
    """失敗後把 driver 拉回乾淨狀態,讓下一輪能從 sidebar 重新開始:
    關掉可能殘留的 alert、切回主分頁 + default_content。其餘殘留分頁
    (閱覽器/pinCode/附件歸檔)交給下一輪開頭的 _close_stale_viewer_windows 關。"""
    try:
        driver.switch_to.alert.dismiss()
        print("      已關閉殘留的 alert")
    except Exception:
        pass
    try:
        if main_handle:
            driver.switch_to.window(main_handle)
        driver.switch_to.default_content()
    except Exception as e:
        print(f"      [WARN] 失敗後切回主分頁失敗:{type(e).__name__}: {e}")


# 待結案清單:挑「公文文號」欄第一筆不在 skip 名單內的公文,點它的連結。
# 回 {docNo} / {none: true, all: [...]}(全部都在 skip 內)/ {error}。
_CLICK_FIRST_UNSKIPPED_JS = r"""
var skip = arguments[0] || [];
// 文號前可能帶 edoc 加的符號(2026-12-11 實機「?MWAA1156012650」),至多 3 個非英數
// 非中文前綴;txt 一律取 capture group 的乾淨文號(skip 名單與 doSno 比對都用它)。
var pat = /^[^A-Za-z0-9一-鿿]{0,3}([A-Z][A-Z0-9]*\d{4,})$/;
var ths = document.querySelectorAll('th');
for (var i = 0; i < ths.length; i++) {
    if ((ths[i].textContent || '').trim().indexOf('公文文號') === -1) continue;
    var hr = ths[i].parentElement, idx = -1;
    for (var j = 0; j < hr.children.length; j++) {
        if (hr.children[j] === ths[i]) { idx = j; break; }
    }
    var table = ths[i].closest('table');
    if (idx === -1 || !table) continue;
    var rows = table.querySelectorAll('tbody tr'), all = [];
    for (var k = 0; k < rows.length; k++) {
        var cell = rows[k].children[idx];
        if (!cell || cell.tagName !== 'TD') continue;
        // 同 _click_first_document_in_pending:先找子元素中文字符合文號的(cell 可能
        // 另含別的文字),找不到才看整格
        var txt = null, target = cell, kids = cell.querySelectorAll('*');
        for (var m = kids.length - 1; m >= 0; m--) {
            var kt = (kids[m].textContent || kids[m].value || '').trim();
            if (kids[m].offsetParent !== null && pat.test(kt)) {
                txt = pat.exec(kt)[1]; target = kids[m]; break;
            }
        }
        if (txt === null) {
            var ct = (cell.textContent || '').trim();
            if (!pat.test(ct)) continue;
            txt = pat.exec(ct)[1];
        }
        all.push(txt);
        if (skip.indexOf(txt) !== -1) continue;
        target.scrollIntoView({block: 'center'});
        target.click();
        return {docNo: txt};
    }
    return {none: true, all: all};
}
return {error: '找不到「公文文號」表頭'};
"""

_NO_UNSKIPPED_DOC = object()  # sentinel:清單上的公文全在 skip 名單內


def _click_first_unskipped_doc(driver, skip_doc_nos, timeout=5):
    """在待結案清單(driver 已在 dTreeContent frame)點第一筆不在 skip_doc_nos 的公文。
    回文號字串;全部都在 skip 內回 _NO_UNSKIPPED_DOC;找不到表格回 None。"""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = driver.execute_script(_CLICK_FIRST_UNSKIPPED_JS, sorted(skip_doc_nos))
        except Exception as e:
            last = {"error": f"{type(e).__name__}: {e}"}
        if last and last.get("docNo"):
            print(f"      OK：點到待結案下一筆公文「{last['docNo']}」(略過已試過的)")
            return last["docNo"]
        # all 為空 = 資料列還沒載入(表頭先出現),繼續等;不可當成「全部試過」
        if last and last.get("none") and last.get("all"):
            print(f"      清單文號 {last.get('all')} 都是本次已試過的,沒有下一筆")
            return _NO_UNSKIPPED_DOC
        time.sleep(0.3)
    reason = (last or {}).get("error") or f"{timeout}s 內清單沒有任何公文列"
    print(f"      [ERROR] 挑下一筆待結案公文失敗:{reason}")
    return None


def _process_one_pending_closure_doc(driver, skip_doc_nos=frozenset(), state=None):
    """處理「待結案」清單第一筆公文(單筆)。driver 必須已導航到 edoc 公文首頁。

    skip_doc_nos:本次執行已失敗/略過的文號,挑清單中第一筆不在其中的公文。
    state(dict,可省略):回填 state["doc_no"] = 選到的文號;清單只剩 skip 內的
    公文時回填 state["exhausted"] = True(並回 False)。

    流程：
        1. 確認 current_url 在 edoc.gov.taipei
        2. 讀左側 sidebar「待結案(N)」數字
           - > 0：點進待結案清單，切到 dTreeContent frame，執行結案存查
           - = 0：印「無待結案公文，跳過」
           - 判讀失敗 (-1)：印警告，return False
        3. 切回 default_content
    回傳 True 表示流程跑完；False 表示前置檢查失敗。
    """
    from document_system import (
        _get_sidebar_paren_count,
        _click_sidebar_item,
        _switch_to_frame_with_xpath,
        _click_first_document_in_pending,
    )

    print("[document_closure] 開始結案存查流程...")

    try:
        current = driver.current_url
    except Exception as e:
        print(f"[ERROR] 讀 current_url 失敗：{type(e).__name__}: {e}")
        return False

    if "edoc.gov.taipei" not in current:
        print(f"[ERROR] 當前 URL 不在 edoc：{current}")
        return False

    # ── 待結案 ────────────────────────────────────────────────────────────
    print("[document_closure] 讀左側 sidebar「待結案」數...")
    count = _get_sidebar_paren_count(driver, "待結案")
    if count < 0:
        print("[document_closure] 無法判讀待結案數，保守不點，結束。")
        return False
    if count == 0:
        print("[document_closure] 待結案 = 0，無待辦，跳過。")
        return True

    print(f"[document_closure] 待結案 = {count}，點選進入...")
    if not _click_sidebar_item(driver, "待結案"):
        print("[document_closure] 點「待結案」失敗，請手動處理。")
        return False

    time.sleep(0.5)
    try:
        print(f"[document_closure] 待結案頁 URL：{driver.current_url}")
        print(f"[document_closure] 待結案頁標題：{driver.title}")
    except Exception as e:
        print(f"[document_closure] 讀狀態失敗：{type(e).__name__}: {e}")

    # ── 清掉殘留分頁 ──────────────────────────────────────────────────────
    # 必須在切 frame 之前做(switch_to.window 會重置 frame focus)。不清的話,等一下
    # 切「非主分頁」時可能切到上一輪沒關乾淨的別件公文閱覽器,在錯的公文上判定
    # 「如擬」並下載,把別件公文的內容拿來給這件結案(2026-09-16 實機事故)。
    print("[document_closure] 清掉殘留的公文閱覽器/逾時警告分頁...")
    _close_stale_viewer_windows(driver)

    # ── 切到內容 frame ────────────────────────────────────────────────────
    # 待結案清單在 dTreeContent iframe 內，操作前必須切換 frame
    target_xpath = "//th[contains(normalize-space(), '公文文號')]"
    print("[document_closure] 切到 dTreeContent frame...")
    if not _switch_to_frame_with_xpath(driver, target_xpath, "待結案清單表頭"):
        print("[document_closure] 切不到內容 frame，請手動處理。")
        return False

    # ── 點待結案清單第一筆公文、記下文號 ───────────────────────────────
    # 待結案與承辦中共用同一張含「公文文號」欄的表格，重用 document_system 的
    # _click_first_document_in_pending（回傳公文文號字串）。記下文號供後續
    # 選擇「存查檔號」使用。
    if skip_doc_nos:
        # 本次執行已失敗/略過的公文仍留在清單上 → 挑第一筆沒試過的
        print(f"[document_closure] 待結案清單共 {count} 筆，略過本次已試過的 "
              f"{sorted(skip_doc_nos)}，點下一筆...")
        doc_no = _click_first_unskipped_doc(driver, skip_doc_nos)
        if doc_no is _NO_UNSKIPPED_DOC:
            if state is not None:
                state["exhausted"] = True
            driver.switch_to.default_content()
            return False
    else:
        print(f"[document_closure] 待結案清單共 {count} 筆，點選最上方第一筆...")
        doc_no = _click_first_document_in_pending(driver, label="待結案")
    if not doc_no:
        print("[document_closure] 點待結案公文失敗，請手動處理。")
        driver.switch_to.default_content()
        return False
    if state is not None:
        state["doc_no"] = doc_no

    print("=" * 50)
    print(f"[document_closure] ★ 已選定待結案公文文號：{doc_no}")
    print("[document_closure] ★（此文號供後續選擇存查檔號使用）")
    print("=" * 50)

    # 點公文後系統開新分頁(公文閱覽器),切回主文件並切到新分頁
    driver.switch_to.default_content()
    time.sleep(1)
    # 傳入 doc_no —— 只接受 URL doSno 對得上這件公文的分頁,切錯就停(不猜)
    if not _switch_to_doc_viewer_window(driver, expect_doc_no=doc_no):
        print("[document_closure] 切不到公文閱覽器分頁，無法判定核決狀態，結束。")
        return False

    # ── 判定核決區是否有「如擬」 ───────────────────────────────────────
    print(f"[document_closure] 判定核決區是否有「{_APPROVAL_KEYWORD}」...")
    if not _has_approval_text(driver, timeout=10):
        print(f"[document_closure] 核決區未見「{_APPROVAL_KEYWORD}」，"
              "保守不下載(可能還在簽核或意見有異)。dump frame 內容供除錯:")
        _dump_frames_diagnostic(driver)
        print("[document_closure] 關閉公文閱覽器分頁...")
        _close_doc_viewer_window(driver)
        return True

    print(f"[document_closure] ✓ 核決區有「{_APPROVAL_KEYWORD}」，"
          f"進行結案存查下載到 {CLOSURE_DOWNLOAD_DIR}...")

    # ── 下載到 document_download_closure/ ───────────────────────────────
    # 重用 pending_doc_handler._download_and_extract,只是 download_dir 換成
    # CLOSURE_DOWNLOAD_DIR、不跑 summarize(已核可的公文不需 LLM 摘要)。
    from pending_doc_handler import _download_and_extract
    ok, extract_dir = _download_and_extract(
        driver, download_dir=CLOSURE_DOWNLOAD_DIR, summarize=False)
    if not ok:
        print("[document_closure] 結案存查下載/解壓縮失敗。")
        return False
    if extract_dir:
        print(f"[document_closure] ✓ 結案存查下載完成，解壓到 {extract_dir}")
        # 把承辦中流程已產生的 meta 檔(*總結*.md + *內容.txt)一起歸檔到結案目錄
        print("[document_closure] 從承辦中目錄複製 *總結*.md + *內容.txt 到結案目錄...")
        copied = _copy_meta_files_from_pending(extract_dir)
        # 已歸檔完成 → 刪除承辦中重複目錄。
        # 條件:copied > 0 才刪 — 沒任何 meta 檔可複製代表承辦中流程沒走完
        # (或 LLM 不可用未產 meta 檔),保留承辦中目錄供事後檢查比較安全。
        if copied > 0:
            print(f"[document_closure] 已歸檔 {copied} 個 meta 檔,刪除承辦中重複目錄...")
            _delete_pending_archive(extract_dir)
        else:
            print("[document_closure] 未複製到任何 meta 檔,保留承辦中目錄供檢查(不刪除)。")
            _notify_missing_pending_summary(doc_no)
        # 沒走過承辦中流程的公文沒有總結 → 就地補產,否則後面讀不到存查分類
        _ensure_summary_in_closure_dir(extract_dir)
    else:
        print("[document_closure] ✓ 結案存查下載完成 (非 zip，原檔保留)")

    # 歸檔完成,關閉公文閱覽器分頁讓畫面回到待結案清單
    print("[document_closure] 關閉公文閱覽器分頁...")
    _close_doc_viewer_window(driver)

    # ── 待結案清單:勾選同公文號的列、點「存查」、驗證存查表單公文號 ─────
    print(f"[document_closure] 在待結案清單找「{doc_no}」的列、勾選...")
    if not _check_pending_closeout_row(driver, doc_no):
        # 公文仍在待結案、沒存查 → 算結案失敗(下載/複製 meta 已完成,重跑可接續)
        print("[document_closure] 勾選失敗,無法進存查表單(下載已完成)。")
        return False

    print("[document_closure] 點「存查」按鈕...")
    if not _click_archive_button(driver):
        print("[document_closure] 點「存查」失敗,無法進存查表單(下載已完成)。")
        return False

    # 驗證表單真的載入了 — 用「確定存檔」(只在存查表單出現的按鈕)當 sentinel,
    # 不能只用 doc_no(清單頁本就含 doc_no,verify 會偽陽性,先前實測就是中這招)。
    print("[document_closure] 等存查表單載入(找 sentinel「確定存檔」)...")
    if not _search_keyword_in_all_frames(driver, "確定存檔", timeout=15):
        print("[ERROR] 存查表單未載入(找不到「確定存檔」按鈕) — 「存查」點擊可能未生效。"
              "保持視窗不關閉,請手動檢查。")
        return False

    # 表單已載入,再驗證表單上的 doc_no 是否 = 剛勾選的 doc_no
    print(f"[document_closure] 表單已載入,驗證公文文號 = 「{doc_no}」...")
    if not _search_keyword_in_all_frames(driver, doc_no, timeout=3):
        print(f"[ERROR] 存查表單上看不到公文文號「{doc_no}」 — "
              "可能系統開錯表單(勾錯列了)。保持視窗不關閉,請手動檢查。")
        return False

    print(f"[document_closure] ✓ 存查表單已載入且公文文號確認 = 「{doc_no}」")

    # 填檔號前必經步驟:點「附件歸檔」開分頁 → 直接關掉 → 回存查表單(使用者指定流程)
    print("[document_closure] 點「附件歸檔」,開啟後直接關閉該分頁...")
    if not _click_attachment_archive_and_close(driver):
        print("[ERROR] 附件歸檔步驟未完成,保持視窗,不繼續存查。")
        return False

    # 從結案目錄總結讀 #存查分類: 的 8 位檔號(由 summarize_doc 依規格產生)
    print(f"[document_closure] 從結案目錄 *總結.*.md 讀 #存查分類 檔號...")
    category = _read_archive_category_from_summary(doc_no)
    if not category:
        print("[ERROR] 讀不到分類檔號(*總結.*.md 缺檔或格式不符),保持視窗,後續中止。")
        return False

    # 填到「檔號」第二格(0115 右側那格)
    print(f"[document_closure] 把檔號「{category}」填到表單 檔號 第二格...")
    if not _fill_archive_form_category_input(driver, category):
        print("[ERROR] 填檔號失敗,保持視窗供手動處理。")
        return False

    print(f"[document_closure] ✓ 已填入分類檔號「{category}」")

    # 點「案次號」dropdown 選唯一非 placeholder 的 option,系統自動填「保存年限」
    print("[document_closure] 選「案次號」第一個 option,等系統填「保存年限」...")
    if not _select_case_no_and_read_retention(driver):
        print("[ERROR] 案次號選取失敗,保持視窗供手動處理。")
        return False

    # 再次確認三必填欄位齊備(防呆:即使前面 step 都報 OK,送出前再實際讀回核對)
    print("[document_closure] 送出前再次 verify「檔號 / 案次號 / 保存年限」...")
    if not _verify_required_fields_filled(driver, category):
        print("[ERROR] 必填欄位未齊備,保持視窗,不點「確定存檔」。")
        return False

    # 暫存「檔號」(在主流程變數中,跨過 pinCode 視窗階段仍可參照)
    archived_category = category  # 點 確定存檔 後 form 內容會清掉,先存一份
    print(f"[document_closure] (暫存) 檔號 = {archived_category},稍後 PIN 完會用於 log")

    # 點「確定存檔」— **重要**:此動作會跳 pinCode 視窗(KdApp localhost:16888),
    # 填完 PIN 才真正完成簽章歸檔,送出後無 admin 介入無法復原。
    print(f"[WARN] 即將點「確定存檔」— 送出後公文 {doc_no} 會被歸檔到檔號 {archived_category}")
    print(f"[WARN] 此動作無法自動復原,如要中止請於 pinCode 視窗按「取消」")
    print("[document_closure] 點「確定存檔」按鈕...")
    if state is not None:
        state["after_confirm"] = True  # 之後失敗時,迴圈要先看 pinCode 視窗還在不在
    if not _click_confirm_save_button(driver):
        print("[ERROR] 點「確定存檔」失敗,保持視窗供手動處理。")
        return False

    # 處理 pinCode 視窗(KdApp localhost:16888/doPostMsg popup)
    # 自動處理失敗(找不到 input / PIN 填不進去 / 找不到確定按鈕等)→ 程式停止自動
    # 操作,但**不中止主流程** — 等使用者手動完成後,下一步 verify 仍會抓到
    # doc_no 從清單消失,順利寫存查標記檔。
    print("[document_closure] 等 pinCode 視窗、自動填 PIN(讀 env.env)、按確定...")
    pin_auto_ok = _handle_pincode_popup(driver)
    if not pin_auto_ok:
        print("[WARN] 自動 pinCode 處理未完成(詳見上方訊息)— 若 popup 仍開著且有輸入框,"
              "請手動填 PIN + 按確定;記住 PIN 模式沒有輸入框,請看 popup 顯示的狀態")
        print("[WARN] 程式繼續到 verify 階段(timeout 30s),手動完成後會自動寫標記檔")

    # 確認 doc_no 已從「待結案」清單可見列消失 → 存查成功
    # timeout 設 30s:pinCode 自動填失敗時,給使用者手動完成 PIN 的時間
    print(f"[document_closure] 確認「{doc_no}」已離開待結案(sidebar {count} → 減少,或清單無此文;等候 30s)...")
    if not _verify_archive_success_by_listing(driver, doc_no, timeout=30, count_before=count):
        print("[WARN] 無法確認公文離開待結案(可能仍停在存查表單、簽章未完成)— 不寫標記、不公告,"
              "保持視窗供檢查。")
        return False

    # 在結案目錄寫存查完成標記檔
    closure_target = os.path.join(CLOSURE_DOWNLOAD_DIR, doc_no)
    print(f"[document_closure] 在 {closure_target} 寫存查完成標記檔...")
    marker_path = _write_archive_marker(closure_target)
    if not marker_path:
        print("[WARN] 寫標記檔失敗,但存查已成功(歸檔不受影響)")

    # 歸檔成功後:若總結承辦文字含「於官網公告」→ 發佈到校網圖書館/公告文件。
    # 此處公文必為「如擬」(前面 _has_approval_text 已過閘),滿足「等如擬再公告」。
    # maybe_post_announcement 不 raise、失敗只印 STOP,不影響已完成的歸檔。
    from document_closure.document_closure_post_web import maybe_post_announcement
    maybe_post_announcement(driver, closure_target)

    print(f"[document_closure] ✓ 已完成存查(公文 {doc_no} 歸檔到檔號 {archived_category})")
    print("[document_closure] 結案存查流程結束。")
    return True


if __name__ == "__main__":
    # 把 stdout/stderr 同步落地到 run.log — entry point 開頭就 setup，確保
    # Chrome 預清理 / 啟動 / 導航每行 print 都進 log。
    from ime_utils import ensure_english_ime
    from taipeion_login_selenium import _setup_stdout_logging
    from document_system import _standalone_open_chrome_at_edoc

    ensure_english_ime()  # 起手式:把輸入法切回英文
    _setup_stdout_logging()
    driver = _standalone_open_chrome_at_edoc()
    if driver is None:
        sys.exit(1)
    ok = process_document_closure(driver)
    sys.exit(0 if ok else 1)
