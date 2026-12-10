#!/usr/bin/env python3
"""遊々亭（yuyu-tei.jp）の販売・買取価格の収集。

型番（ベースコード）単位で検索ページを取得し、商品ブロックの
alt テキスト「型番 レアリティ 名前(パラレル)」で仕様まで同定する。
source = 'yuyutei_sell' / 'yuyutei_buy'。
再開可能：data/raw/yuyutei_progress.json に処理済みベースコードを
記録する（--fresh で全件再取得）。
"""
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("KANSOKU_DB") or os.path.join(BASE, "data", "kansoku.db")
PROGRESS = os.path.join(BASE, "data", "raw", "yuyutei_progress.json")
JST = timezone(timedelta(hours=9))
TODAY = os.environ.get("KANSOKU_DATE") or datetime.now(JST).strftime("%Y-%m-%d")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36 gundam-kansoku/0.1"}

# アクセス拒否（HTTP 401/403）がこの回数連続したら、この出典の
# 収集を打ち切って次へ進む（フェイルファスト）。
# 2026-12-10 初回実行の事故対策: 遊々亭が全件403のまま1,301型番×
# 2ページを処理し続け、120分タイムアウトで生成・デプロイまで
# 全て止まった。1出典の異常で全体を止めないための標準ガード。
FAIL_FAST_DENIED = 10


class AccessDenied(Exception):
    """HTTP 401/403 のアクセス拒否。リトライしても無駄な拒否。"""

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from match_util import build_index, resolve  # noqa: E402
from db_io import store_price  # noqa: E402

ALT_RE = re.compile(r'alt="([A-Za-z0-9\-]+) ([^"]+?) ([^"]+)"')
PRICE_RE = re.compile(r"<strong[^>]*>\s*([\d,]+)\s*円")
STOCK_RE = re.compile(r"在庫\s*[:：]\s*(×|◯|(\d+)\s*点)")
# 商品名末尾の括弧注記: (パラレル) は版種、(ショップバトル〜) や
# (○○収録) は配布元注記として分解する
TRAIL_PAREN_RE = re.compile(r"\(([^()]*)\)\s*$")


