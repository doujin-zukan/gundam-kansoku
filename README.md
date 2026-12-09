# ガンダムカード買取＆販売価格観測所

ガンダムカードゲーム（GCG）のカード買取・販売価格を毎日記録する観測所。
公開URL: https://gundam.kurousagi-investor.com

- 出典: フルアヘッド（買取）／遊々亭（買取・販売）／カードラボ（販売）／PRICE BASE（買取目安）／Yahoo!フリマ（相場）
- 日次ワークフロー（.github/workflows/daily.yml、毎日06:15 JST）: SQLからDB復元 → 価格収集＋公式画像取得 → サイト生成 → FTPデプロイ → DB・画像コミット
- DBは data/kansoku.sql（テキストダンプ）で持ち回る。カード画像は assets/card-img/<slug>.webp.b64 で自前配信し、初回実行時に公式サイトから自動取得される
- 作業記録は STATUS.md を参照
