#!/usr/bin/env python3
"""マスター対応付けの共通ユーティリティ（GCG観測所）。

同定は (型番ベースコード, レアリティ) を主キーとし、名前と
パラレル有無で検証する。候補が1件に絞れない場合は不採用
（別仕様への価格移転を防ぐための全観測所共通方針）。
"""
import re
import unicodedata


def norm_rarity(s):
    """レアリティ表記を正規化する（全角＋→++, 空白除去, 大文字化）。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s)).upper()
    return re.sub(r"\s+", "", s)


_ROMAN = str.maketrans({
    "Ⅰ": "I", "Ⅱ": "II", "Ⅲ": "III", "Ⅳ": "IV", "Ⅴ": "V",
    "Ⅵ": "VI", "Ⅶ": "VII", "Ⅷ": "VIII", "Ⅸ": "IX", "Ⅹ": "X",
    "ⅰ": "I", "ⅱ": "II", "ⅲ": "III", "ⅳ": "IV", "ⅴ": "V",
    "ⅵ": "VI", "ⅶ": "VII", "ⅷ": "VIII", "ⅸ": "IX", "ⅹ": "X"})


def norm_name(s):
    """名前照合用に正規化する（NFKC, 空白・中点除去）。
    出典側は「ガンダムバルバトス」のように中点を落とすことがある。
    ローマ数字は公式が全角（ザクⅡ）、出典側が半角（ザクII）で
    食い違うため半角へ寄せる。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s)).translate(_ROMAN)
    s = re.sub(r"\s+", "", s)
    return s.replace("・", "")


