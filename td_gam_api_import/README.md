# td_gam_api_import

Google Ad Manager（GAM）の REST API v1 から、ライン アイテム・注文・ライン アイテム別の日別実績を取り込み、Treasure Data に保存する **GAM 特化 Workflow** です。
汎用版の [`td_api_import`](../td_api_import/README.md) とは別パッケージです（GAM のレポートは「ジョブを作って完了を待ち、結果を取る」非同期方式のため、汎用版では扱えません）。

## 取り込むもの

| 取り込み先テーブル | 内容 | 更新方式 |
|---|---|---|
| `gam_line_items` | ライン アイテム一覧（名前・ID・所属注文・ステータス・レート・目標・期間・アーカイブ有無） | 全件を入れ替え（replace） |
| `gam_orders` | 注文一覧（名前・ステータス・広告主・配信数・クリック数・視認数の合計） | 全件を入れ替え（replace） |
| `gam_line_item_daily` | ライン アイテム別・日別の実績（インプレッション・クリック・CTR・視認インプレッション・視認率） | 期間内の全件を入れ替え（replace） |

列はすべて型付きです（ID・数量は INT、金額・率は FLOAT、テキストは string）。`time` は以下のとおりです。
- `gam_line_items` / `gam_orders`：取込時刻
- `gam_line_item_daily`：その日の 00:00（ネットワークのタイムゾーン）

## 処理の流れ

| タスク | 内容 |
|---|---|
| `+create_tables` | 3テーブルと、入れ替え用の `*_tmp` を作成します（既存は維持）。 |
| `+preflight` | TD リージョン判定、OAuth（リフレッシュトークン）による認証、ネットワークのタイムゾーン取得、サンプル取得、昨日分のレポートの形式チェック。ログには件数と形式だけを出し、値は出しません。 |
| `+import` | 有効なリソースを1つずつ直列に取得して書き込みます。途中で失敗した場合、既存テーブルは変更されません（swap の前に止まります）。 |

## 重要な仕様

### 日別レポートは「1つの固定レポート」を再利用します
- GAM の REST API には **レポートを削除する手段がありません**。API で作成したレポートは `visibility: HIDDEN` のまま残ります。
- そのため、毎回新しいレポートは作りません。`td_gam_api_import:line_item_daily:<期間>` という表示名のレポートを探し、あればそれを再利用し、なければ初回だけ作成します。
- 期間（`gam.daily.relative_range`）を変えると、その期間用の新しいレポートが1つ増えます。不要になったレポートは UI でも削除できないため、期間は必要なものに絞ってください。

### 期間は相対指定です
- `relative_range` は `LAST_365_DAYS` などの相対指定です。GAM 側がその日の基準で期間を決めます。
- テーブルは、その期間の全件で毎回入れ替わります。期間より古いデータはテーブルから消えます（テーブルの保持期間は `relative_range` と同じです）。
- 期間が長すぎる（例：`ALL_AVAILABLE`）と、レポートの完了に時間がかかります。最大 1 時間待ちます。

### タイムゾーン
- `gam.report_timezone` を空にすると、ネットワークの `timeZone`（`networks.get`）を自動で使います（推奨）。
- 値を入れる場合は、ネットワークのタイムゾーンと一致させてください。一致しないとエラーになります（日付がずれるのを防ぐため）。

### 認証
- OAuth 2.0 のリフレッシュトークン方式です（サービスアカウントの署名は使いません）。
- すべての REST リクエストに `x-goog-user-project` を付けます。`gam.gcp_project_id` に、Ad Manager API を有効にした GCP プロジェクトを指定してください。
- アクセストークンは必要に応じて自動で更新します。401 が返った場合は、1回だけ更新してから失敗します。

## 導入手順

