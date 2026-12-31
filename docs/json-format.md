# 出力JSONの形式

`--once` が生成する `octopus.json` の形式です。実例はリポジトリの `octopus.sample.json`（架空データ）を参照してください。

```json
{
  "updated": "2026-12-31T21:17:55+09:00",
  "latest_reading_end": "2026-12-31T18:00:00+09:00",
  "estimate": true,
  "today": {
    "date": "2026-12-31", "kwh": 18.1, "yen": 584.68, "complete": false,
    "happy_hour_discount_yen": 15.4, "gov_subsidy_discount_yen": 18.1
  },
  "yesterday": {"date": "2026-12-30", "kwh": 20.8, "yen": 710.11, "gov_subsidy_discount_yen": 20.8},
  "cycle": {"from": "2026-12-18", "kwh": 228.2, "yen": 8269.09, "gov_subsidy_discount_yen": 228.2},
  "slots": [
    {"start": "00:00", "kwh": 0.2, "yen": 8.68, "band": "standard"},
    {"start": "23:30", "kwh": null, "yen": null, "band": "standard"}
  ],
  "current_band": {"name": "standard", "yen_per_kwh": 37.01}
}
```

## フィールド

| フィールド | 意味 |
|---|---|
| `updated` | JSON生成時刻（JST、ISO 8601） |
| `latest_reading_end` | 公開済み30分値がどこまで届いているか。`updated` との差がデータ遅延 |
| `estimate` | 料金が概算であることの明示（常に `true`） |
| `today` | 当日ここまで。`complete` は48スロット全部が公開済みのときだけ `true` |
| `yesterday` | 前日1日分 |
| `cycle` | 検針サイクル（`config.json` の `cycle_start_day` 開始）累計。`from` が開始日 |
| `slots` | 当日の30分×48スロット。未公開分は `kwh` / `yen` が `null`（0ではない） |
| `current_band` | 現在の時間帯と実効単価（円/kWh、基本料金を含まない） |

- `band` は `day`（11:00–13:00）/ `night`（01:00–05:00）/ `standard`（その他）。
- `happy_hour_discount_yen` / `gov_subsidy_discount_yen` は集計に含まれる割引額の内訳です。
- スロットの `yen` には基本料金の日割り・燃料費調整・再エネ賦課金・割引が含まれます。計算の詳細は [calculation.md](calculation.md) を参照してください。
