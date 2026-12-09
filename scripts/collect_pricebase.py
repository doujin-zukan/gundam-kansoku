#!/usr/bin/env python3
"""PRICE BASE GCG高額買取リストの収集（補助出典）。

https://price-base.com/useful/gundamcard-kaitorilist の <li> ブロックから
タイトル・型番（price-list-meta = "レアリティ 型番"）・価格を抽出し、
公式マスターへ対応付ける。source = 'pricebase'。

「高額カード」セクションと弾別セクションに同じカードが重複掲載
されるため、(型番, レアリティ) で一意化する。価格が食い違う場合は
弾別セクション側を優先し、競合として記録する。
"""
import html as html_lib
import os
import re
import sqlite3
import sys
import urllib.request
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("KANSOKU_DB") or os.path.join(BASE, "data", "kansoku.db")
JST = timezone(timedelta(hours=9))
TODAY = os.environ.get("KANSOKU_DATE") or datetime.now(JST).strftime("%Y-%m-%d")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36 gundam-kansoku/0.1"}
URL = "https://price-base.com/useful/gundamcard-kaitorilist"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from match_util import build_index, resolve  # noqa: E402
from db_io import store_price  # noqa: E402

TITLE_RE = re.compile(r'<p class="price-list-title">(.*?)</p>', re.S)
META_RE = re.compile(r'<p class="price-list-meta">(.*?)</p>', re.S)
PRICE_RE = re.compile(r'<p class="price-list-price">￥([\d,]+)</p>')
SECTION_RE = re.compile(r'<div id="pack-[^"]*" class="pack-section" '
                        r'data-pack="([^"]*)"')
META_PARSE_RE = re.compile(r"^(\S+)\s+([A-Za-z]{1,4}\d{0,2}-[A-Za-z0-9]+)$")


def clean(s):
    return re.sub(r"<[^>]+>", "", html_lib.unescape(s or "")).strip()


def parse_entries(html):
    """(セクション, タイトル, 型番, レアリティ, 価格) のリスト。"""
    entries = []
    # セクション境界で分割し、各セグメントの data-pack を引き継ぐ
    parts = SECTION_RE.split(html)
    # parts: [前置き, セクション名1, 本文1, セクション名2, 本文2, ...]
    segments = [("", parts[0])]
    for i in range(1, len(parts), 2):
        segments.append((parts[i], parts[i + 1] if i + 1 < len(parts) else ""))
    for section, seg in segments:
        for b in re.split(r"<li>", seg):
            mt, mm, mp = TITLE_RE.search(b), META_RE.search(b), PRICE_RE.search(b)
            if not mt or not mm or not mp:
                continue
            meta = clean(mm.group(1))
            pm = META_PARSE_RE.match(meta)
            if not pm:
                continue
            entries.append((section, clean(mt.group(1)), pm.group(2).upper(),
                            pm.group(1), int(mp.group(1).replace(",", ""))))
    return entries


def main():
    req = urllib.request.Request(URL, headers=UA)
    with urllib.request.urlopen(req, timeout=120) as r:
        html = r.read().decode("utf-8", errors="replace")
    entries = parse_entries(html)
    print("pricebase entries:", len(entries), flush=True)

    # (型番, レアリティ) で一意化。弾別セクション優先。
    chosen = {}
    conflicts = 0
    for section, title, base_code, rarity, price in entries:
        key = (base_code, rarity)
        if key in chosen:
            old_section, old_title, old_price = chosen[key]
            if old_price != price:
                conflicts += 1
                if old_section == "高額カード" and section != "高額カード":
                    chosen[key] = (section, title, price)
            continue
        chosen[key] = (section, title, price)
    print("pricebase unique: %d (conflicts=%d)" % (len(chosen), conflicts),
          flush=True)

    conn = sqlite3.connect(DB_PATH)
    idx = build_index(conn)
    stored = unmatched = 0
    for (base_code, rarity), (_section, title, price) in chosen.items():
        # "(パラレル)" 付きのときだけ parallel=True を渡す。付いて
        # いない場合は None（「通常版である」という主張ではない。
        # レアリティ自体が仕様を区別する。2026-12-10 監査で修正:
        # False を渡すと parallel 厳格化と衝突し、LR+ 等の正規の
        # パラレル版が全滅した）
        parallel = True if title.endswith("(パラレル)") else None
        name = title[: -len("(パラレル)")] if parallel else title
        code = resolve(idx, base_code, rarity, name=name, parallel=parallel)
        if code:
            if store_price(conn, code, "pricebase", TODAY, price, None):
                stored += 1
            conn.execute("UPDATE cards SET last_seen=? WHERE code=?",
                         (TODAY, code))
        else:
            unmatched += 1
    conn.execute(
        "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
        (TODAY, "pricebase", len(entries), stored,
         "unique=%d unmatched=%d conflicts=%d"
         % (len(chosen), unmatched, conflicts)))
    conn.commit()
    conn.close()
    print("DONE pricebase fetched=%d stored=%d unmatched=%d"
          % (len(entries), stored, unmatched), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