def fetch(url, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # アクセス拒否はリトライせず即座に伝える（フェイル
                # ファストのカウンタ対象）
                raise AccessDenied("HTTP %d: %s" % (e.code, url)) from e
            last = e
            time.sleep(2 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise last


def split_notes(name):
    """名前末尾の括弧注記を分解し (名前, パラレル, 配布元ヒント列) を
    返す。注記が複数ある場合は全てヒントとして返す（2026-12-10
    監査: 旧仕様は最初の1つだけを使っていた）。"""
    parallel = None
    dists = []
    while True:
        m = TRAIL_PAREN_RE.search(name)
        if not m:
            break
        note = m.group(1)
        if re.fullmatch(r"[A-Z0-9]{1,3}", note):
            break  # (EX) 等のカード名自体の一部は注記として扱わない
        if note == "パラレル":
            parallel = True
        else:
            dists.append(note)
        name = name[: m.start()].rstrip()
    return name, parallel, dists


def parse_products(html, want_stock):
    """商品ブロックを (型番, レアリティ, 名前, パラレル, 配布元, 価格,
    在庫) で返す。"""
    out = []
    for block in html.split("card-product")[1:]:
        ma = ALT_RE.search(block)
        mp = PRICE_RE.search(block)
        if not ma or not mp:
            continue
        code_s, rarity, raw_name = ma.group(1).upper(), ma.group(2), ma.group(3)
        name, parallel, dist = split_notes(raw_name)
        dist = dist or None
        price = int(mp.group(1).replace(",", ""))
        stock = None
        if want_stock:
            ms = STOCK_RE.search(block)
            if ms:
                if ms.group(1) == "×":
                    stock = 0
                elif ms.group(1) == "◯":
                    stock = None
                else:
                    stock = int(ms.group(2))
        out.append((code_s, rarity, name, parallel, dist, price, stock))
    return out


def load_progress():
    if os.path.exists(PROGRESS):
        with open(PROGRESS, encoding="utf-8") as f:
            return json.load(f)
    return {"done": [], "fetched": 0, "stored": 0, "unmatched": 0}


def save_progress(p):
    os.makedirs(os.path.dirname(PROGRESS), exist_ok=True)
    tmp = PROGRESS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False)
    os.replace(tmp, PROGRESS)


def main():
    interval = 0.4
    if "--interval" in sys.argv:
        interval = float(sys.argv[sys.argv.index("--interval") + 1])
    if "--fresh" in sys.argv and os.path.exists(PROGRESS):
        os.remove(PROGRESS)
    prog = load_progress()
    done = set(prog["done"])
    conn = sqlite3.connect(DB_PATH)
    idx = build_index(conn)
    bases = [r[0] for r in conn.execute(
        "SELECT DISTINCT base_code FROM cards ORDER BY base_code")]
    print("yuyutei targets (base codes): %d (done %d)"
          % (len(bases), len(done)), flush=True)
    fetched = prog["fetched"]
    stored = prog["stored"]
    unmatched = prog["unmatched"]
    todo = [b for b in bases if b not in done]
    # 出典別に「解決済み code -> 商品の同定キー」を持ち、別商品が
    # 同じバリアントへ寄った場合は後勝ち上書きをしない（衝突として
    # 数える。2026-12-10 監査で追加、カードラボと同方式）
    seen_products = {"yuyutei_sell": {}, "yuyutei_buy": {}}

    def fetch_base(base_code):
        """1型番分の販売・買取ページを取得して商品リストを返す。
        戻り値: (base_code, results, n_ok, n_denied)。n_denied は
        アクセス拒否（401/403）で失敗したリクエスト数。"""
        results = []
        n_ok = 0
        n_denied = 0
        for kind in ("sell", "buy"):
            url = ("https://yuyu-tei.jp/%s/gcg/s/search?search_word=%s"
                   % (kind, urllib.parse.quote(base_code)))
            try:
                html = fetch(url)
            except AccessDenied as e:
                n_denied += 1
                print("yuyutei %s %s access denied: %s"
                      % (kind, base_code, e), flush=True)
                continue
            except Exception as e:  # noqa: BLE001
                print("yuyutei %s %s failed: %s" % (kind, base_code, e),
                      flush=True)
                continue
            n_ok += 1
            results.append((kind, parse_products(html, kind == "sell")))
            time.sleep(interval)
        return base_code, results, n_ok, n_denied

    consec_denied = 0
    aborted = False
    from concurrent.futures import ThreadPoolExecutor, as_completed
    with ThreadPoolExecutor(max_workers=5) as ex:
        futures = {ex.submit(fetch_base, b): b for b in todo}
        for fut in as_completed(futures):
            base_code, results, n_ok, n_denied = fut.result()
            if n_ok:
                consec_denied = 0
            else:
                consec_denied += n_denied
            for kind, products in results:
                source = "yuyutei_sell" if kind == "sell" else "yuyutei_buy"
                for code_s, rarity, name, parallel, dist, price, stock in \
                        products:
                    if code_s != base_code:
                        continue
                    fetched += 1
                    code = resolve(idx, base_code, rarity, name=name,
                                   parallel=parallel, dist=dist)
                    if code:
                        ident = (rarity, name, parallel,
                                 tuple(dist or ()))
                        prev = seen_products[source].get(code)
                        if prev is not None and prev != ident:
                            print("yuyutei collision: %s [%s] <- %r "
                                  "(kept %r)" % (code, source, ident, prev),
                                  flush=True)
                            unmatched += 1
                            continue
                        seen_products[source][code] = ident
                        if store_price(conn, code, source, TODAY, price,
                                       stock if kind == "sell" else None):
                            stored += 1
                        conn.execute(
                            "UPDATE cards SET last_seen=? WHERE code=?",
                            (TODAY, code))
                    else:
                        unmatched += 1
            done.add(base_code)
            prog = {"done": sorted(done), "fetched": fetched,
                    "stored": stored, "unmatched": unmatched}
            save_progress(prog)
            conn.commit()
            if len(done) % 200 == 0:
                print("yuyutei progress: %d/%d fetched=%d stored=%d "
                      "unmatched=%d"
                      % (len(done), len(bases), fetched, stored, unmatched),
                      flush=True)
            if consec_denied >= FAIL_FAST_DENIED:
                aborted = True
                print("yuyutei ABORTED: アクセス拒否が %d 回連続したため"
                      "この出典の収集を打ち切ります（未処理 %d 型番）"
                      % (consec_denied, len(todo) - len(done)), flush=True)
                for f in futures:
                    f.cancel()
                break
    note = "sell+buy per base code; unmatched=%d" % unmatched
    if aborted:
        note += "; ABORTED access-denied fail-fast (denied x%d)" \
            % consec_denied
    conn.execute(
        "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
        (TODAY, "yuyutei", fetched, stored, note))
    conn.commit()
    conn.close()
    print("DONE yuyutei fetched=%d stored=%d unmatched=%d%s"
          % (fetched, stored, unmatched,
             " ABORTED(access-denied)" if aborted else ""), flush=True)
    return 1 if aborted else 0


if __name__ == "__main__":
    sys.exit(main())
