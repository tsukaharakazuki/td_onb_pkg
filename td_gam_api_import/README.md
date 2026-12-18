# td_gam_api_import

任意の REST API（JSON・GET）から取得したデータを Treasure Data のテーブルへ取り込む **汎用 Workflow** です。
`td_123formbuilder_import` と同じ設計（プリフライト → テーブル作成 → 取り込み）で、
API・テーブル・取り込み方法を `config/params.yml` だけで切り替えられるようにしています。

## 特長

- **設定だけで差し替え**：API のベースURL、認証、取得先パス、ページング、取り込み先テーブルは `config/params.yml` で決まります。dig と Python は変更不要です。
- **複数エンドポイント**：`targets` に複数のエンドポイントを定義し、`enabled` で個別に ON/OFF できます（直列実行）。
- **ページング**：なし / ページ番号 / オフセット / カーソル / `Link` ヘッダー（RFC 8288）に対応します。
- **認証**：なし / Bearer / 任意ヘッダー / クエリパラメータ / Basic。秘密情報は Secret `api_secret` に保存します。
- **書き込み方式**：
  - `replace`：毎回スナップショットを作り直す。作成が完了してから本テーブルと入れ替えるので、途中で失敗しても前回分は残ります。
  - `append`：毎回の取得分を追記する（履歴として残す用途）。
- **型衝突を避ける列設計**：`time` 以外の列はすべて文字列です。数値にしたい場合は SQL で `TRY_CAST` します。
- **元データを保存**：レコード全体は `raw_json` 列に入ります。
- **安全な確認**：`write_enabled: false` にすると TD へ書かず、取得件数と列名だけを確認できます。
- **再試行**：429 / 5xx / 通信エラーは最大3回まで再試行します（`Retry-After` 対応）。401 / 403 / 404 は再試行せず即失敗します。
- **ログに値を出さない**：件数・列名・HTTP ステータスだけを出力します。秘密情報は出力前にマスクします。

## 構成

```
td_gam_api_import/
├── td_gam_api_import.dig        # エントリポイント（create_tables → preflight → import）
├── config/
│   └── params.yml           # 設定（取り込み先・API・targets）
├── pyscript/
│   ├── __init__.py
│   └── api2td.py            # 取得・ページング・書き込みの本体
├── tests/
│   └── test_api2td.py       # オフラインのユニットテスト（ネットワーク・TD不要）
├── requirements-dev.txt     # ローカルテスト用（実行時は同梱ライブラリを使用）
├── tdx.json                 # tdx wf push 用のプロジェクト名
└── README.md
```

## 処理の流れ

| タスク | 内容 |
|---|---|
| `+create_tables` | 有効なターゲットごとに `<table>` と `<table>_tmp` を `td_ddl>` で作成します（既存は維持）。 |
| `+preflight` | ① APIキーが通る TD リージョンを自動判定 ② 作成したテーブルがそのキーで見えるか確認（同じアカウントか） ③ 有効な各ターゲットの先頭ページを取得し、列名と件数をログに出力 |
| `+import` | 有効なターゲットを1つずつ取得して書き込みます。`replace` は `<table>_tmp` に書いてから `<table>` と入れ替えます。 |

## 導入手順

1. `config/params.yml` を編集します（`td.database`、`api.base_url`、`api.auth`、`targets`）。
2. 取り込み先 DB を作成します（TD コンソールまたは `tdx` で作成）。
3. Secret を登録します。
   - `td.apikey`：この WF を動かす TD アカウントの、DB への書き込みと Trino 参照ができるキー
   - `api_secret`：API の秘密情報（認証なしでも登録が必要です。値は任意の文字列で構いません）
4. フォルダで `tdx wf push` を実行します（プロジェクト名は `tdx.json` の `workflow_project`）。
5. **まず `write_enabled: false` で実行**し、`PREFLIGHT_TARGET` の列名と `IMPORT_DONE fetched=` の件数を確認します。
6. `write_enabled: true` に戻して実行し、`TD_WRITE_OK` と件数を確認します。
7. 問題がなければ `schedule` を有効にします（dig の `#schedule` を外してください）。

> 注意：`config/params.yml` の値を変えるときは、`-p` で上書きせず必ずファイルを編集して push してください。

## 設定リファレンス

### api

| キー | 内容 |
|---|---|
| `base_url` | `https://` で始まるベースURL。必須 |
| `auth.type` | `none` / `bearer`（Authorization: Bearer） / `header`（`header_name` のヘッダーに入れる） / `query`（`query_param` のパラメータに入れる） / `basic`（`username` ＋ パスワードは api_secret） |
| `timeout_seconds` | 1リクエストのタイムアウト秒数（既定 60） |
| `headers` | 追加の固定ヘッダー（秘密情報は書かないこと） |

### targets（キー = ターゲット名）

