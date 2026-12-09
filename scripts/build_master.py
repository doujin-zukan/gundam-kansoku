#!/usr/bin/env python3
"""バンダイ公式カードリストからGCG観測所のカードマスターを構築する。

- 全26パッケージのリストページ（サーバーサイド描画、1リクエストで
  その弾の全バリアントリンク入り）から detailSearch コードを集める。
- code = 公式のバリアント型番そのまま（例: GD05-002, GD05-002_p2）。
  型番＋パラレル仕様（_pN）で一意化する。
- 各バリアントの詳細ページからレアリティ・カード名・入手情報を取得。
  詳細HTMLは data/raw/details/ にキャッシュし、再開可能にする。
- 同一バリアントが複数パッケージに現れる場合は最初に見つけた
  パッケージを origin として記録する（行は1行だけ）。
"""
import os
import re
import sqlite3
import sys
import time
import urllib.request
import urllib.error
import urllib.parse
from datetime import datetime, timezone, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get("KANSOKU_DB") or os.path.join(BASE, "data", "kansoku.db")
RAW = os.path.join(BASE, "data", "raw")
DETAIL_DIR = os.path.join(RAW, "details")
JST = timezone(timedelta(hours=9))
TODAY = os.environ.get("KANSOKU_DATE") or datetime.now(JST).strftime("%Y-%m-%d")
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120 Safari/537.36 gundam-kansoku/0.1"}
SITE = "https://www.gundam-gcg.com/jp"

