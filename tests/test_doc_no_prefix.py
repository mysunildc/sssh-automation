"""清單文號前面帶符號(edoc 實機 2026-12-11:「?MWAA1156012650」)時仍要點得到、
回傳乾淨文號。用 headless Chrome 跑真正的 JS,fixture 照 run.log 診斷 dump 的結構。"""
import pathlib

import pytest

selenium = pytest.importorskip("selenium")
from selenium import webdriver  # noqa: E402

import document_system as ds  # noqa: E402
from document_closure import document_closure as dc  # noqa: E402

_ROW = """
<table class="table rwd-table thead-fixed">
 <thead><tr><th>序號</th><th>狀態</th><th><div>公文文號</div></th><th>主旨摘要</th></tr></thead>
 <tbody id="listTBODY">
  <tr class="highLight">
   <td>1</td><td>來文待辦</td>
   <td><span id="doSnoSpan" style="cursor:pointer;color:rgb(35,82,124);"
        onclick="window.__clicked=this.textContent">{doc}</span></td>
   <td>本協會訂於115年12月30日舉辦線上課程</td>
  </tr>
 </tbody>
</table>
"""


@pytest.fixture(scope="module")
def driver():
    opts = webdriver.ChromeOptions()
    opts.add_argument("--headless=new")
    try:
        d = webdriver.Chrome(options=opts)
    except Exception as e:  # 沒有 Chrome/driver 的環境
        pytest.skip(f"無法啟動 headless Chrome:{e}")
    yield d
    d.quit()


def _load(driver, tmp_path, doc):
    p = pathlib.Path(tmp_path) / "list.html"
    p.write_text(f"<html><body>{_ROW.format(doc=doc)}</body></html>", encoding="utf-8")
    driver.get(p.as_uri())


@pytest.mark.parametrize("shown", ["?MWAA1156012650", "MWAA1156012650", "？MWAA1156012650"])
def test_pending_click_strips_prefix(driver, tmp_path, shown):
    _load(driver, tmp_path, shown)
    assert ds._click_first_document_in_pending(driver, timeout=1) == "MWAA1156012650"
    assert driver.execute_script("return window.__clicked") == shown


@pytest.mark.parametrize("shown", ["?MWAA1156012650", "MWAA1156012650"])
def test_closure_click_strips_prefix(driver, tmp_path, shown):
    _load(driver, tmp_path, shown)
    r = driver.execute_script(dc._CLICK_FIRST_UNSKIPPED_JS, [])
    assert r == {"docNo": "MWAA1156012650"}
    assert driver.execute_script("return window.__clicked") == shown


def test_closure_skip_matches_clean_doc_no(driver, tmp_path):
    _load(driver, tmp_path, "?MWAA1156012650")
    r = driver.execute_script(dc._CLICK_FIRST_UNSKIPPED_JS, ["MWAA1156012650"])
    assert r == {"none": True, "all": ["MWAA1156012650"]}
