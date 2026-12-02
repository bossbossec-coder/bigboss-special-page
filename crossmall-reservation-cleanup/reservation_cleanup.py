# -*- coding: utf-8 -*-
"""CrossMall: 発売日を過ぎた予約商品の商品名から予約テキストを削除し、各モールへ出品処理する。

毎朝(タスクスケジューラ)実行。Chromeは --remote-debugging-port=9222 で起動済み・クロスモールにログイン済みが前提。
使い方:  python reservation_cleanup.py [--days N] [--date YYYY-MM-DD] [--dry-run]
  既定は「昨日が発売日」の商品。--days 3 なら昨日〜3日前が発売日の商品(取りこぼし救済)。
  --dry-run は商品名の変更内容をログに出すだけで、更新も出品処理もしない。
"""
import argparse
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import time
import traceback
import urllib.request

import websocket

PORT = 9222
BASE = "http://127.0.0.1:%d" % PORT
CHROME_EXES = [r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
               r"C:\Program Files\Google\Chrome\Application\chrome.exe"]
CHROME_ARGS = ["--remote-debugging-port=%d" % PORT, r"--user-data-dir=C:\chrome-claude-profile"]
ITEM_BATCH_URL = "https://www.crossmall.jp/item_batch/?mId=&umId=0"

SHOPS = [  # (shop_id, 名前, 種別)  この順に処理する
    ("5255", "ビッグボス楽天", "rakuten"),
    ("5256", "ドリームクラフト", "rakuten"),
    ("5257", "Yahoo", "yahoo"),
    ("8581", "wine.com", "yahoo"),
    ("8014", "Wowma", "wowma"),
    ("9365", "Wowma2店舗目", "wowma"),
]
MARK_ID = "1100"  # 予約Claude


class LoginRequired(Exception):
    pass


# ---------------------------------------------------------------- CDP
def http_json(path, method="GET"):
    req = urllib.request.Request(BASE + path, method=method)
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def ensure_chrome():
    """自動化用Chrome(ポート9222)が起動していなければ、起動する。ログインはプロファイルに保存されたものを使う。"""
    try:
        http_json("/json/version")
        return
    except Exception:
        pass
    exe = next((e for e in CHROME_EXES if os.path.exists(e)), None)
    if exe is None:
        raise RuntimeError("chrome.exeが見つかりません: %s" % CHROME_EXES)
    logging.info("Chrome(9222)が起動していないため起動します")
    subprocess.Popen([exe] + CHROME_ARGS)
    for _ in range(40):
        time.sleep(1)
        try:
            http_json("/json/version")
            return
        except Exception:
            pass
    raise RuntimeError("Chrome(9222)に接続できません。自動化用のChromeが、別の方法で開かれている可能性があります。"
                       "開いているChromeをすべて閉じてから、もう一度実行してください")


def list_pages():
    return [t for t in http_json("/json/list") if t.get("type") == "page"]