# パッケージID -> (区分ラベル, セット名)
PACKAGES = {
    615101: ("booster", "Newtype Rising [GD01]"),
    615102: ("booster", "Dual Impact [GD02]"),
    615103: ("booster", "Steel Requiem [GD03]"),
    615104: ("booster", "Phantom Aria [GD04]"),
    615105: ("booster", "Freedom Ascension [GD05]"),
    615106: ("booster", "Stardust Trails [GD06]"),
    615201: ("booster", "Eternal Nexus [EB01]"),
    615001: ("starter", "ST01"), 615002: ("starter", "ST02"),
    615003: ("starter", "ST03"), 615004: ("starter", "ST04"),
    615005: ("starter", "ST05"), 615006: ("starter", "ST06"),
    615007: ("starter", "ST07"), 615008: ("starter", "ST08"),
    615009: ("starter", "ST09"), 615010: ("starter", "ST10"),
    615011: ("starter", "ST11"), 615012: ("starter", "ST12"),
    615013: ("starter", "ST13"), 615014: ("starter", "ST14"),
    615301: ("sc", "SC01 カスタムデッキボックス"),
    615701: ("limited", "限定商品収録カード"),
    615000: ("beta", "リミテッドBOX Ver.β"),
    615801: ("basic", "基本カード"),
    615901: ("promo", "プロモーションカード"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS cards (
  code TEXT PRIMARY KEY,
  base_code TEXT NOT NULL,
  name TEXT NOT NULL,
  set_code TEXT NOT NULL,
  set_name TEXT,
  collector_number TEXT NOT NULL,
  rarity TEXT,
  finish TEXT NOT NULL DEFAULT 'normal',
  image_url TEXT,
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cards_base ON cards(base_code);
CREATE INDEX IF NOT EXISTS idx_cards_set ON cards(set_code, collector_number);
CREATE TABLE IF NOT EXISTS prices (
  code TEXT NOT NULL,
  source TEXT NOT NULL,
  date TEXT NOT NULL,
  price INTEGER,
  stock INTEGER,
  PRIMARY KEY (code, source, date)
);
CREATE TABLE IF NOT EXISTS furima_stats (
  code TEXT NOT NULL,
  date TEXT NOT NULL,
  mean INTEGER,
  median INTEGER,
  count INTEGER NOT NULL,
  min INTEGER,
  PRIMARY KEY (code, date)
);
CREATE TABLE IF NOT EXISTS runs (
  date TEXT NOT NULL,
  source TEXT NOT NULL,
  fetched INTEGER NOT NULL,
  stored INTEGER NOT NULL,
  note TEXT,
  PRIMARY KEY (date, source)
);
"""

LINK_RE = re.compile(
    r'detailSearch=([A-Za-z0-9_\-]+)" class="cardStr">\s*'
    r'<img[^>]*data-src="([^"]+)"[^>]*alt="([^"]*)"', re.S)
CARDNO_RE = re.compile(r'<div class="cardNo">\s*([^<]+?)\s*</div>')
RARITY_RE = re.compile(r'<div class="rarity">(.*?)</div>', re.S)
NAME_RE = re.compile(r'<h1 class="cardName">(.*?)</h1>', re.S)
SOURCE_RE = re.compile(
    r'<dt class="dataTit">入手情報</dt>\s*<dd class="dataTxt[^"]*">(.*?)</dd>',
    re.S)


def fetch(url, retries=3):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise last


def clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


def norm_rarity(s):
    # "LR ++" / "LR +" のような空白入り表記を詰める
    return re.sub(r"\s+", "", s or "")


def split_code(code):
    """GD05-002_p2 -> (base=GD05-002, set=GD05, num=002, finish=p2)"""
    m = re.match(r"^(.*?)(?:_(p\d+))?$", code)
    base, finish = m.group(1), m.group(2) or "normal"
    if "-" in base:
        set_code, num = base.split("-", 1)
    else:
        set_code, num = base, ""
    return base, set_code, num, finish


def parse_detail(html):
    name = clean(NAME_RE.search(html).group(1)) if NAME_RE.search(html) else ""
    rar = norm_rarity(clean(RARITY_RE.search(html).group(1))) \
        if RARITY_RE.search(html) else ""
    src = clean(SOURCE_RE.search(html).group(1)) if SOURCE_RE.search(html) else ""
    return name, rar, src


def main():
    os.makedirs(RAW, exist_ok=True)
    os.makedirs(DETAIL_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

    # 1) リストページから全バリアントを収集
    variants = {}  # code -> dict(name, image_url, package_label, set_name_hint)
    for pid, (kind, label) in PACKAGES.items():
        cache = os.path.join(RAW, "list_%d.html" % pid)
        if os.path.exists(cache):
            with open(cache, encoding="utf-8") as f:
                html = f.read()
        else:
            html = fetch("%s/cards/?search=true&package=%d" % (SITE, pid))
            with open(cache, "w", encoding="utf-8") as f:
                f.write(html)
            time.sleep(0.3)
        found = 0
        for code, img, alt in LINK_RE.findall(html):
            found += 1
            if code in variants:
                continue
            img_url = urllib.request.urljoin(
                SITE + "/cards/", img).split("?")[0]
            variants[code] = {
                "name": alt.strip(), "image_url": img_url,
                "package": label}
        print("package %d (%s): links=%d total_unique=%d"
              % (pid, label, found, len(variants)), flush=True)
    print("unique variants: %d" % len(variants), flush=True)

    # 2) 詳細ページでレアリティ・名前・入手情報を確定
    #    取得はスレッドプールで並列化し、パース・格納は逐次行う。
    from concurrent.futures import ThreadPoolExecutor

    def fetch_detail(code):
        cache = os.path.join(DETAIL_DIR, code + ".html")
        if os.path.exists(cache):
            return code, True
        try:
            html = fetch("%s/cards/detail.php?detailSearch=%s"
                         % (SITE, urllib.parse.quote(code)))
        except Exception as e:  # noqa: BLE001
            print("DETAIL FAILED %s: %s" % (code, e), flush=True)
            return code, False
        tmp = cache + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(html)
        os.replace(tmp, cache)
        return code, True

    codes = sorted(variants)
    ok = {}
    with ThreadPoolExecutor(max_workers=6) as ex:
        for j, (code, success) in enumerate(ex.map(fetch_detail, codes)):
            ok[code] = success
            if (j + 1) % 300 == 0:
                print("detail fetch progress: %d/%d"
                      % (j + 1, len(codes)), flush=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    done = failed = 0
    for code in codes:
        if not ok.get(code):
            failed += 1
            continue
        cache = os.path.join(DETAIL_DIR, code + ".html")
        with open(cache, encoding="utf-8") as f:
            html = f.read()
        name, rar, src = parse_detail(html)
        v = variants[code]
        base, set_code, num, finish = split_code(code)
        set_name = src or v["package"]
        conn.execute(
            "INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(code) DO UPDATE SET name=excluded.name, "
            "rarity=excluded.rarity, set_name=excluded.set_name, "
            "image_url=excluded.image_url, last_seen=excluded.last_seen",
            (code, base, name or v["name"], set_code, set_name, num,
             rar or None, finish, v["image_url"], TODAY, TODAY))
        done += 1
        if done % 300 == 0:
            conn.commit()
            print("details progress: %d/%d failed=%d"
                  % (done, len(codes), failed), flush=True)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
    nb = conn.execute(
        "SELECT COUNT(DISTINCT base_code) FROM cards").fetchone()[0]
    conn.execute(
        "INSERT OR REPLACE INTO runs VALUES (?,?,?,?,?)",
        (TODAY, "master", len(codes), done,
         "variants=%d base=%d detail_failed=%d" % (n, nb, failed)))
    conn.commit()
    conn.close()
    print("DONE master variants=%d base_codes=%d detail_failed=%d"
          % (n, nb, failed), flush=True)
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
