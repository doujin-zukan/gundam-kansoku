#!/usr/bin/env python3
"""Yahoo!フリマ相場収集（GCG観測所・日次）。

対象は「いずれかの出典で現在価格が ¥3,000 以上」の型番（ベース）。
検索は型番単位（カード名＋型番）で行い、集計は仕様（バリアント）
単位で行う。GCG のフリマ出品はタイトルに型番＋レアリティが普通に
入るため、以下のすべてを満たす出品だけを同定に使う:
  - タイトルにカード名と型番を含む
  - タイトルからレアリティが一意に読み取れる
  - 除外語（鑑定品・セット売り・グッズ等）を含まない
統計（平均・中央値・最安・出品数）を furima_stats に、中央値を
prices(source='furima') に change-only で記録する。

検索方式はホロカ/MTG観測所で実証済みのもの（検索結果HTML埋め込み
JSON の抽出、429 は 60/180/420 秒バックオフ）。
"""
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("KANSOKU_DB") or os.path.join(BASE, "data", "kansoku.db")
JST = timezone(timedelta(hours=9))
TODAY = os.environ.get("KANSOKU_DATE") or datetime.now(JST).strftime("%Y-%m-%d")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 " \
     "(KHTML, like Gecko) Chrome/120 Safari/537.36 gundam-kansoku/0.1"
SEARCH = "https://paypayfleamarket.yahoo.co.jp/search/"
BACKOFFS = [60, 180, 420]
MIN_TARGET_PRICE = 3000  # 型番の現在価格（最大）の下限

EXCLUDES = [
    "PSA", "BGS", "ARS", "鑑定", "完美品", "セット", "まとめ売り",
    "一括", "引退品", "未開封", "カートン", "プロキシ", "オリカ",
    "レプリカ", "複製品", "スリーブ", "プレイマット", "デッキケース",
    "ストレイジ", "フィギュア", "アクリル", "キーホルダー", "ポスター",
    "Tシャツ", "ピンバッジ", "ステッカー", "ジャンボ", "大判",
]

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from match_util import norm_rarity  # noqa: E402
from db_io import store_price  # noqa: E402


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").upper()
    return re.sub(r"[\s\-‐・/、,。.]+", "", s)


EXCLUDES_N = [norm(x) for x in EXCLUDES]


def title_rarity(nt):
    """正規化済みタイトルからレアリティを一意に読み取る。"""
    if "LR++" in nt:
        return "LR++"
    if "LR+" in nt:
        return "LR+"
    if re.search(r"LR(?![+A-Z])", nt):
        return "LR"
    if "R+" in nt:
        return "R+"
    if re.search(r"(?<![A-Z])SP(?![A-Z])", nt):
        return "SP"
    if re.search(r"(?<![A-Z])R(?![+A-Z])", nt):
        return "R"
    if re.search(r"(?<![A-Z])U(?![A-Z])", nt):
        return "U"
    if re.search(r"(?<![A-Z])C(?![A-Z])", nt):
        return "C"
    return None


