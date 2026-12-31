# octopus-energy-json — EVオクトパス使用量・料金 JSON 生成スクリプト

Octopus Energy Japan の 30 分使用量と契約タリフを取得・ローカル蓄積し、表示用の `octopus.json` を atomic write で生成するスクリプトです（出力先は `config.json` の `output` で変更可能）。

Home Assistant 本体は導入せず、`ha-octopus-energy-japan` の HA 非依存モジュール（`api/` と料金計算関連モジュールのみ）を `vendor/` に取り込んで利用しています。

## 構成

```text
octopus-energy-json/
├── octopus_usage.py            # メイン CLI（--once / --dry-run / --check-config）
├── config.example.json         # 実行設定の例（config.json が無ければ初回実行時にデフォルト自動生成）
├── octopus.sample.json         # --dry-run で生成されるサンプル出力 JSON
├── README.md                   # 本ドキュメント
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

## 料金計算方式と `estimate: true`（概算）である理由

### 計算方式
1. **プライマリ（上流 `tariff_cost.project_hourly_cost`）**
   - 契約タリフが上流で価格計算可能（`SupplyPointTariff.is_priceable == True`、EVオクトパスの `tgoe_ev_tou_jan_25_scheme` を含む）な場合、上流の `tariff_cost.project_hourly_cost` をそのまま使用します。
   - 30分値に対して基本料金（`standingChargePricePerDay`）が二重計上されないよう、日額を `1/48`（上流の `1/24` に対し半額渡し）として各 30 分スロットに按分します。
   - 燃料費調整額・再エネ賦課金は API から取得した現行値を `data/tariff_history.json` に蓄積しつつ、未観測期間は上流同梱の `data/adder_baseline.json` で補完します。
2. **フォールバック（EV 時間帯による自前計算）**
   - 上流 `tariff_cost` が価格計算できない場合（例: 新規スキーム名で `api/tou.py` 未登録だが `DAY`/`NIGHT`/`STANDARD` の単価がタリフに含まれる場合）は、JST の EV 時間帯（デイ `11:00–13:00` / ナイト `01:00–05:00` / スタンダードその他）で自前計算します。
   - タリフ単価自体が取得できない場合は、API の `costEstimate` があればそれを採用し、無ければ `yen: null` とします。
3. **Happy Hour 割引補正**
   - `config.json` の `happy_hour` が `enabled: true` かつ対象期間（`from`〜`to` 両端含む）かつ対象時間帯（`start`〜`end` 半開区間）に該当する 30 分スロットにのみ `kwh * yen_per_kwh` の割引を適用します。
   - 各スロットの `yen` および `today.yen` / `yesterday.yen` / `cycle.yen` は割引適用後の金額とし、当日分の割引合計を `today.happy_hour_discount_yen` に分けて出力します。
4. **政府補助（電気・ガス料金負担軽減支援事業）割引補正**
   - API の契約タリフには政府補助が含まれないため、`config.json` の `government_subsidy`（`enabled` と期間配列 `periods`）で補正します。
   - `enabled: true` の場合、各 30 分スロットの日付（JST）が対象期間（`from`〜`to` 両端含む）に該当すれば `kwh * yen_per_kwh` を料金から差し引きます。
   - `today` / `yesterday` / `cycle` の各集計に `gov_subsidy_discount_yen` として補助合計額を出力します。`government_subsidy` 設定が無い、または `enabled: false` の場合は割引 0（従来どおりの後方互換）となります。
5. **`current_band.yen_per_kwh`**
   - 現時刻の時間帯の従量単価（税込）＋燃料費調整額＋再エネ賦課金 −（Happy Hour 実施中なら割引単価）− （政府補助対象期間なら補助単価）の実効 1 kWh あたり単価（円/kWh）を示します。タリフ単価が取得できない場合は `null` です。

### 計算式と契約との突合（2026-12-31 確認）

30分スロットごとに次の式で計算します（税込）。

```text
30分の料金 ＝ 使用量(kWh) × 合計単価 ＋ 基本料金の日割り（基本料金/日 ÷ 48）
合計単価 ＝ 基本単価（時間帯別）＋ 燃料費調整 ＋ 再エネ賦課金
          − 政府補助 − Happy Hour割引（11〜13時のみ）
