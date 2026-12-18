# td_123formbuilder_import (v2)

123FormBuilder API v2 のフォーム・グループ・ユーザー・回答を Treasure Data へ取り込む Workflow。
旧版（v1）で「APIは動くのにTDにデータが1件も入らない」問題を受けて、全体設計を見直した版です。

## v1で0件になっていた原因（設計上の問題）

| # | 問題 | 結果 |
|---|---|---|
| 1 | Python側のTD書込先 `td_api_server` が **US固定の初期値**。`td_ddl>` は自アカウントのリージョンに自動でテーブルを作る | Tokyoアカウントでは「空テーブルはできる・APIも動く・最後の書込だけ401で失敗」→ 0件 |
| 2 | `td.apikey` が別アカウントのキーでも検知しない | 別アカウント側へ書込 or 失敗。WFのアカウントには0件 |
| 3 | **全件をメモリに集めてから最後に1回だけ書込** | 1フォームの403、429の再試行切れ、形式不一致、タイムアウト、OOMのどれか1つで全体が0件 |
| 4 | 形式チェックが厳格（idなし・空ページ・ページ重複で例外） | APIの軽微な揺れで全体失敗 |
| 5 | 取得0件を「失敗」扱い（groups未使用だと毎回失敗） | 後続が止まる |
| 6 | 毎回 `pip install`（イメージに既にある pandas を別版で上書き） | 起動遅延・依存崩れのリスク |
| 7 | 全件append | 再実行のたびに重複 |
| 8 | JWT期限切れの再ログインなし | 長時間実行の途中で401 |

## v2の設計

```
+create_tables   td_ddl> で4テーブルを作成（既存は維持）
+preflight       ① APIキーが通るTDリージョンを自動判定（td_api_server: auto）
                 ② td_ddl>が作ったテーブルがそのキーで見える＝同一アカウントか確認
                 ③ 123FormBuilderにログインしフォーム件数を取得
+import          forms → groups → users → submissions（params.ymlのtargetsで選択）
```

| テーブル | 書込方式 |
|---|---|
| formbuilder_forms / groups / users | **スナップショット置換**：`<table>_tmp` に全件ロード → 件数照合 → swap。前回分は `<table>_tmp` に残る |
| formbuilder_submissions | **増分追記**：フォームごとに取込済みの最大 `submission_id` より新しい回答だけ追記。フォーム単位で一括書込するため、途中失敗しても次回は続きから（重複なし） |

- 1フォームが失敗しても他のフォームは書き込み、最後にタスクを失敗させる（`fail_on_partial_error`）。
- 列はテーブルごとに固定スキーマ（int / string）。APIの全項目は `raw_json` にも保存。回答本文は `content_json`。
- 429・5xx・通信エラーは最大3回再試行、401は1回だけ再ログイン。ログインそのものは再試行しない（ロック回避）。
- 1ページ件数は既定100。大きいページでHTTP 500が続く場合は件数を半分（最小10）にして同じ位置から再開する（ログ `FB_PAGE_SIZE`）。実環境で `per_page=1000` の `GET /forms` が500になる事例を確認済み。
- `write_enabled: false` で **TDへ書き込まずAPI取得件数だけ確認** できる。
- ランタイムで `pip install` しない（`customscript-python:3.12.11-td4` 同梱の requests / pandas / pytd を使用）。

## 設定

`config/params.yml`

- `td.database`：取り込み先DB（事前作成）
- `td_api_server: auto`（推奨）。固定も可
- `formbuilder_base_url`：EUアカウントは `https://eu-api.123formbuilder.com/v2`
- `targets`：取り込むリソース

Secrets（プロジェクトに登録）：`formbuilder_username` / `formbuilder_password` / `td.apikey`
`td.apikey` は **このWFを動かすTDアカウント** の、DBへの書込とTrino SELECTができるキー。

## ログの見方

```
TD_ENDPOINT https://api.treasuredata.co.jp (database 'xxx' found)
PREFLIGHT_OK td_endpoint=... forms_total=12 write_enabled=True
IMPORT_START resource=submissions ...
FB_FORM 123 new_submissions=40
TD_WRITE_OK xxx.formbuilder_submissions rows=40 batch=1
IMPORT_DONE resource=submissions fetched=40 written=40 failures=0
```

- `PREFLIGHT_FAILED`：メッセージどおりにキー・DB・123FormBuilder認証を修正
- `IMPORT_EMPTY`：APIが0件を返した（APIユーザーの閲覧権限を確認）。テーブルは変更しない
- `IMPORT_PARTIAL_ERROR`：失敗したフォームと理由。それ以外は書込済み

## 導入手順（v1から）

1. `config/params.yml` を設定し、フォルダ一式を `tdx wf push`（プロジェクト名は `tdx.json`）。v1の `td_forms.dig` 等は使わない。
2. まず `write_enabled: false` で実行 → `IMPORT_DONE fetched=` で取得件数を確認。
3. `write_enabled: true` に戻して実行 → `TD_WRITE_OK` と件数を確認。
4. v1が既に `formbuilder_*` テーブルへ書込済みで列型が違う場合は、テーブル名を変えるか空にしてから実行。
5. 問題なければ `schedule` を有効化。

## 制約

- 回答の**編集・削除**は増分では拾えない。必要なら `submissions_mode: full` で作り直し。
- `start_submission_id` がAPIで400になる場合は、全件取得＋ローカルで新規分だけ抽出に自動で切り替える。
- 検証：オフラインのモックテスト（`tests/`、pytd 2.2.0のmsgpack変換を含む）と YAML 構文チェックのみ。実API・実TDでの動作は未確認。

参照：https://www.123formbuilder.com/developer/api-v2/（公開Swagger swagger-4.json）

Generated with Treasure Work.
