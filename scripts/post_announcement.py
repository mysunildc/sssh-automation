r"""手動發佈校網公告:自己指定標題與內文,不依賴公文流程。

用法(在專案根目錄):
    python scripts\post_announcement.py --title "標題" --body-file 內文.txt
    python scripts\post_announcement.py --title "標題" --body "第一段\n第二段" --category 重要消息 --category 處室公告

預設:發布到「圖書館公告」、同步「最新消息-重要消息」、置頂、發布單位/發布者取 env.env、
下架日期 = 發布日 +1 個月。內文每行一個段落(--body 內請用兩個字元 \n 分段)。
指定的同步分類只要有一個選不到就中止、不發布。登入沿用 Selenium 專用 profile。
"""
import argparse
import calendar
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def add_months(d, months):
    """日期加 N 個月;目標月沒有該日就取月底(1/31 +1 月 → 2/28)。"""
    idx = d.month - 1 + months
    y, m = d.year + idx // 12, idx % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def read_body(a):
    r"""--body 內的字面 \n(反斜線+n)轉成換行;--body-file 以 UTF-8(含 BOM)讀。"""
    if a.body is not None:
        return a.body.replace("\n", "\n")
    return open(a.body_file, encoding="utf-8-sig").read()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="手動發佈校網公告")
    ap.add_argument("--title", required=True, help="公告標題")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--body", help=r"內文(以兩個字元 \n 分段)")
    g.add_argument("--body-file", help="內文檔(UTF-8,每行一段)")
    ap.add_argument("--category", action="append", help="同步顯示至的分類,可重複;預設 重要消息")
    ap.add_argument("--expire-months", type=int, default=1, help="效期幾個月(預設 1)")
    ap.add_argument("--dry-run", action="store_true", help="只填表單並讀回欄位,不按發布")
    ap.add_argument("--no-pin", action="store_true", help="不置頂")
    return ap.parse_args(argv)


def main(argv=None):
    a = parse_args(argv)
    body = read_body(a)
    if not body.strip():
        print("[STOP] 內文是空的"); return 1
    if a.expire_months < 1:
        print("[STOP] --expire-months 必須 >= 1"); return 1
    cats = a.category or ["重要消息"]
    expire = add_months(date.today(), a.expire_months).isoformat()

    os.chdir(ROOT)
    from selenium import webdriver
    import taipeion_login_selenium as t
    from document_closure import document_closure_post_web as pw

    unit = t._read_config("sssh_publish_unit")
    if not unit:
        print("[STOP] env.env 缺 sssh_publish_unit"); return 1
    t._close_selenium_chrome_only()
    os.makedirs(t.USER_DATA_DIR, exist_ok=True)
    t._mark_profile_clean_exit(); t._purge_saved_passwords()
    d = webdriver.Chrome(options=t._build_chrome_options())
    d.set_page_load_timeout(30)
    try:
        if not pw._open_and_login_sssh(d):
            print("[STOP] 校網登入失敗"); return 1
        r = pw._submit_announcement(d, a.title, body, sync_categories=cats, publish_unit=unit,
                                    pin=not a.no_pin, expire_date=expire, dry_run=a.dry_run,
                                    strict_categories=True)
        if not r:
            print("[STOP] 發布失敗(見上方訊息);請到校網確認有沒有重複或殘留草稿"); return 1
        if a.dry_run:
            print("[OK] dry-run 完成,未發布。"); return 0
        print(f"[OK] 已送出:{a.title}(分類 {r['selected_cats']},下架 {expire})。"
              "請到校網首頁確認已上架。")
        return 0
    finally:
        d.quit()


if __name__ == "__main__":
    sys.exit(main())
