#!/usr/bin/env python3
"""フルアヘッド買取（fullahead-buy.com）の収集。

買取表はJSアプリだが、裏側のJSON API（kintone連携プロキシ
fetchRecords.php, app=38）を通常HTTPで取得できる。APIトークンは
同サイトの公開JS（getProductRecords.js）内に埋め込まれている
ものを実行時に読み取って使う（このスクリプトには値を保持しない）。

同定は PRODUCT_NAME 内の「型番＋カード名＋レアリティ」で行う。
ORGIN_CODE はパラレル版が連番コードになるため同定には使わず、
GCGレコードの抽出（接頭辞 gcg-）にだけ使う。
source = 'fullahead'。
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("KANSOKU_DB") or os.path.join(BASE, "data", "kansoku.db")
JST = timezone(timedelta(hours=9))
TODAY = os.environ.get("KANSOKU_DATE") or datetime.now(JST).strftime("%Y-%m-%d")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36 gundam-kansoku/0.1"}
SITE = "https://fullahead-buy.com"
API = SITE + "/wp-content/themes/fullahead_purchasing/include/system/fetchRecords.php"
JS_URL = SITE + "/wp-content/themes/fullahead_purchasing/include/system/getProductRecords.js"
FIELDS = ["ORGIN_CODE", "PRODUCT_NAME", "PURCHASE_PRICE", "VALID_INVALID"]

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from match_util import build_index, resolve  # noqa: E402
from db_io import store_price  # noqa: E402

# PRODUCT_NAME の実形式（2026-12-09 実測）:
#   [【パラレル】等]型番 カード名 レアリティ[ 【配布元】]
#   例: "【パラレル】GD05-067 ウイングガンダムゼロ（EW版） LR＋＋"
#   レアリティの ＋ は全角。先頭の【】は版種マーカー、末尾の【】は
#   配布元注記。
# 2026-12-10 監査での修正:
#   - 先頭・末尾の【】は「全て」配布元ヒントとして resolve に渡す
#     （旧仕様は末尾の最後の1つだけを使い、【GCG EXPO…】【キャラ名】
#     のような二重注記で本命の配布元を取りこぼしていた）。
#   - 【スペシャルカード】はマスターのどのバリアントか特定できない
#     版種マーカーとして検出し、配布元ヒントで特定できない場合は
#     不採用にする（ボーナスパック版への付着防止）。
NAME_RE = re.compile(
    r"^([A-Za-z]{1,4}\d{0,2}-[A-Za-z0-9]+)\s+(.+?)\s+"
    r"([A-Za-z][A-Za-z0-9]*\+{0,2})$")
PREFIX_RE = re.compile(r"^【([^】]*)】")
SUFFIX_RE = re.compile(r"【([^】]*)】\s*$")


def parse_name(pname):
    """PRODUCT_NAME を (型番, 名前, レアリティ, パラレル, ヒント列,
    スペシャル) に分解する。ヒント列は先頭・末尾の【】注記すべて。"""
    import unicodedata
    s = unicodedata.normalize("NFKC", pname).strip()
    parallel = None
    special = False
    hints = []
    while True:
        m = PREFIX_RE.match(s)
        if not m:
            break
        tag = m.group(1)
        if "パラレル" in tag:
            parallel = True
        elif "スペシャルカード" in tag:
            special = True
        else:
            hints.append(tag)
        s = s[m.end():].strip()
    while True:
        m = SUFFIX_RE.search(s)
        if not m:
            break
        tag = m.group(1)
        if "スペシャルカード" in tag:
            special = True
        else:
            hints.append(tag)
        s = SUFFIX_RE.sub("", s).strip()
    m = NAME_RE.match(s)
    if not m:
        return None
    return (m.group(1).upper(), m.group(2).strip(), m.group(3),
            parallel, hints, special)


def fetch_text(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", errors="replace")


def get_token():
    js = fetch_text(JS_URL)
    m = re.search(r"fetchAllRecords\(\s*38,\s*`[^`]*`,\s*'([^']+)'", js)
    if not m:
        raise RuntimeError("api token not found in public JS")
    return m.group(1)


def fetch_records(token):
    """app=38 の GCG レコード（ORGIN_CODE が gcg- で始まるもの）を全件。"""
    query = ('ORGIN_CODE like "gcg-" and PURCHASE_PRICE > 0 '
             'and VALID_INVALID in ("有効")')
    records = []
    last = -1
    pages = 0
    while True:
        pages += 1
        if pages > 100:
            # ページングが想定件数（実績は数ページ）を大きく超えて
            # 終わらない場合の打ち切り（出典単位フェイルファスト）
            raise RuntimeError(
                "fullahead pagination exceeded 100 pages; aborted")
        params = [("app", "38"), ("query", query), ("apiToken", token),
                  ("lastRecId", str(last))]
        for f in FIELDS + ["$id"]:
            params.append(("fields[]", f))
        url = API + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(
            url, headers={**UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.loads(r.read().decode("utf-8"))
        recs = data["json"]["records"]
        records.extend(recs)
        if len(recs) < 500:
            break
        last = max(int(x["$id"]["value"]) for x in recs)
        time.sleep(0.5)
    return records


def val(rec, key):
    v = rec.get(key)
    return v.get("value") if isinstance(v, dict) else v


def main():
    token = get_token()
    records = fetch_records(token)
    print("fullahead records (gcg):", len(records), flush=True)
    conn = sqlite3.connect(DB_PATH)
    idx = build_index(conn)
    stored = unmatched = unparsed = 0
    unmatched_samples = []
    seen_products = {}
    for rec in records:
        pname = (val(rec, "PRODUCT_NAME") or "").strip()
        price_s = val(rec, "PURCHASE_PRICE")
        try:
            price = int(str(price_s).replace(",", ""))
        except (TypeError, ValueError):
            unparsed += 1
            continue
        parsed = parse_name(pname)
        if not parsed:
            unparsed += 1
            if len(unmatched_samples) < 15:
                unmatched_samples.append("UNPARSED: " + pname)
            continue
        base_code, name, rarity, parallel, hints, special = parsed
        code = resolve(idx, base_code, rarity, name=name,
                       parallel=parallel, dist=hints or None,
                       special=special)
        if code:
            prev = seen_products.get(code)
            if prev is not None and prev != pname:
                # 別商品が同じバリアントへ寄った場合は後勝ち上書きを
                # せず、先勝ちを残して衝突として数える（カードラボと
                # 同方式。2026-12-10 監査で追加）
                print("fullahead collision: %s <- %r (kept %r)"
                      % (code, pname, prev), flush=True)
                unmatched += 1
                continue
            seen_products[code] = pname
            if store_price(conn, code, "fullahead", TODAY, price, None):
                stored += 1
            conn.execute("UPDATE cards SET last_seen=? WHERE code=?",
                         (TODAY, code))
        else:
            unmatched += 1
            if len(unmatched_samples) < 15:
                unmatched_samples.append("UNMATCHED: " + pname)
    conn.execute(
        "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
        (TODAY, "fullahead", len(records), stored,
         "unmatched=%d unparsed=%d" % (unmatched, unparsed)))
    conn.commit()
    conn.close()
    for s in unmatched_samples:
        print(s, flush=True)
    print("DONE fullahead fetched=%d stored=%d unmatched=%d unparsed=%d"
          % (len(records), stored, unmatched, unparsed), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