def dist_key(s):
    """配布元（入手情報）の照合キー。年・シーズン表記と空白・数字の
    ゆれを吸収する（例: 公式「ショップバトル 2025 SEASON1 優勝者
    パック01」と出典側「ショップバトル 優勝者パック01」を同一視）。

    2026-12-10 監査での追加吸収:
    - 公式マスター側の綴りミス「CHAPIONSHIPS」（正: CHAMPIONSHIPS）
    - 「[GD01]」等の角括弧セットコード注記（前後どちらに付いても除去）
    - 末尾の「収録」（遊々亭の「リミテッドBOX Ver.β収録」表記）"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", str(s)).upper()
    s = s.replace("CHAPIONSHIPS", "CHAMPIONSHIPS")
    s = s.replace("SEASON", "")
    s = re.sub(r"\[[^\]]*\]", "", s)
    s = re.sub(r"[0-9０-９]", "", s)
    s = re.sub(r"[\s　]+", "", s)
    s = re.sub(r"収録$", "", s)
    return s


def build_index(conn):
    """(base_code, rarity_norm) -> [row] の索引を作る。
    row = (code, name, finish, set_name, set_code)"""
    idx = {}
    for code, base, name, rar, finish, set_name, set_code in conn.execute(
            "SELECT code, base_code, name, rarity, finish, set_name, "
            "set_code FROM cards"):
        idx.setdefault((base, norm_rarity(rar)), []).append(
            (code, name, finish, set_name, set_code))
    return idx


def _is_home(cand):
    """候補がその型番の本弾（ブースター/スターター本体）収録版か。
    公式の入手情報が「弾名 [SET]」または「SET」そのものの場合に真。"""
    set_name = cand[3] or ""
    set_code = cand[4] or ""
    return ("[%s]" % set_code) in set_name or set_name == set_code


_SETCODE_HINT_RE = re.compile(r"^([A-Za-z]{1,4}\d{0,2})$")
_PLAIN_NOTICE_RE = re.compile(r"^([A-Za-z]{1,4}\d{0,2})収録$")
_SPEC_NOTICE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*\+{0,2}仕様$")


def _dist_matches(cand, hint_keys, hint_codes):
    """候補の入手情報が配布元ヒントのいずれかに明示一致するか。
    hint_codes は「[GD01]」のような角括弧表記での照合。"""
    ck = dist_key(cand[3])
    for hk in hint_keys:
        if hk and ck and (ck == hk or (len(hk) >= 6 and len(ck) >= 6
                                       and (hk in ck or ck in hk))):
            return True
    for hc in hint_codes:
        if ("[%s]" % hc) in (cand[3] or ""):
            return True
    return False


# 配布元ヒントが「強い主張」を含む語。これらを含むヒントが候補の
# どれにも一致しない場合、その価格は特定できない別仕様のものと
# みなして不採用にする。逆に、キャラ名や商品名だけの弱いヒントは
# 装飾とみなし、(型番, レアリティ) の候補が1件しか無い場合に限り
# フォールバックを許す（EXリソース等の型番で一意に決まるケース）。
_STRONG_DIST_WORDS = (
    "優勝", "入賞", "記念品", "予選", "チャンピオンシップ",
    "CHAMPIONSHIPS", "EXPO", "イベント", "大会", "パック", "プロモ",
    "チャレンジ", "バトル", "リンクユニット", "FEST", "BOX", "配布",
    "限定", "特典", "来場", "参加賞", "上位")


def _hint_is_strong(h):
    hn = unicodedata.normalize("NFKC", str(h)).upper()
    return any(w in hn for w in _STRONG_DIST_WORDS)


def resolve(idx, base_code, rarity, name=None, parallel=None, dist=None,
            special=False):
    """(型番, レアリティ, 名前, パラレル有無, 配布元) からバリアントを
    一意に決める。dist は文字列または文字列のリスト（複数ヒント）。

    - 名前が与えられた場合は名前一致で検証する（一致する候補が
      あるのに名前が合わない候補は採用しない）。
    - parallel=True は finish != 'normal'、False は finish == 'normal'
      の候補に絞る。絞った結果が空になる場合は不採用（絞り込みを
      無視して別仕様へ寄せない。2026-12-10 監査で厳格化）。
    - dist（配布元ヒント）がある場合:
      - 一致する候補があればそこへ絞る。
      - ヒントが「GD01収録」「LR仕様」のような通常版の素表記だけで
        一致候補が無い場合は、ヒントなしとして扱う。
      - それ以外（優勝記念品・イベント配布等の特殊な配布元が明記
        されているのに該当バリアントを特定できない場合）は不採用。
        旧仕様の「ヒントを無視して本弾版へ寄せる」は、賞品版の高額
        価格が通常版へ付着する誤対応の主因だったため廃止した。
    - 配布元の明示一致が無い場合、賞品・イベント配布バリアント
      （本弾収録でない候補）は採用しない。パラレル絞り込み等の
      消去法だけで賞品バリアントが残っても寄せない。ただし
      (型番, レアリティ) の候補がマスター上その1件しか無い場合は
      それしかあり得ないため採用する。
    - それでも複数候補が残る場合は、本弾収録版がちょうど1件だけ
      あればそれを採用する（店舗の通常販売・買取は本弾版を指す
      のが通例のため）。
    - 最終候補がちょうど1件のときだけその code を返し、それ以外は
      None（不採用）。
    """
    orig = list(idx.get((base_code, norm_rarity(rarity)), []))
    if not orig:
        return None
    cands = list(orig)
    if name:
        nn = norm_name(name)
        named = [c for c in cands if norm_name(c[1]) == nn]
        if named:
            cands = named
        elif len(cands) > 1:
            # 複数候補があり名前がどれにも合わない = 別物の可能性
            return None
        # 候補1件で名前が合わない場合は、表記差異の可能性を残して
        # 後段（parallel 絞り込み）に委ねる
    if special:
        # 【スペシャルカード】等の版種マーカーは、(型番, レアリティ)
        # の候補が1件しか無い場合だけその候補を指すとみなす
        # （EXリソースのスペシャル版等）。複数候補がある場合は
        # どのバリアントか特定できないため不採用。
        return cands[0][0] if len(cands) == 1 else None
    if parallel is True:
        pc = [c for c in cands if c[2] != "normal"]
        if not pc:
            return None
        cands = pc
    elif parallel is False:
        pc = [c for c in cands if c[2] == "normal"]
        if not pc:
            return None
        cands = pc
    hints = []
    if dist:
        hints = [dist] if isinstance(dist, str) else [d for d in dist if d]
    dist_matched = False
    if hints:
        hint_keys = []
        hint_codes = []
        plain_only = True
        for h in hints:
            hn = unicodedata.normalize("NFKC", str(h)).strip()
            m = _SETCODE_HINT_RE.match(hn) or _PLAIN_NOTICE_RE.match(hn)
            if m:
                hint_codes.append(m.group(1).upper())
                continue
            if _SPEC_NOTICE_RE.match(hn):
                continue  # 「LR仕様」等は通常版の仕様表記として無視
            plain_only = False
            hint_keys.append(dist_key(h))
        matched = [c for c in cands
                   if _dist_matches(c, hint_keys, hint_codes)]
        if matched:
            cands = matched
            dist_matched = True
        elif plain_only:
            # 素表記のみで一致なし → ヒントなしとして扱う
            pass
        elif len(orig) == 1 and not any(_hint_is_strong(h) for h in hints):
            # 候補が1件しか無く、ヒントもキャラ名・商品名等の弱い
            # 装飾だけなら、その候補しかあり得ないためフォールバック
            pass
        else:
            # 特殊な配布元が明記されているのに特定できない
            return None
    if not dist_matched and len(orig) > 1:
        # 賞品・イベント配布バリアントへの消去法付着を防ぐ
        home = [c for c in cands if _is_home(c)]
        if home:
            cands = home
        else:
            return None
    if len(cands) > 1:
        home = [c for c in cands if _is_home(c)]
        if len(home) == 1:
            cands = home
    if len(cands) == 1:
        return cands[0][0]
    return None