```

2026-12-18開始サイクル（EVオクトパス 2025-01、50A）での内訳:

| 時間帯 | 基本単価 | 燃料費調整 | 再エネ | 政府補助 | Happy Hour | 合計単価 |
|---|---|---|---|---|---|---|
| デイ 11〜13時 | 12.66 | +8.00 | +4.18 | −1.00 | −2.00 | 21.84円/kWh |
| ナイト 1〜5時 | 14.66 | +8.00 | +4.18 | −1.00 | − | 25.84円/kWh |
| スタンダード | 25.83 | +8.00 | +4.18 | −1.00 | − | 37.01円/kWh |

基本料金は 61.50円/日（50A）。基本単価3種と基本料金は API が返す契約タリフそのもので、
2026-12-18開始サイクルの改定後単価と一致することを実データで検算済みです
（例: 11:00 の 1.9kWh は 21.84×1.9＋61.50÷48＝42.78円で JSON の値と一致。
ナイト・スタンダードも同様）。

値の出どころ:

- 基本単価・基本料金・燃料費調整・再エネ賦課金: API の契約タリフから自動取得
- 政府補助・Happy Hour基本特典（2円/kWh）: API に含まれないため `config.json` で手動補正

請求とずれうる点:

1. 燃料費調整は API の暦月値（2026年12月分 8.00円）を使うため、検針サイクルの
   請求単価（今サイクル 8.44円）と差が出ます。今サイクルは 0.44円/kWh 安く出ます。
2. Happy Hour昼シフト特典（11〜13時の割合が基準28%を超えた分に20円/kWh、
   付与は2027年3〜4月予定）は含みません。基本特典2円/kWhのみ反映します。
3. 基本料金は公開済みスロット分だけ日割り計上します。当日分が全部公開されるまでは
   1日分（61.50円）に満たない額しか `today.yen` に入りません。

### 料金が概算（`estimate: true`）である理由
- **端数処理の差**: 実際の請求書は月次検針期間全体で合算・端数処理（円未満切り捨て等）されますが、本スクリプトは 30 分スロット単位の積算値です。
- **基本料金の按分**: 未公開スロットを含む当日は公開済みスロット数分（`n/48` 日分）のみ計上しており、日次・月次の厳密な日割り規則と僅かにずれる場合があります。
- **スマートメーター値の確定遅延・訂正**: 速報値は後から訂正されることがあるため、直近 72 時間を毎回再取得して上書きしていますが、取得時点では暫定値の可能性があります。
- **燃料費調整額・再エネ賦課金の補完**: API は現行適用分のみ返すため、過去期間や未観測月は公開ベースライン（`adder_baseline.json`）または直近値からの外挿になる場合があります。
- **Happy Hour キャンペーン**: API のタリフ情報には含まれないため、`config.json` のローカル設定で補正しています。対象条件や上限・請求反映タイミングが公式請求と異なる可能性があります。
- **政府補助（電気・ガス料金負担軽減支援事業）**: API のタリフ情報には含まれないため、`config.json` の `government_subsidy` でローカル補正しています。検針日ズレや制度変更・端数処理により公式請求と僅かに異なる可能性があります。
- **検針日・サイクル境界**: 実際の検針日は土日祝等で前後することがありますが、本スクリプトは `config.json` の `cycle_start_day`（デフォルト 18 日）固定で集計します。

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

## 出典・ライセンス

- `vendor/octopus_energy_japan/`: [SteveShin323/ha-octopus-energy-japan](https://github.com/SteveShin323/ha-octopus-energy-japan)（MIT License, v1.4.4, commit `35f8ead5f93868d5ef782044edc767758c1d9375`）より Home Assistant 非依存部分を抜粋。
- Python 3.13 互換のため `api/client.py` と `api/tariff.py` の例外タプル記法 2 箇所のみ括弧補完しています（詳細は [vendor/UPSTREAM.md](vendor/UPSTREAM.md) 参照）。

## ライセンス

MIT License（[LICENSE](LICENSE)）。`vendor/` 配下は上流 ha-octopus-energy-japan の MIT ライセンス（[vendor/LICENSE](vendor/LICENSE)）に従います。