class Page:
    def __init__(self, target):
        self.id = target["id"]
        self.ws = websocket.create_connection(
            target["webSocketDebuggerUrl"], timeout=90, suppress_origin=True)
        self._n = 0
        self.dialogs = []
        self.call("Page.enable")

    def call(self, method, **params):
        self._n += 1
        n = self._n
        self.ws.send(json.dumps({"id": n, "method": method, "params": params}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("method") == "Page.javascriptDialogOpening":
                text = msg["params"].get("message", "")
                self.dialogs.append(text)
                logging.info("ダイアログ(自動OK): %s", text)
                self._n += 1
                self.ws.send(json.dumps({"id": self._n, "method": "Page.handleJavaScriptDialog",
                                         "params": {"accept": True}}))
                continue
            if msg.get("id") == n:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"]))
                return msg.get("result", {})

    def ev(self, expr):
        r = self.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise RuntimeError("JS error: %s" % (d.get("exception", {}).get("description") or d.get("text")))
        return r.get("result", {}).get("value")

    def wait_for(self, expr, timeout=60, interval=0.5):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.ev(expr):
                    return True
            except Exception:
                pass  # ページ遷移中
            time.sleep(interval)
        return False

    def close(self):
        try:
            self.ws.close()
        finally:
            try:
                urllib.request.urlopen(BASE + "/json/close/" + self.id, timeout=10).read()
            except Exception:
                pass


def wait_for_popup(before_ids, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        for t in list_pages():
            if t["id"] not in before_ids:
                return Page(t)
        time.sleep(0.5)
    return None


def popup_gone(pid, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if pid not in [t["id"] for t in list_pages()]:
            return True
        time.sleep(0.5)
    return False


# ---------------------------------------------------------------- 商品名の加工(純粋関数)
def jp_date(d):
    return "%d年%d月%d日" % (d.year, d.month, d.day)


def clean_name(name, dates):
    """【予約】と【<日付>限定発売/新発売】を消す(楽天・ドリクラ・Wowma用)。他の文字は触らない。"""
    new = name
    for ds in map(jp_date, dates):
        new = re.sub(r"【" + re.escape(ds) + r"[^】]*】", "", new, count=1)
    new = new.replace("【予約】", "", 1)
    return new


def clean_name_yahoo(name, dates):
    """Yahoo/wine.com: '<日付>限定発売' / '<日付>新発売' / '<日付>以降発送' / '<日付>以降出荷' / '<日付>解禁' と、直後に半角スペースがあれば1つだけ消す
    (スペースがない場合もある)。他のスペースは絶対に触らない。"""
    new = name
    for ds in map(jp_date, dates):
        new = re.sub(re.escape(ds) + r"(?:限定発売|新発売|以降発送|以降出荷|解禁) ?", "", new, count=1)
    return new


def ship_text(d):
    """商品名の先頭にある出荷日表記。例: 10月25日出荷 (月・日はゼロ埋めしない)"""
    return "%d月%d日出荷" % (d.month, d.day)


def clean_name_ship(name, dates):
    """先頭の '<M月D日>出荷' と、その直後に続く半角スペースを消す(消した結果、名前がスペースで始まらないように)。
    商品名の途中のスペースは触らない。"""
    new = name
    for d in dates:
        new = re.sub(r"^" + re.escape(ship_text(d)) + r" *", "", new, count=1)
    return new


SAIKYO = "【最強配送】"


def add_saikyo(name):
    """【本州のみ 送料無料】または【送料無料】の直前に【最強配送】を足す。戻り値 (新しい名前, スキップ理由)。
    すでに【最強配送】がある・どちらの文字もない場合は (None, 理由)。"""
    if SAIKYO in name:
        return None, "すでに【最強配送】あり"
    m = re.search(r"【(?:本州のみ )?送料無料】", name)
    if not m:
        return None, "【本州のみ 送料無料】/【送料無料】がない"
    return name[:m.start()] + SAIKYO + name[m.start():], ""


SHIP_SHOPS = [("5257", "Yahoo"), ("8581", "wine.com")]  # 出荷日表記の削除は、この2店舗だけ


# ---------------------------------------------------------------- 画面操作
_PAGE = None  # 操作中のクロスモールのタブ(終了時の後始末に使う)


def find_crossmall_page():
    global _PAGE
    for t in list_pages():
        if "crossmall.jp" in t.get("url", ""):
            _PAGE = Page(t)
            return _PAGE
    # クロスモールのタブがなければ(Chromeを起動した直後など)、商品一括処理の画面を新しいタブで開く
    logging.info("クロスモールのタブがないため、新しいタブで開きます")
    _PAGE = Page(http_json("/json/new?" + ITEM_BATCH_URL, method="PUT"))
    _PAGE.wait_for("document.readyState==='complete'", 60)
    return _PAGE


BULK_READY_JS = "typeof chngShop==='function' && typeof onSrch==='function' && !!document.getElementById('shop_id')"
LOGIN_JS = "document.querySelector('input[type=password]')!==null"


def open_bulk_page(page):
    """商品一括処理の画面を開く。クロスモールのタブが別の画面(ダウンロード画面など)を表示していても、
    その画面に shop_id という欄があることがあるため、画面の関数(chngShop/onSrch)があるかで判定し、
    なければ商品一括処理のURLへ移動する。"""
    url = page.ev("location.href")
    if "login" in url.lower():
        raise LoginRequired(url)
    if page.ev(BULK_READY_JS):
        return
    logging.info("商品一括処理の画面へ移動します(今の画面: %s)", url)
    page.call("Page.navigate", url=ITEM_BATCH_URL)
    time.sleep(2)
    if not page.wait_for("(%s) || %s" % (BULK_READY_JS, LOGIN_JS), 60):
        raise RuntimeError("商品一括処理画面が開きません")
    if page.ev(LOGIN_JS):
        raise LoginRequired("ログイン画面が表示されました")


def switch_shop(page, shop_id):
    page.ev("window.__cm_mark=1")
    page.ev("(()=>{const s=document.getElementById('shop_id'); s.value='%s'; chngShop();})()" % shop_id)
    time.sleep(1)
    page.wait_for("!window.__cm_mark", 10)  # 再読込されたら消える。されなくても進む
    if not page.wait_for("document.readyState==='complete' && !!document.getElementById('shop_id') "
                         "&& document.getElementById('shop_id').value==='%s'" % shop_id, 60):
        raise RuntimeError("店舗切替失敗 %s" % shop_id)


def set_conditions(page, item_name, use_mark):
    page.ev("""(()=>{
      const set=(id,v)=>{const e=document.getElementById(id); if(e){e.value=v;
        e.dispatchEvent(new Event('change',{bubbles:true}));}};
      ['item_cd1','item_cd2','item_cd_plural'].forEach(i=>set(i,''));  // 前回の商品コード条件を消す
      set('item_name', %s);
      set('stc_flag','2');
      set('mark_set%s', %s ? '1' : '');  // 前回のMark条件が残らないよう、使わないときは空にする
    })()""" % (json.dumps(item_name), MARK_ID, "true" if use_mark else "false"))


def clear_dates(page):
    page.ev("(()=>{const a=[...document.querySelectorAll('a')].find(x=>x.textContent.trim()==='クリア'"
            " && (x.getAttribute('onclick')||'').includes('clearDate')); if(a) a.click();})()")


LINKS = "document.querySelectorAll('a[href*=\"doEditShopItem\"]')"

ROW_CODE_JS = r"""(()=>{const a=%s[%d]; if(!a) return null; const tr=a.closest('tr'); if(!tr) return null;
  const m=(tr.innerText||'').match(/\d{13}[-\w]*/); return m?m[0]:null;})()"""


def row_code(page, idx):
    """検索結果のidx番目の行の商品コード(標準)。例 4901004006684-sbl-1"""
    return page.ev(ROW_CODE_JS % (LINKS, idx))


LOADING_JS = """(()=>{
  let loading=false;
  try{ if(window.Ext && Ext.StoreManager) Ext.StoreManager.each(s=>{
        if(s.isLoading && s.isLoading()) loading=true;}); }catch(e){}
  const vis=e=>e.offsetParent!==null && getComputedStyle(e).visibility!=='hidden';
  const mask=[...document.querySelectorAll('.x-mask,.x-mask-msg')].some(vis);
  return loading||mask;
})()"""


def search(page, zero_wait=40):
    """検索して件数を返す。表示まで数十秒かかるため、読み込み中表示が終わるまで待つ。
    読み込み中表示が一度も確認できなかった場合は、0件を確定する前に zero_wait 秒まで待つ。"""
    page.ev("window.__cm_mark=1")
    page.ev("onSrch()")
    start, seen_loading, last, same = time.time(), False, -1, 0
    while time.time() - start < 180:
        time.sleep(1.5)
        try:
            loading = bool(page.ev(LOADING_JS))
            n = page.ev("(document.readyState==='complete') ? %s.length : -1" % LINKS)
        except Exception:
            continue  # ページ遷移中
        seen_loading = seen_loading or loading
        if loading or n < 0:
            same = 0
            continue
        same = same + 1 if n == last else 0
        last = n
        elapsed = time.time() - start
        if same >= 3 and n > 0 and elapsed >= 5:
            break
        if same >= 3 and n == 0 and ((seen_loading and elapsed >= 8) or elapsed >= zero_wait):
            break
    return max(last, 0)


def tick_marks_and_update(page, only=None):
    """検索結果の各行の Mark(予約Claude) を1件ずつ直接クリックでチェック→更新。
    only(商品コードの集合)を渡すと、その商品の行だけチェックする。"""
    if only is None:
        n = page.ev("""(()=>{let c=0; document.querySelectorAll('input.chk_mark[id^="chk%s_"]').forEach(e=>{
            if(!e.checked){e.click(); c++;}}); return c;})()""" % MARK_ID)
    else:
        n = 0
        for i in range(page.ev("%s.length" % LINKS)):
            if row_code(page, i) in only:
                n += page.ev("""(()=>{const a=%s[%d]; const e=a.closest('tr').querySelector('input.chk_mark[id^="chk%s_"]');
                  if(e && !e.checked){e.click(); return 1;} return 0;})()""" % (LINKS, i, MARK_ID))
    # すでにチェック済みの商品(他店舗の処理で付いたMark)も有効。更新後にチェック済みの数を返す
    total = page.ev("""document.querySelectorAll('input.chk_mark[id^="chk%s_"]:checked').length""" % MARK_ID)
    if only is not None and total == 0:
        n = 0
    logging.info("Markチェック 新規%s件 / チェック済み計%s件", n, total)
    page.ev("window.__cm_mark=1")
    page.ev("onSubmit()")
    page.wait_for("!window.__cm_mark", 15)
    page.wait_for("document.readyState==='complete'", 60)
    return total


def untick_marks_and_update(page):
    """検索結果のうちチェック済みの Mark(予約Claude) を1件ずつ直接クリックで外す→更新。"""
    n = page.ev("""(()=>{let c=0; document.querySelectorAll('input.chk_mark[id^="chk%s_"]').forEach(e=>{
        if(e.checked){e.click(); c++;}}); return c;})()""" % MARK_ID)
    logging.info("Mark解除 %s件", n)
    page.ev("window.__cm_mark=1")
    page.ev("onSubmit()")
    page.wait_for("!window.__cm_mark", 60)
    page.wait_for("document.readyState==='complete'", 60)


def clear_marks(page):
    """出品処理後にMarkを外す。Mark有が0件になるまで、店舗を切り替えながら確認する。"""
    logging.info("=== Mark解除 ===")
    for sid, name, _ in reversed(SHOPS):
        switch_shop(page, sid)
        set_conditions(page, "", True)
        n = search(page)
        logging.info("%s Mark有: %d件", name, n)
        if n == 0:
            return
        untick_marks_and_update(page)
    logging.warning("全店舗確認してもMark有が残っている可能性があります")


def fill(pop, selector, value):
    pop.ev("""(()=>{const e=document.querySelector(%s); if(!e) throw new Error('要素なし '+%s);
      e.value=%s; e.dispatchEvent(new Event('input',{bubbles:true}));
      e.dispatchEvent(new Event('change',{bubbles:true}));})()"""
           % (json.dumps(selector), json.dumps(selector), json.dumps(value)))


def edit_one(page, idx, kind, dates, dry_run):
    """idx番目の商品の店舗別詳細編集を開き、変更して更新。戻り値: 'updated'/'skipped'"""
    before = {t["id"] for t in list_pages()}
    page.ev("%s[%d].click()" % (LINKS, idx))
    pop = wait_for_popup(before, 20)
    if pop is None:
        raise RuntimeError("編集ポップアップが開きません(idx=%d)" % idx)
    try:
        sel = 'textarea[name$="[item_name]"]'
        if not pop.wait_for("!!document.querySelector('%s')" % sel, 30):
            raise RuntimeError("商品名欄が見つかりません")
        old = pop.ev("document.querySelector('%s').value" % sel)
        if kind == "saikyo":
            new, why = add_saikyo(old)
            if new is None:
                logging.info("  [%d] スキップ(%s): %s", idx, why, old)
                return "skipped"
        elif kind == "yahoo":
            new = clean_name_yahoo(old, dates)
        elif kind == "ship":
            new = clean_name_ship(old, dates)
        else:
            new = clean_name(old, dates)
        if new == old:
            logging.info("  [%d] 変更なし(スキップ): %s", idx, old)
            return "skipped"
        logging.info("  [%d] %s\n      -> %s", idx, old, new)
        if dry_run:
            return "skipped"
        fill(pop, sel, new)
        code = "IAS" if "IAS" in new else None
        if kind == "rakuten":
            fill(pop, 'input[name$="[stock_shipping_lead_time_label]"]', code or "BSH")
            fill(pop, 'input[name$="[stock_delivery_date_no]"]', "3")
        elif kind == "saikyo":
            fill(pop, 'input[name$="[stock_shipping_lead_time_label]"]', "SAIKYO")
            fill(pop, 'input[name$="[stock_delivery_date_no]"]', "1")
        elif kind == "wowma":
            pop.ev("document.getElementById('kbn_09_1').click()")
            # お届けリードタイムID・発送日ID: 商品名に IAS があれば 2 / IAS、なければ空欄(2026/12/02 変更)
            fill(pop, "#char_13", "2" if code else "")
            fill(pop, "#char_12", "IAS" if code else "")
        pop.ev("document.getElementById('update').click()")
        if not popup_gone(pop.id, 30):
            raise RuntimeError("更新後もポップアップが閉じません(文字数オーバー等の入力エラーの可能性) 画面のメッセージ: %s"
                               % (pop.dialogs[-1] if pop.dialogs else "なし"))
        return "updated"
    finally:
        try:
            pop.close()
        except Exception:
            pass


def process_shop(page, shop, dates, dry_run, errors, name_search=False, au_codes=None):
    """au_codes: Wowma系の店舗で名前を直せた商品の商品コードを集める集合(翌日以降のau再送信用)"""
    sid, name, kind = shop
    codes = au_codes if kind == "wowma" else None
    logging.info("=== %s (%s) ===", name, sid)
    switch_shop(page, sid)
    updated = 0
    if sid == "5255":  # 楽天: 商品名の日付テキストで検索 → Mark付与
        for d in dates:
            clear_dates(page)
            set_conditions(page, "【予約】【" + jp_date(d), False)
            n = search(page)
            logging.info("%s 検索(%s): %d件", name, jp_date(d), n)
            if n == 0:
                continue
            if not dry_run:
                if tick_marks_and_update(page) == 0:
                    errors.append("%s: Markのチェックが0件(Mark欄の要素が違う可能性)" % name)
                    logging.error("Markのチェックが0件でした")
                set_conditions(page, "【予約】【" + jp_date(d), False)
                n = search(page)
            updated += run_items(page, n, kind, dates, dry_run, errors, name)
    else:  # 他店舗: Mark(予約Claude)=有 で検索
        set_conditions(page, "", True)
        n = search(page)
        logging.info("%s 検索(Mark有): %d件", name, n)
        updated += run_items(page, n, kind, dates, dry_run, errors, name, codes=codes)
        if name_search:
            # 楽天側はもう消えていて、この店舗にだけ残っている予約テキストを拾う(さかのぼり用)。
            # 店舗商品名を日付(例 2026年11月15日)で検索し、Markを付けてから名前を直す。
            for d in dates:
                key = jp_date(d)
                set_conditions(page, key, False)
                n = search(page)
                logging.info("%s 検索(店舗商品名 %s): %d件", name, key, n)
                if n == 0:
                    continue
                if not dry_run:
                    tick_marks_and_update(page)
                    set_conditions(page, key, False)
                    n = search(page)
                updated += run_items(page, n, kind, dates, dry_run, errors, name, codes=codes)
    return updated


def run_items(page, n, kind, dates, dry_run, errors, shop_name, codes=None, only=None):
    """codes: 更新できた商品の商品コードを集める集合 / only: この商品コードの行だけ処理する集合"""
    updated = 0
    for i in range(n):
        code = row_code(page, i) if (codes is not None or only is not None) else None
        if only is not None and code not in only:
            logging.info("  [%d] 対象外のためスキップ: %s", i, code)
            continue
        for attempt in (1, 2):  # 他の作業と画面が被った等の一時的な失敗は、1回だけやり直す
            try:
                if edit_one(page, i, kind, dates, dry_run) == "updated":
                    updated += 1
                    if codes is not None and code:
                        codes.add(code)
                break
            except LoginRequired:
                raise
            except Exception as e:  # 1商品の失敗で残りを止めない
                if attempt == 1:
                    logging.warning("  失敗(やり直します) %s idx=%d: %s", shop_name, i, e)
                    time.sleep(5)
                    continue
                logging.error("  失敗 %s idx=%d: %s", shop_name, i, e)
                errors.append("%s idx=%d: %s" % (shop_name, i, e))
    return updated


def select_rows(page, only_codes=None):
    """検索結果の行チェックを1つずつ直接クリック。only_codes(商品コードの集合)があれば、その行だけ。戻り値は選んだ行数。"""
    if only_codes is None:
        return page.ev("""(()=>{const l=[...document.querySelectorAll('.x-grid-row-checker')]; l.forEach(e=>e.click()); return l.length;})()""")
    n = 0
    for i in range(page.ev("%s.length" % LINKS)):
        if row_code(page, i) in only_codes:
            n += page.ev("""(()=>{const e=[...document.querySelectorAll('.x-grid-row-checker')][%d]; if(e){e.click(); return 1;} return 0;})()""" % i)
    return n


def bulk_upload(page, only_shops=None, only_codes=None):
    """表示商品を一括出品処理。only_shops(店舗IDのリスト)を渡すと、その店舗だけチェックして出品する。
    only_codes(商品コードの集合)を渡すと、その商品の行だけ選んで出品する。"""
    logging.info("=== 一括出品処理 %s ===", only_shops or "(全店舗)")
    if select_rows(page, only_codes) == 0:
        logging.warning("出品する行が選べませんでした。出品処理をスキップします")
        return
    time.sleep(1)
    before = {t["id"] for t in list_pages()}
    page.ev("onMultiMallUpload()")
    pop = wait_for_popup(before, 15)
    target = pop or page  # ポップアップでもインラインでも両対応
    try:
        if not target.wait_for("!!document.querySelector('input[value=\"全選択\"]')", 30):
            raise RuntimeError("一括出品処理の確認画面が出ません")
        if only_shops is None:
            target.ev("document.querySelector('input[value=\"全選択\"]').click()")
        else:
            checked = target.ev("""(()=>{const ids=%s;
              const all=[...document.querySelectorAll('input[type=checkbox]')]
                .filter(e=>/^select_shop_id_/.test(e.id||e.name||''));
              all.forEach(e=>{const want=ids.some(i=>(e.id||e.name)==='select_shop_id_'+i);
                if(e.checked!==want) e.click();});
              return all.filter(e=>e.checked).map(e=>e.id||e.name).sort();})()""" % json.dumps(only_shops))
            want = sorted("select_shop_id_" + i for i in only_shops)
            if checked != want:  # 想定外の店舗に出品しないよう、合わなければ中止
                raise RuntimeError("出品先店舗のチェックが想定と違います: %s (想定 %s)" % (checked, want))
        time.sleep(1)
        target.ev("document.querySelector('input[value=\"処理開始\"]').click()")
        time.sleep(3)
        # 「横軸/縦軸を逆にして出品しますが…」のような確認が出たら「はい」
        for t in (target, page):
            try:
                t.ev("""(()=>{const b=[...document.querySelectorAll('input[type=button],button,a')]
                  .find(x=>(x.value||x.textContent||'').trim()==='はい'); if(b) b.click();})()""")
            except Exception:
                pass
        time.sleep(5)
        if any("選択してください" in d for d in target.dialogs):
            raise RuntimeError("出品先店舗が未選択でした: %s" % target.dialogs)
    finally:
        if pop:
            time.sleep(10)
            pop.close()


def shipping_job(page, dates, dry_run, errors, only=None):
    """Yahoo/wine.com の商品名先頭の『○月○日出荷 』を消す → 楽天に【最強配送】等を足す → 3店舗に出品 → Mark解除。
    only: 商品コードの集合を渡すと、その商品だけ処理する(テスト用)。"""
    logging.info("########## 出荷日表記の削除 (Yahoo / wine.com) ##########")
    open_bulk_page(page)
    total = 0
    ship_codes = set()  # Yahooで今回更新できた商品の商品コード(楽天の対象はこれだけ)
    for sid, name in SHIP_SHOPS:
        logging.info("=== %s (%s) 出荷日表記 ===", name, sid)
        try:
            switch_shop(page, sid)
            for d in dates:
                clear_dates(page)
                key = ship_text(d)
                set_conditions(page, key, False)
                n = search(page)
                logging.info("%s 検索(%s): %d件", name, key, n)
                if n == 0:
                    continue
                if not dry_run:
                    if tick_marks_and_update(page, only) == 0:
                        errors.append("%s: Markのチェックが0件(出荷日表記)" % name)
                        logging.error("Markのチェックが0件でした")
                    set_conditions(page, key, False)
                    n = search(page)
                total += run_items(page, n, "ship", dates, dry_run, errors, name,
                                   codes=ship_codes if sid == "5257" else None, only=only)
        except LoginRequired:
            raise
        except Exception as e:
            logging.error("出荷日表記 店舗処理失敗 %s: %s", name, e)
            errors.append("%s(出荷日表記): %s" % (name, e))
    if dry_run:
        logging.info("dry-run: 楽天の【最強配送】追加と出品処理は省略(Markが付かないため)")
        return total
    if not total:
        logging.info("出荷日表記: 更新0件のため楽天の追加・出品処理はスキップ")
        return total

    saikyo_done = set()  # 楽天で【最強配送】を足せた商品コード
    try:
        logging.info("########## 最強配送の追加 (ビッグボス楽天) ##########")
        switch_shop(page, "5255")
        set_conditions(page, "", True)
        n = search(page)
        logging.info("ビッグボス楽天 Mark有: %d件 (対象はYahoo更新分 %d件)", n, len(ship_codes))
        run_items(page, n, "saikyo", dates, dry_run, errors, "ビッグボス楽天(最強配送)",
                  codes=saikyo_done, only=ship_codes)
    except LoginRequired:
        raise
    except Exception as e:
        logging.error("最強配送の追加 失敗: %s", e)
        errors.append("ビッグボス楽天(最強配送): %s" % e)

    # 名前を消すと検索に出なくなるため、Mark有で表示して店舗ごとに出品(Yahoo/wine.com/楽天)
    for sid, name in SHIP_SHOPS + [("5255", "ビッグボス楽天")]:
        try:
            if sid == "5255" and not saikyo_done:
                continue
            switch_shop(page, sid)
            set_conditions(page, "", True)
            n = search(page)
            logging.info("%s Mark有: %d件", name, n)
            if n:
                bulk_upload(page, only_shops=[sid],
                            only_codes=saikyo_done if sid == "5255" else only)
        except LoginRequired:
            raise
        except Exception as e:
            logging.error("出荷日表記 出品失敗 %s: %s", name, e)
            errors.append("%s(出品): %s" % (name, e))
    if not errors:
        clear_marks(page)
    else:
        logging.warning("失敗があるためMarkは外しません")
    return total


# ---------------------------------------------------------------- au(Wowma)への再送信
# au側でタイムセール中の商品は、出品処理を送っても弾かれる。タイムセールは23:59に終わるので、
# 予約テキストを消したWowma系の商品を記録しておき、翌日以降の深夜(0:30)にWowma系の店舗だけへ
# 送り直す(決まった日数だけ)。成功したかは画面で判定できないため、日数で打ち切る。
AU_SHOPS = [("8014", "Wowma"), ("9365", "Wowma2店舗目")]
AU_RESEND_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "au_resend.json")

CLEAR_ALL_CONDITIONS_JS = """(() => {
    const nameEl = document.getElementById('item_name');
    const root = (nameEl && nameEl.form) || document;
    const fire = el => el.dispatchEvent(new Event('change', {bubbles: true}));
    root.querySelectorAll('input,select,textarea').forEach(el => {
        const key = el.id || el.name || '';
        if (key === 'shop_id') return;
        if (el.closest('[class*="x-grid"]') || el.classList.contains('chk_mark')) return;
        const type = (el.type || '').toLowerCase();
        if (['hidden', 'button', 'submit', 'reset', 'radio', 'image'].includes(type)) return;
        if (el.tagName === 'SELECT') {
            if (el.value !== '' && [...el.options].some(o => o.value === '')) { el.value = ''; fire(el); }
            return;
        }
        if (type === 'checkbox') { if (el.checked) { el.checked = false; fire(el); } return; }
        if (el.value) { el.value = ''; fire(el); }
    });
})()"""


def load_au_resend():
    try:
        with open(AU_RESEND_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logging.warning("au再送信の記録が読めません(%s)。空として扱います", e)
        return {}


def save_au_resend(data):
    tmp = AU_RESEND_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, AU_RESEND_FILE)


def record_au_resend(codes, today):
    """予約テキストを消したWowma系の商品を、翌日以降の再送信の対象として記録する。"""
    data = load_au_resend()
    for c in sorted(codes):
        data[c] = {"added": today.isoformat(), "sent": 0}
    save_au_resend(data)
    logging.info("au再送信の対象に記録: %d件 %s", len(codes), sorted(codes))


def au_resend(page, today, days, dry_run):
    """記録した商品のうち、前日以前に記録したものを、Wowma系の店舗だけに送り直す。
    days 回送ったら記録から外す。戻り値: 送り直した商品の数。"""
    data = load_au_resend()
    due = sorted(c for c, v in data.items() if v.get("added", "") < today.isoformat() and v.get("sent", 0) < days)
    logging.info("########## au再送信 (Wowma / Wowma2店舗目) ##########")
    logging.info("記録 %d件 / 今回の対象 %d件 %s", len(data), len(due), due)
    if not due:
        return 0
    for sid, name in AU_SHOPS:
        switch_shop(page, sid)
        for i in range(0, len(due), 50):
            chunk = due[i:i + 50]
            page.ev(CLEAR_ALL_CONDITIONS_JS)
            page.ev("""(()=>{const e=document.getElementById('item_cd_plural'); e.value=%s;
                e.dispatchEvent(new Event('change',{bubbles:true}));})()""" % json.dumps(",".join(chunk)))
            n = search(page, zero_wait=20)
            logging.info("%s 検索(商品コード %d件): %d件", name, len(chunk), n)
            if n and not dry_run:
                bulk_upload(page, only_shops=[sid])
    if dry_run:
        return len(due)
    for c in due:
        data[c]["sent"] = data[c].get("sent", 0) + 1
        data[c]["last"] = today.isoformat()
    done = [c for c in due if data[c]["sent"] >= days]
    for c in done:
        del data[c]
    save_au_resend(data)
    logging.info("au再送信 完了: %d件(%d回送ったため記録から外した: %d件)", len(due), days, len(done))
    return len(due)


# ---------------------------------------------------------------- 過去に入れた au の ID(2/2) を消す(1回限りの後始末)
# 2026/12/02 まで、Wowma系の予約テキスト削除で、IAS のない商品にもお届けリードタイムID=2・発送日ID=2 を
# 入れていた。ログに残っている「このスクリプトが実際に直した商品名」だけを対象に、今も 2/2 のままなら空欄に戻す。
DEFAULT_LOG_DIRS = [os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs"),
                    r"D:\crossmall-reservation-cleanup\logs"]
_WOWMA_HEADER = {"=== Wowma (8014) ===": "8014", "=== Wowma2店舗目 (9365) ===": "9365"}


def collect_au_fixed_names(log_dirs):
    """ログから、Wowma系で実際に名前を直した商品(変更後の名前)を店舗ごとに集める。
    試運転(dry_run=True)の回は除く。IAS を含む名前は除く。戻り値 {shop_id: set(名前)}"""
    result = {"8014": set(), "9365": set()}
    files = []
    for d in log_dirs:
        if os.path.isdir(d):
            files += sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".log") and f[:8].isdigit())
    for path in files:
        try:
            lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
        except Exception as e:
            logging.warning("ログが読めません %s: %s", path, e)
            continue
        dry, shop = False, None
        for line in lines:
            if " 開始 " in line and "dry_run=" in line:
                dry = "dry_run=True" in line
                shop = None
                continue
            body = line.split(" INFO ", 1)[1] if " INFO " in line else None
            if body is not None and (body.startswith("===") or body.startswith("#")):
                shop = _WOWMA_HEADER.get(body.strip())
                continue
            if shop and not dry and line.startswith("      -> "):
                name = line[len("      -> "):]
                if "IAS" not in name and name.strip():
                    result[shop].add(name)
    return result


def fix_au_ids(page, log_dirs, dry_run):
    targets = collect_au_fixed_names(log_dirs)
    logging.info("########## au の ID(2/2) を空欄に戻す ##########")
    logging.info("ログの場所: %s", [d for d in log_dirs if os.path.isdir(d)])
    fixed_codes = set()
    for sid, shop_name in AU_SHOPS:
        names = sorted(targets.get(sid, set()))
        logging.info("=== %s (%s): ログ上の対象 %d件 ===", shop_name, sid, len(names))
        if not names:
            continue
        switch_shop(page, sid)
        shop_fixed = set()
        for name in names:
            page.ev(CLEAR_ALL_CONDITIONS_JS)
            key = name.strip()[:30]
            page.ev("""(()=>{const e=document.getElementById('item_name'); e.value=%s;
                e.dispatchEvent(new Event('change',{bubbles:true}));})()""" % json.dumps(key))
            n = search(page, zero_wait=20)
            hit = False
            for idx in range(n):
                code = row_code(page, idx)
                r = _fix_au_ids_one(page, idx, name, dry_run)
                if r in ("fixed", "would_fix"):
                    hit = True
                    logging.info("  %s %s: %s", "直しました" if r == "fixed" else "(試運転)直す対象", code, name)
                    if r == "fixed" and code:
                        shop_fixed.add(code)
                elif r == "same_name_not_2":
                    hit = True
                    logging.info("  触らない(すでに2/2ではない) %s: %s", code, name)
            if not hit:
                logging.info("  見つからない(名前が変わった等。触らない): %s", name)
        if shop_fixed and not dry_run:
            page.ev(CLEAR_ALL_CONDITIONS_JS)
            page.ev("""(()=>{const e=document.getElementById('item_cd_plural'); e.value=%s;
                e.dispatchEvent(new Event('change',{bubbles:true}));})()""" % json.dumps(",".join(sorted(shop_fixed))))
            if search(page, zero_wait=20):
                bulk_upload(page, only_shops=[sid])
        fixed_codes |= shop_fixed
    if fixed_codes and not dry_run:
        record_au_resend(fixed_codes, datetime.date.today())  # タイムセール中で弾かれた場合に備えて、深夜にも送り直す
    logging.info("au の ID 後始末 完了: %d件", len(fixed_codes))


def _fix_au_ids_one(page, idx, name, dry_run):
    """idx番目の商品を開き、名前が完全一致し、お届けリードタイムID・発送日IDが両方 2 なら空欄にする。"""
    before = {t["id"] for t in list_pages()}
    page.ev("%s[%d].click()" % (LINKS, idx))
    pop = wait_for_popup(before, 20)
    if pop is None:
        raise RuntimeError("編集ポップアップが開きません(idx=%d)" % idx)
    try:
        sel = 'textarea[name$="[item_name]"]'
        if not pop.wait_for("!!document.querySelector('%s') && !!document.getElementById('char_12')" % sel, 30):
            return "skip"
        cur = pop.ev("document.querySelector('%s').value" % sel)
        if cur.rstrip() != name.rstrip():
            return "skip"
        c13 = pop.ev("document.getElementById('char_13').value")
        c12 = pop.ev("document.getElementById('char_12').value")
        if c13 != "2" or c12 != "2":
            return "same_name_not_2"
        if dry_run:
            return "would_fix"
        fill(pop, "#char_13", "")
        fill(pop, "#char_12", "")
        pop.ev("document.getElementById('update').click()")
        if not popup_gone(pop.id, 30):
            raise RuntimeError("更新後もポップアップが閉じません: %s" % (pop.dialogs[-1] if pop.dialogs else "なし"))
        return "fixed"
    finally:
        try:
            pop.close()
        except Exception:
            pass


def reset_search_form():
    """終了時に、このスクリプトが入れた検索条件を空に戻す。
    クロスモールは最後の検索条件を覚えていて、他の自動化(低在庫予約など)が開いたときにも復元されるため、
    Mark有・商品登録有 などが残ると、他の自動化の検索が0件になる(2026/10/29 低在庫予約の失敗の原因)。
    空の条件で検索まで実行して確定させる。"""
    if _PAGE is None:
        return
    try:
        if not _PAGE.ev("!!document.getElementById('shop_id')"):
            return
        _PAGE.ev("""(()=>{const set=(id,v)=>{const e=document.getElementById(id); if(e){e.value=v;
            e.dispatchEvent(new Event('change',{bubbles:true}));}};
          ['item_cd1','item_cd2','item_cd_plural','item_name','stc_flag','mark_set%s'].forEach(i=>set(i,''));})()""" % MARK_ID)
        search(_PAGE, zero_wait=8)
        logging.info("検索条件を初期状態に戻しました")
    except Exception as e:
        logging.warning("検索条件のリセットに失敗: %s", e)


def main():
    try:
        return _main()
    finally:
        reset_search_form()


def _main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--date", help="基準日(YYYY-MM-DD)。省略時は今日")
    ap.add_argument("--reserve-offset", type=int, default=0,
                    help="予約テキストの対象とする発売日が、実行日の何日前か。0=当日(既定)、1=前日")
    ap.add_argument("--name-search", action="store_true",
                    help="楽天以外の店舗でも、店舗商品名を日付で検索して、残っている予約テキストを消す(さかのぼり用。時間がかかる)")
    ap.add_argument("--reserve-only", action="store_true",
                    help="出荷日表記・楽天の最強配送の処理は行わず、予約テキストの削除だけ行う")
    ap.add_argument("--ship-offset", type=int, default=0,
                    help="出荷日表記(○月○日出荷)の対象日。0=当日(既定)、1=前日")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--ship-only", action="store_true",
                    help="予約テキストの処理を飛ばし、出荷日表記(+楽天の最強配送)の処理だけ行う")
    ap.add_argument("--only-codes", help="この商品コードだけ処理する(カンマ区切り。テスト用)")
    ap.add_argument("--fix-au-ids", action="store_true",
                    help="過去にWowma系で入れたお届けリードタイムID・発送日ID(2/2)を空欄に戻す(1回限りの後始末)")
    ap.add_argument("--au-resend", action="store_true",
                    help="記録したWowma系の商品を、Wowma・Wowma2店舗目だけに送り直す(深夜0:30の実行用)")
    ap.add_argument("--au-resend-days", type=int, default=7,
                    help="au再送信を何日(何回)続けるか(既定7)")
    ap.add_argument("--upload-marked", action="store_true",
                    help="商品名の処理はせず、Markの付いた商品を全店舗に一括出品してからMarkを外す(途中で止まった実行の後始末用)")
    ap.add_argument("--clear-marks-only", action="store_true",
                    help="商品名の処理はせず、残っているMark(予約Claude)を外すだけ")
    a = ap.parse_args()

    here = os.path.dirname(os.path.abspath(__file__))
    os.makedirs(os.path.join(here, "logs"), exist_ok=True)
    today = datetime.date.fromisoformat(a.date) if a.date else datetime.date.today()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(os.path.join(here, "logs", today.strftime("%Y%m%d") + ".log"),
                                      encoding="utf-8"), logging.StreamHandler()])
    dates = [today - datetime.timedelta(days=a.reserve_offset + i) for i in range(a.days)]
    ship_dates = [today - datetime.timedelta(days=a.ship_offset + i) for i in range(a.days)]
    logging.info("開始 対象発売日: %s 出荷日表記: %s dry_run=%s", [jp_date(d) for d in dates],
                 [ship_text(d) for d in ship_dates], a.dry_run)

    if a.fix_au_ids:
        try:
            ensure_chrome()
            page = find_crossmall_page()
            open_bulk_page(page)
            fix_au_ids(page, DEFAULT_LOG_DIRS, a.dry_run)
        except LoginRequired:
            logging.error("ログインが切れています。自動化用Chromeでログインし直してください")
            return 2
        except Exception:
            logging.error("致命的エラー\n%s", traceback.format_exc())
            return 1
        logging.info("完了(au の ID 後始末)")
        return 0

    if a.au_resend:
        try:
            ensure_chrome()
            page = find_crossmall_page()
            open_bulk_page(page)
            au_resend(page, today, a.au_resend_days, a.dry_run)
        except LoginRequired:
            logging.error("ログインが切れています。自動化用Chromeでログインし直してください")
            return 2
        except Exception:
            logging.error("致命的エラー\n%s", traceback.format_exc())
            return 1
        logging.info("完了(au再送信)")
        return 0

    if a.clear_marks_only or a.upload_marked:
        try:
            ensure_chrome()
            page = find_crossmall_page()
            open_bulk_page(page)
            if a.upload_marked:
                set_conditions(page, "", True)
                n = search(page)
                logging.info("出品対象 Mark有: %d件", n)
                if n:
                    bulk_upload(page)
            clear_marks(page)
        except LoginRequired:
            logging.error("ログインが切れています。自動化用Chromeでログインし直してください")
            return 2
        except Exception:
            logging.error("致命的エラー\n%s", traceback.format_exc())
            return 1
        logging.info("Mark解除のみ完了")
        return 0

    only = {c.strip() for c in a.only_codes.split(",") if c.strip()} if a.only_codes else None
    errors, total = [], 0
    au_codes = set()
    try:
        ensure_chrome()
        page = find_crossmall_page()
        open_bulk_page(page)
        if not a.ship_only:
            for shop in SHOPS:
                try:
                    total += process_shop(page, shop, dates, a.dry_run, errors, a.name_search, au_codes)
                except LoginRequired:
                    raise
                except Exception as e:
                    logging.error("店舗処理失敗 %s: %s", shop[1], e)
                    errors.append("%s: %s" % (shop[1], e))
            if total and not a.dry_run:
                # 出品対象は、Markの付いた商品全部(最後に表示していた検索結果ではなく、Mark有で表示し直す)
                set_conditions(page, "", True)
                logging.info("出品対象 Mark有: %d件", search(page))
                bulk_upload(page)
                if au_codes:  # au側がタイムセール中だと弾かれるため、翌日以降の深夜に送り直す
                    record_au_resend(au_codes, today)
                if not errors:  # 失敗があった日はMarkを残し、翌日以降に再実行できるようにする
                    clear_marks(page)
                else:
                    logging.warning("失敗があるためMarkは外しません")
            else:
                logging.info("更新0件のため一括出品処理はスキップ")
        if not a.reserve_only:
            total += shipping_job(page, ship_dates, a.dry_run, errors, only)
    except LoginRequired:
        logging.error("ログインが切れています。自動化用Chromeでログインし直してください")
        return 2
    except Exception:
        logging.error("致命的エラー\n%s", traceback.format_exc())
        return 1
    if errors:
        logging.error("失敗 %d件:\n%s", len(errors), "\n".join(errors))
        return 1
    logging.info("完了 更新%d件", total)
    return 0


if __name__ == "__main__":
    sys.exit(main())
