#!/usr/bin/env python3
"""カードラボ（c-labo-online.jp）GCG販売価格の収集。

GCG親カテゴリ 3110 を全ページ巡回し、商品名
「【ガンダム】<名前>【<レアリティ>】<型番>〈N〉」を分解して
公式マスターへ対応付ける。source = 'clabo'、価格は税込・在庫数も記録。
〈N〉は同一（名前, レアリティ）内のSKU連番で、版種の情報は持たない
（2026-12-10 監査で実測: GD01-067 は全レアリティ〈1〉、GD05-049 は
全レアリティ〈2〉で、価格水準も通常版と一致する。旧仕様の
〈1〉=通常版／〈2〉=パラレル仕様という仮定が、GD05-049 LR〈2〉を
賞品バリアントへ付着させる誤対応の原因だったため、〈N〉は同定に
使わない）。
再開可能：data/raw/clabo_progress.json（--fresh で全ページ再取得）。
"""
import hashlib
import html as html_lib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("KANSOKU_DB") or os.path.join(BASE, "data", "kansoku.db")
PROGRESS = os.path.join(BASE, "data", "raw", "clabo_progress.json")
JST = timezone(timedelta(hours=9))
TODAY = os.environ.get("KANSOKU_DATE") or datetime.now(JST).strftime("%Y-%m-%d")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36 gundam-kansoku/0.1"}

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from match_util import build_index, resolve  # noqa: E402
from db_io import store_price  # noqa: E402

BLOCK_RE = re.compile(r'<span class="goods_name"[^>]*>(.*?)</span>', re.S)
PRICE_RE = re.compile(r'class="figure">([\d,]+)')
STOCK_RE = re.compile(r'在庫数\s*([\d,]+)\s*枚')
PROD_RE = re.compile(
    r"^【[^】]*】(.+?)【([^】]+)】"
    r"([A-Za-z]{1,4}\d{0,2}-[A-Za-z0-9]+)"
    r"(?:〈(.)〉)?\s*(?:\[[^\]]*\])?\s*$")


def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception as e:  # noqa: BLE001
        print("fetch error:", url, e, flush=True)
        return 0, ""


def parse_goods(html):
    out = []
    names = [(m.start(), re.sub(r"<[^>]+>", "", m.group(1)).strip())
             for m in BLOCK_RE.finditer(html)]
    for i, (pos, name) in enumerate(names):
        end = names[i + 1][0] if i + 1 < len(names) else pos + 6000
        seg = html[pos:end]
        mp = PRICE_RE.search(seg)
        price = int(mp.group(1).replace(",", "")) if mp else None
        ms = STOCK_RE.search(seg)
        if ms:
            stock = int(ms.group(1).replace(",", ""))
        elif "在庫なし" in seg or "在庫切れ" in seg:
            stock = 0
        else:
            stock = None
        out.append((name, price, stock))
    return out


def parse_product(raw_name):
    """戻り値: (名前, レアリティ, 型番, パラレル) または None。
    〈N〉はSKU連番で版種を表さないため、パラレルは常に None
    （同定は型番・レアリティ・名前と match_util のゲートで行う）。"""
    name = html_lib.unescape(raw_name)
    m = PROD_RE.match(name)
    if not m:
        return None
    pname, rarity, base_code, marker = m.groups()
    return pname.strip(), rarity, base_code.upper(), None


def load_progress():
    if os.path.exists(PROGRESS):
        with open(PROGRESS, encoding="utf-8") as f:
            p = json.load(f)
            p.setdefault("signatures", [])
            return p
    return {"done_pages": [], "fetched": 0, "stored": 0, "unmatched": 0,
            "signatures": []}


def save_progress(p):
    os.makedirs(os.path.dirname(PROGRESS), exist_ok=True)
    tmp = PROGRESS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(p, f, ensure_ascii=False)
    os.replace(tmp, PROGRESS)


def main():
    if "--fresh" in sys.argv and os.path.exists(PROGRESS):
        os.remove(PROGRESS)
    prog = load_progress()
    done = set(prog["done_pages"])
    seen_sigs = set(prog.get("signatures", []))
    fetched = prog["fetched"]
    stored = prog["stored"]
    unmatched = prog["unmatched"]
    conn = sqlite3.connect(DB_PATH)
    idx = build_index(conn)
    seen_products = {}
    page = 1
    while page <= 40:
        if page in done:
            page += 1
            continue
        url = ("https://www.c-labo-online.jp/product-list/3110/0/normal"
               "?num=120&page=%d" % page)
        status, html = fetch(url)
        if status != 200:
            print("clabo page %d: HTTP %d stop" % (page, status), flush=True)
            break
        goods = parse_goods(html)
        if not goods:
            print("clabo page %d: no goods -> end" % page, flush=True)
            break
        sig = hashlib.md5(
            "|".join(g[0] for g in goods).encode("utf-8")).hexdigest()
        if sig in seen_sigs:
            print("clabo page %d: repeated signature -> end" % page,
                  flush=True)
            break
        seen_sigs.add(sig)
        stored_here = 0
        for name, price, stock in goods:
            if price is None:
                continue
            if "プレイ用特価品" in name:
                # 傷あり・プレイ用の特価品は通常価格ではないため対象外
                continue
            pp = parse_product(name)
            if not pp:
                continue  # サプライ・BOX等（型番なし）は対象外として数えない
            fetched += 1
            pname, rarity, base_code, parallel = pp
            code = resolve(idx, base_code, rarity, name=pname,
                           parallel=parallel)
            if code:
                prev = seen_products.get(code)
                if prev is not None and prev != name:
                    print("clabo collision: %s <- %r (kept %r)"
                          % (code, name, prev), flush=True)
                    unmatched += 1
                    continue
                seen_products[code] = name
                if store_price(conn, code, "clabo", TODAY, price, stock):
                    stored_here += 1
                    stored += 1
                conn.execute(
                    "UPDATE cards SET last_seen=? WHERE code=?", (TODAY, code))
            else:
                unmatched += 1
        conn.commit()
        done.add(page)
        save_progress({"done_pages": sorted(done), "fetched": fetched,
                       "stored": stored, "unmatched": unmatched,
                       "signatures": sorted(seen_sigs)})
        print("clabo page %d: goods=%d stored=%d (total stored=%d unmatched=%d)"
              % (page, len(goods), stored_here, stored, unmatched),
              flush=True)
        page += 1
        time.sleep(1.2)
    conn.execute(
        "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
        (TODAY, "clabo", fetched, stored,
         "category 3110 all pages; unmatched=%d" % unmatched))
    conn.commit()
    conn.close()
    print("DONE clabo fetched=%d stored=%d unmatched=%d"
          % (fetched, stored, unmatched), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