def search(keyword, state):
    url = SEARCH + urllib.parse.quote(keyword)
    attempt = 0
    read_retries = 0
    while True:
        req = urllib.request.Request(url, headers={
            "User-Agent": UA, "Accept-Language": "ja",
            "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    raw = gzip.decompress(raw)
                h = raw.decode("utf-8", errors="ignore")
            break
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return []
            if e.code == 429 and attempt < len(BACKOFFS):
                wait = BACKOFFS[attempt]
                attempt += 1
                state["rate_limited"] += 1
                print("furima: 429 for %r, backoff %ds (retry %d/%d)"
                      % (keyword, wait, attempt, len(BACKOFFS)),
                      file=sys.stderr, flush=True)
                time.sleep(wait)
                continue
            raise
        except Exception:
            # IncompleteRead 等の切断は短い間隔で数回まで再試行する
            read_retries += 1
            if read_retries > 3:
                raise
            time.sleep(5 * read_retries)
            continue
    items = {}
    for im in re.finditer(
            r'\{"id":"(z\d+)","title":"((?:[^"\\]|\\.)*)","price":(\d+)', h):
        title = im.group(2)
        if "\\u" in title:
            title = title.encode().decode("unicode_escape", errors="ignore")
        items[im.group(1)] = (title, int(im.group(3)))
    return [(i, t, p) for i, (t, p) in items.items()]


def main():
    interval = 6.0
    if "--interval" in sys.argv:
        interval = float(sys.argv[sys.argv.index("--interval") + 1])
    conn = sqlite3.connect(DB_PATH)
    # 型番（ベース）単位の対象抽出： バリアントの現在価格の最大が下限以上
    targets = conn.execute(
        "SELECT c.base_code, MAX(c.name) FROM cards c WHERE EXISTS ("
        "  SELECT 1 FROM prices p WHERE p.code = c.code AND p.price >= ? "
        "  AND p.date = (SELECT MAX(p2.date) FROM prices p2 "
        "                WHERE p2.code = p.code AND p2.source = p.source "
        "                AND p2.price IS NOT NULL))"
        " GROUP BY c.base_code ORDER BY c.base_code",
        (MIN_TARGET_PRICE,)).fetchall()
    print("furima targets (base codes):", len(targets), flush=True)
    # バリアント索引: base -> [(code, rarity_norm, finish)]
    variants = {}
    for code, base, rar, finish in conn.execute(
            "SELECT code, base_code, rarity, finish FROM cards"):
        variants.setdefault(base, []).append((code, norm_rarity(rar), finish))
    state = {"rate_limited": 0}
    stored = with_stats = 0
    # 検索の例外が連続したらこの出典を打ち切る（フェイルファスト。
    # 429バックオフを使い切る失敗が全対象分続くと全体が止まるため）
    consec_failures = 0
    aborted = False
    for base_code, name in targets:
        query = "%s %s" % (name, base_code)
        try:
            items = search(query, state)
            consec_failures = 0
        except Exception as e:  # noqa: BLE001
            print("furima search failed %r: %s" % (query, e),
                  file=sys.stderr, flush=True)
            items = None
            consec_failures += 1
            if consec_failures >= 5:
                aborted = True
                print("furima ABORTED: 検索失敗が %d 回連続したため"
                      "この出典の収集を打ち切ります" % consec_failures,
                      file=sys.stderr, flush=True)
                break
        time.sleep(interval)
        if not items:
            continue
        nbase = norm(base_code)
        nname = norm(name)
        buckets = {}
        for _id, title, price in items:
            nt = norm(title)
            if any(x in nt for x in EXCLUDES_N):
                continue
            if nbase not in nt or nname not in nt:
                continue
            rar = title_rarity(unicodedata.normalize("NFKC", title).upper())
            if not rar:
                continue
            cands = [v for v in variants.get(base_code, [])
                     if v[1] == norm_rarity(rar)]
            if len(cands) > 1:
                par = "パラレル" in title
                c2 = [v for v in cands if (v[2] != "normal") == par]
                if len(c2) == 1:
                    cands = c2
            if len(cands) != 1:
                continue
            buckets.setdefault(cands[0][0], []).append(price)
        for code, prices in buckets.items():
            prices.sort()
            n = len(prices)
            median = prices[n // 2] if n % 2 else \
                (prices[n // 2 - 1] + prices[n // 2]) // 2
            mean = sum(prices) // n
            conn.execute(
                "INSERT OR REPLACE INTO furima_stats VALUES (?,?,?,?,?,?)",
                (code, TODAY, mean, median, n, prices[0]))
            if store_price(conn, code, "furima", TODAY, median, None):
                stored += 1
            conn.execute("UPDATE cards SET last_seen=? WHERE code=?",
                         (TODAY, code))
            with_stats += 1
        conn.commit()
    conn.execute(
        "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
        (TODAY, "furima", len(targets), stored,
         "targets>=%d yen; with_stats=%d; rate_limited=%d%s"
         % (MIN_TARGET_PRICE, with_stats, state["rate_limited"],
            "; ABORTED consecutive-failures fail-fast" if aborted else "")))
    conn.commit()
    conn.close()
    print("DONE furima targets=%d with_stats=%d stored=%d rate_limited=%d%s"
          % (len(targets), with_stats, stored, state["rate_limited"],
             " ABORTED(consecutive-failures)" if aborted else ""),
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