### 1. GCP とOAuth の準備（初回のみ）
1. GCP プロジェクトを用意し、**Google Ad Manager API** を有効にします。
2. OAuth クライアント（種類：デスクトップ アプリ）を作成し、JSON をダウンロードします。
3. 次のスコープでリフレッシュトークンを取得します（`gcloud` を使う例）。
   ```
   gcloud auth application-default login \
     --client-id-file=<ダウンロードしたOAuthクライアントJSON> \
     --scopes=https://www.googleapis.com/auth/admanager,https://www.googleapis.com/auth/cloud-platform
   ```
   完了すると `~/.config/gcloud/application_default_credentials.json` ができます。その中の `client_id` / `client_secret` / `refresh_token` を使います。
   （`gcloud` の挙動は導入時に確認してください。）
4. そのアカウントに、対象のネットワークへのアクセス権があることを GAM 管理画面で確認します。

### 2. 設定
1. `config/params.yml` の `td.database`、`gam.network_code`、`gam.gcp_project_id` を設定します。
2. 取り込み先 DB を作成します（TD コンソールまたは `tdx`）。
3. Secret を登録します（プロジェクトに登録し、値はチャットやリポジトリに書かないでください）。
   - `td.apikey`：この WF を動かす TD アカウントの、DB への書き込みと Trino 参照ができるキー
   - `gam_client_id`、`gam_client_secret`、`gam_refresh_token`：手順 1 で取得した値
4. フォルダで `tdx wf push` を実行します（プロジェクト名は `tdx.json` の `workflow_project`）。

### 3. 確認と本番
1. **まず `write_enabled: false` で実行**します。`NETWORK_OK`、`PREFLIGHT_REPORT yesterday_rows=… shape=ok`、各 `IMPORT_DONE fetched=…` を確認します。
2. `write_enabled: true` に戻して実行し、`TD_WRITE_OK` と件数を確認します。
3. 問題がなければ、dig の `#schedule` を外してスケジュールを有効にします（推奨：日次・早朝）。

## 設定リファレンス（`config/params.yml`）

| キー | 内容 |
|---|---|
| `td.database` | 取り込み先 DB（必須） |
| `td_api_server` | `auto`（推奨）または TD のエンドポイント |
| `write_enabled` | `false` で TD へ書かず、件数と形式だけ確認 |
| `flush_records` | TD へ1バッチで書く最大件数 |
| `gam.network_code` | GAM のネットワークコード（数字、必須） |
| `gam.gcp_project_id` | `x-goog-user-project` に使う GCP プロジェクトID（必須） |
| `gam.report_timezone` | 空＝ネットワークの時間帯（推奨） |
| `gam.include_archived_line_items` | `true`＝アーカイブ済みも含める（日別との結合に必要） |
| `gam.daily.relative_range` | 日別の期間。`YESTERDAY` / `LAST_30_DAYS` / `LAST_90_DAYS` / `LAST_365_DAYS` / `ALL_AVAILABLE` など |
| `targets.line_items` / `orders` / `line_item_daily` | 取り込むかどうか（`true` / `false`） |

## 出力テーブルの例

```sql
-- ライン アイテム別の CTR と視認率（直近30日）
SELECT
  d.line_item_name,
  SUM(d.impressions)                 AS impressions,
  SUM(d.clicks)                      AS clicks,
  SUM(d.clicks) * 1.0 / NULLIF(SUM(d.impressions), 0)           AS ctr,
  SUM(d.viewable_impressions) * 1.0 / NULLIF(SUM(d.measurable_impressions), 0) AS viewable_rate
FROM your_database.gam_line_item_daily d
WHERE TD_INTERVAL(d.time, '-30d', 'JST')
GROUP BY d.line_item_name;

-- ライン アイテムの目標と配信の対比（目標はライン アイテム側）
SELECT l.line_item_name, l.goal_units, l.goal_unit_type, l.rate_amount, l.status
FROM your_database.gam_line_items l
WHERE l.archived = 0;
```

## 管理画面の数値との対応

Ad Manager の管理画面（広告申込情報）に表示される主な項目と、取り込み先の対応は次のとおりです。