| キー | 必須 | 内容 |
|---|---|---|
| `enabled` | はい | `true` / `false`（YAML の真偽値で書く） |
| `path` | はい | `/` で始まるパス。`api.base_url` の後ろに付く |
| `table` | はい | 取り込み先テーブル名（小文字で始まり、小文字・数字・`_`） |
| `write_mode` | いいえ | `replace`（既定） / `append` |
| `records_path` | いいえ | レスポンス内のリストの場所（例：`data`、`result.items`）。トップがリストなら `""` |
| `params` | いいえ | 毎回付けるクエリパラメータ |
| `pagination` | いいえ | 下表。省略時は `type: none` |
| `column_map` | いいえ | 列名の付け替え（例：`{"会員ID": "member_id"}`）。日本語のキーは列名を指定することを推奨します |

### pagination

| `type` | 必要なキー | 動作 |
|---|---|---|
| `none` | なし | 1回だけ取得します |
| `page` | `page_param`、任意で `size_param` / `size` / `start` | ページ番号を増やします。`size_param` を指定した場合、件数が `size` 未満になったら終了します |
| `offset` | `offset_param`、任意で `limit_param` / `size` / `start` | 取得件数の分だけ offset を進めます |
| `cursor` | `cursor_param`、`next_cursor_path` | レスポンス内の `next_cursor_path`（例：`meta.next`）の値を次のリクエストに渡します。同じカーソルが繰り返された場合はエラーになります |
| `link_header` | なし | `Link` ヘッダーの `rel="next"` を追います。別ホストへのリンクは拒否します |

全ページ共通で、1ターゲットあたり最大 10,000 ページまでです。

## 出力テーブル

| 列 | 型 | 内容 |
|---|---|---|
| `time` | int | 取込時刻（UNIX 秒）。元データの日時ではありません |
| `import_run_id` | string | 実行ごとの ID |
| `import_batch` | string | 同じ実行内のバッチ番号 |
| `extracted_at` | string | 取得時刻（ISO 8601） |
| `target_name` | string | ターゲット名 |
| （各フィールド） | string | ネストは `親_子` の列名に展開されます（3階層まで）。配列や深い階層は JSON 文字列 |
| `raw_json` | string | レコード全体の JSON |

列名は小文字の ASCII に正規化します（例：`Customer Name` → `customer_name`）。`time` などの予約名は `src_` を付けます（例：`src_time`）。

### よく使う SQL

```sql
-- append の最新実行分だけを取り出す
SELECT *
FROM your_database.api_sample_posts
WHERE import_run_id = (
  SELECT import_run_id
  FROM your_database.api_sample_posts
  ORDER BY extracted_at DESC
  LIMIT 1
);

-- 文字列の列を数値として扱う
SELECT TRY_CAST(amount AS DOUBLE) AS amount
FROM your_database.api_orders;
```

## ログの見方

```
TD_ENDPOINT https://api.treasuredata.co.jp (database 'xxx' found)
PREFLIGHT_TARGET users first_page_records=10 columns=['id', 'name', 'email', ...]
PREFLIGHT_OK targets=1 write_enabled=True
IMPORT_START target=users table=api_sample_users mode=replace
API_RETRY /users HTTP 429 wait=2s (1/3)
TD_WRITE_START your_database.api_sample_users_tmp rows=10 batch=1 mode=overwrite
TD_WRITE_OK your_database.api_sample_users_tmp rows=10 batch=1
TD_SWAP api_sample_users <-> api_sample_users_tmp (previous snapshot kept in api_sample_users_tmp)
IMPORT_DONE target=users fetched=10 written=10 mode=replace
```

| メッセージ | 対応 |
|---|---|
| `PREFLIGHT` で `No TD region accepted` | `td.apikey` が正しいか、`td.database` が存在するか確認 |
| `not visible` | `td.apikey` が別アカウントのキーの可能性 |
| `API ...: HTTP 401` / `HTTP 403` | `api.auth` と `api_secret` を確認 |
| `records_path ... is not a list` | `records_path` がレスポンス構造と一致しているか確認 |
| `IMPORT_EMPTY` | 0件でした。既存テーブルは変更していません |
| `TD verification mismatch` | 書き込み件数が一致しませんでした。前回分は残っています。再実行してください |

## 制限

- **GET と JSON のみ対応**です。POST や非同期のレポート API（ジョブを作成して結果をポーリングする形式）は対象外です。そのような API は別の WF が必要です。
- **増分取得は未対応**です。毎回全件を取得します。`append` は毎回全件を追記するため、重複は上記の SQL（最新 `import_run_id`）で抽出側で扱ってください。
- **編集・削除の検知はありません**。`replace` は毎回の全件で作り直すため反映されますが、`append` は過去の行を変更しません。
- **列名は ASCII に正規化**します。日本語のキーは `column_map` で列名を指定してください。
- **検証範囲**：オフラインのユニットテスト（`tests/`）と dig の構文確認のみを行っています。実際の API と実際の TD アカウントでの動作は未確認です。導入時は必ず `write_enabled: false` から始めてください。
