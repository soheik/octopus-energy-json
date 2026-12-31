# 構成・運用・設定の詳細

## 構成

```text
octopus-energy-json/
├── octopus_usage.py            # メイン CLI（--once / --dry-run / --check-config）
├── config.example.json         # 実行設定の例（config.json が無ければ初回実行時にデフォルト自動生成）
├── octopus.sample.json         # --dry-run で生成されるサンプル出力 JSON
├── README.md                   # 概要・クイックスタート
├── docs/                       # 詳細ドキュメント（計算・運用・JSON形式）
├── data/                       # 実行時に自動生成（--once 実行後）
│   ├── usage.sqlite3           # 30分使用量のローカル蓄積（訂正値は上書き）
│   └── tariff_history.json     # 観測済み燃料費調整額・再エネ賦課金のアーカイブ
├── fixtures/
│   └── dry_run_fixture.json    # --dry-run 用の架空データ（実アカウント情報なし）
├── tests/
│   └── test_octopus_usage.py   # unittest 単体テスト
└── vendor/
    ├── LICENSE                 # 上流 MIT ライセンス
    ├── UPSTREAM.md             # 出典・commit・Python 3.13 互換パッチ記録
    └── octopus_energy_japan/   # ha-octopus-energy-japan v1.4.4 (35f8ead) の抜粋
        ├── api/
        ├── data/adder_baseline.json
        ├── adder_baseline.py
        ├── billing_period.py
        ├── tariff_cost.py
        └── tariff_history.py
```

## 認証情報の置き方

認証情報はリポジトリ外の `~/.config/octopus/credentials.json` に、`chmod 600` で配置してください。権限が緩い場合（グループ・他ユーザーに権限がある場合）は stderr に警告を出します。パスワード・トークン・アカウント番号・住所・供給地点特定番号はログや出力 JSON に一切出力しません。

```bash
mkdir -p ~/.config/octopus
chmod 700 ~/.config/octopus
cat <<'EOF' > ~/.config/octopus/credentials.json
{
  "email": "your-email@example.com",
  "password": "your-octopus-password"
}
EOF
chmod 600 ~/.config/octopus/credentials.json
ls -la ~/.config/octopus/credentials.json
```

> `credentials.json` が存在しない状態で `--once` を実行すると、既存の `octopus.json` を上書きせず、1行のエラーを stderr に出して終了コード `1` で終了します。

## 手動実行方法

### 1. 設定・認証ファイル確認

```bash
cd octopus-energy-json
python3 octopus_usage.py --check-config
```

`config.json` が無い場合はデフォルト値で自動生成され、設定値・vendored ベースライン・認証ファイルの有無とパーミッションを確認します。

### 2. ドライラン（ネットワーク・認証不要）

```bash
cd octopus-energy-json
python3 octopus_usage.py --dry-run
```

同梱の架空フィクスチャ（`fixtures/dry_run_fixture.json`）を使い、本番と同じ料金計算・Happy Hour 補正・政府補助補正・集計パイプラインで `octopus.sample.json` を生成します。`octopus.json`（`config.json` の `output`） や `data/usage.sqlite3` は変更しません。

### 3. 本番取得・JSON 生成（1回実行）

```bash
cd octopus-energy-json
python3 octopus_usage.py --once
```

- ログイン → 有効なアカウント／供給地点を自動検出
- 直近 72 時間（訂正反映のため毎回取得）＋今サイクル開始日（直近の `cycle_start_day` 日）以降の不足分のみを取得し、`data/usage.sqlite3` に蓄積（既存時刻は上書き）
- 契約タリフ＋燃料費調整額＋再エネ賦課金＋基本料金日割−Happy Hour 割引−政府補助割引を計算し、`config.json` の `output`（デフォルトはスクリプトと同じディレクトリの `octopus.json`）へ atomic write
- 「データがまだ公開されていない」だけの場合はエラーにせず、未公開スロットを `null` として正常終了（終了コード `0`）

### 4. 単体テスト

```bash
cd octopus-energy-json
python3 -m unittest discover -s tests -v
```

## cron 定期実行の例（30分ごと・flock 付き）

以下の行を crontab へ登録します（パスは環境に合わせて変更。`flock -n` で多重起動を防止）。

```cron
5,35 * * * * /usr/bin/flock -n /tmp/octopus_usage.lock /usr/bin/python3 /path/to/octopus-energy-json/octopus_usage.py --once >> /path/to/octopus-energy-json/cron.log 2>&1
```

- 毎時 5 分・35 分（30分ごと）に実行し、前回ジョブが残っている場合は重複実行をスキップします。
- 失敗時は既存 `octopus.json`（`config.json` の `output`） を残したまま非 0 で終了し、1行の理由が `cron.log` に残ります。

## 自動／手動／静的／暫定／未配線の分類

| 分類 | 項目 | 内容・備考 |
| :--- | :--- | :--- |
| **自動** | アカウント・供給地点検出 | `--once` 時に API から有効なアカウント／電力供給地点を自動選択 |
| **自動** | 30分値取得・訂正上書き | 直近 72 時間＋今サイクル不足分を SQLite (`data/usage.sqlite3`) へ蓄積・上書き |
| **自動** | タリフ単価・賦課金アーカイブ | 契約タリフ単価・現行の燃料費調整／再エネ賦課金を API から取得し `data/tariff_history.json` に保存 |
| **自動** | `config.json` 初期生成 | 無ければデフォルト値で自動生成 |
| **自動** | `octopus.json` atomic write | 一時ファイル + `fsync` + `os.replace` で安全に更新（失敗時は既存ファイルを保持） |
| **手動** | 認証情報配置 | `~/.config/octopus/credentials.json` を作成し `chmod 600` を実行 |
| **手動** | 初回動作確認・実アカウント疎通 | `--check-config` / `--dry-run` / `--once` の手動実行 |
| **手動** | `config.json` 調整 | 検針日（`cycle_start_day`）や Happy Hour・政府補助の期間・単価の変更 |
| **静的** | vendored モジュール | `ha-octopus-energy-japan` v1.4.4 (`35f8ead`) の `api/`・料金計算モジュール・`adder_baseline.json` |
| **静的** | EV 時間帯定義 | デイ `11:00–13:00` / ナイト `01:00–05:00` / スタンダードその他（`api/tou.py` およびフォールバック） |
| **静的** | ドライランフィクスチャ | `fixtures/dry_run_fixture.json`（完全架空データ） |
| **暫定** | Happy Hour キャンペーン設定 | `2026-12-15`〜`2027-02-15` `11:00–13:00` `-2.0 円/kWh` を `config.json` で暫定管理（終了後は `enabled: false` に変更） |
| **暫定** | 政府補助設定 | `2026-12-18`〜`2027-01-17` `-1.0 円/kWh`、`2027-01-18`〜`2027-02-17` `-4.5 円/kWh`、`2027-02-18`〜`2027-03-17` `-4.5 円/kWh` を `config.json` で暫定管理（終了後は `enabled: false` に変更） |
| **暫定** | 料金計算の概算扱い | 常に `estimate: true` を付与（最終請求額の厳密再現ではない） |
| **暫定** | パスワードログイン方式 | OEJP の `obtainKrakenToken(email, password)` を使用（上流注記のとおり将来仕様変更リスクあり） |
| **自動** | cron 定期実行 | 毎時5分・35分に `--once`（`flock` 付き、上記の登録例） |
| **未配線** | 表示側 | `octopus.json` を読み込んで描画するクライアント側（本リポジトリの範囲外） |