| 画面の項目 | 取り込み先 |
|---|---|
| 名前・ID | `gam_line_items.line_item_name` / `line_item_id`（日別は `gam_line_item_daily`） |
| ステータス | `gam_line_items.status` |
| レート（CPM） | `gam_line_items.rate_amount` ＋ `cost_type` |
| 目標（例：125,000 imp保証） | `gam_line_items.goal_units` ＋ `goal_unit_type` |
| インプレッション | `gam_line_item_daily.impressions` |
| クリック数 | `gam_line_item_daily.clicks` |
| クリック率 | `gam_line_item_daily.ctr`（クリック ÷ インプレッション） |
| 配信された視認可能なインプレッション | `gam_line_item_daily.viewable_impressions` |
| 注文ヘッダーの合計（インプレッション・クリック・視認） | `gam_orders.impressions_delivered` / `total_clicks_delivered` / `total_viewable_impressions_delivered` |
| 日間の収益の伸び・ターゲティング状況の棒・プロポーザル | 対応する項目を確認できていないため、対象外です（`raw_json` に含まれる場合があります） |

## ログの見方

```
TD_ENDPOINT https://api.treasuredata.co.jp (database 'xxx' found)
NETWORK_OK timezone=Asia/Tokyo currency=JPY
PREFLIGHT_LINE_ITEMS sample_records=5
PREFLIGHT_REPORT yesterday_rows=120 shape=ok
PREFLIGHT_OK
IMPORT_START resource=line_item_daily table=gam_line_item_daily mode=replace
REPORT_REUSED td_gam_api_import:line_item_daily:LAST_365_DAYS
GAM_RETRY GET networks/<network>/reports/<id>/results/<id>:fetchRows HTTP 503 wait=2s (1/3)
TD_WRITE_OK your_database.gam_line_item_daily_tmp rows=… batch=1
TD_SWAP gam_line_item_daily <-> gam_line_item_daily_tmp (previous snapshot kept in gam_line_item_daily_tmp)
IMPORT_DONE resource=line_item_daily fetched=… written=… mode=replace
```

| メッセージ | 対応 |
|---|---|
| `OAuth token refresh failed: HTTP 400/401` | `gam_client_id` / `gam_client_secret` / `gam_refresh_token` を確認。失効していれば再取得 |
| `GAM GET ...: HTTP 403` | GCP プロジェクトで Ad Manager API が有効か、アカウントにネットワークのアクセス権があるか確認 |
| `differs from the network time zone` | `gam.report_timezone` を空にする |
| `Unrecognized DATE value type` | fetchRows の DATE の形式が想定と違います。`PREFLIGHT_REPORT` で検出されるので、ログを添えて連絡してください |
| `GAM report did not finish within 3600 seconds` | 期間を短くする（例：`LAST_365_DAYS` → `LAST_90_DAYS`） |
| `TD verification mismatch` | 書き込み件数が一致しません。`*_tmp` に残っており、本テーブルは前回のままです。再実行してください |

## 制限と未確認事項

- **実際の GAM API と TD アカウントでは動作を確認していません。** テスト（`tests/`）は、公式ドキュメントに記載された REST v1 の形式に基づくオフラインテストです。導入時は必ず `write_enabled: false` から始めてください。
- 次の点は公式ドキュメントで確認できなかったため、`PREFLIGHT_REPORT` とログで確かめてください。
  - `DATE` 次元の値の形式（文字列 `YYYY-MM-DD` を想定し、ほかの形式も読めるようにしています）
  - レポートの作成・再利用の挙動（同名レポートの扱い）
  - `gcloud` によるリフレッシュトークン取得の手順
- **レポートの削除ができないため**、日別レポートは期間ごとに1つ（HIDDEN）残ります。
- **収益（revenue）の指標は含めていません**。必要なら `DAILY_METRICS` に指標を追加してください（権限と指標名を先に確認してください）。
- 増分取得はしていません。毎回、期間内の全件を取り直します。
- 本 Workflow は、作業用のテーブル（`*_tmp`）を残します。
