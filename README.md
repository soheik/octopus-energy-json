# octopus-energy-json

Octopus Energy Japan（EVオクトパス）の30分単位の使用量と料金を取得し、表示用の `octopus.json` を生成するスクリプトです。

Home Assistant 本体は導入せず、[ha-octopus-energy-japan](https://github.com/SteveShin323/ha-octopus-energy-japan) の HA 非依存モジュール（`api/` と料金計算関連）を `vendor/` に取り込んで利用しています。

## できること

- 今日ここまで・昨日・検針サイクル累計の使用量（kWh）と料金（円）をJSONに出力
- 当日の30分×48スロット（時間帯区分つき。未公開分は `null`）
- 契約タリフから自動計算（基本料金・燃料費調整・再エネ賦課金込み）。Happy Hour・政府補助は設定ファイルで補正
- 30分値をローカルSQLiteに蓄積し、訂正値に追従

料金は概算です（`estimate: true`）。30分値の公開は数時間遅れるため、当日分は途中経過になります。

## クイックスタート

必要環境: Python 3.11+、`aiohttp`

```bash
# 認証情報（リポジトリ外に置く）
mkdir -p ~/.config/octopus
cat > ~/.config/octopus/credentials.json <<'EOF'
{"email": "your-email@example.com", "password": "your-password"}
EOF
chmod 600 ~/.config/octopus/credentials.json

python3 octopus_usage.py --check-config   # 設定・認証ファイル確認
python3 octopus_usage.py --dry-run        # 架空データでサンプルJSON生成（認証不要）
python3 octopus_usage.py --once           # 本番取得して octopus.json を生成
```

定期実行は cron で30分ごとが想定です（登録例は [docs/operations.md](docs/operations.md)）。

## ドキュメント

- [docs/json-format.md](docs/json-format.md) — 出力JSONの形式
- [docs/calculation.md](docs/calculation.md) — 料金計算の詳細と、請求とずれうる点
- [docs/operations.md](docs/operations.md) — 構成・設定・実行方法・cron・自動/手動/静的/暫定/未配線の分類

## 注意

- 非公式APIを利用します。Octopus Energy Japan / Kraken Technologies とは無関係で、予告なく使えなくなる可能性があります。
- パスワード・アカウント番号・住所・供給地点特定番号はログや出力JSONに出力しません。

## ライセンス

MIT License（[LICENSE](LICENSE)）。`vendor/` 配下は上流 ha-octopus-energy-japan の MIT ライセンス（[vendor/LICENSE](vendor/LICENSE)、出典は [vendor/UPSTREAM.md](vendor/UPSTREAM.md)）に従います。
