# Observation Specification v1.1

> 本仕様書はSHIO.exe観測AIの正式仕様である。v1.0を基礎とし、v1.1で追加・変更された部分のみを記載する。
> v1.0の仕様（イベント定義・分類優先順位・出力形式・学習システム等）は `observation_spec_v1.0.md` に定義されており、v1.1では変更されない。
> v1.1の適用対象は `observations` / `observation_journal` / `observation_snapshots` のスキーマ拡張と、保存時のメタ情報の付与である。

---

## 1. 概要

v1.1では以下の追加を行う。

1. 観測行に「正式な投稿時刻」「日次バケット」「分類失敗コード」「イベントID」を付与する
2. 観測・状態スナップショットをテーブルとして保存する
3. 観測日誌（journal）にメタ情報（生成モデル・生成回数・対象ID範囲など）を付与する
4. 既存DBへは冪等なマイグレーション（`migrate_db`）で適用する

---

## 2. observations テーブル追加カラム

v1.0のカラムに加え、以下が追加される。

| カラム | 型 | デフォルト | 説明 |
|--------|-----|-----------|------|
| post_time_utc | TEXT | NULL | 正式な投稿時刻（UTC, `YYYY-MM-DD HH:MM:SS`） |
| post_date_jst | TEXT | NULL | 観測日（JST日付, `YYYY-MM-DD`）。日次バケットの基準 |
| failure_code | TEXT | 'NONE' | 分類失敗コード（§4参照） |
| event_id | TEXT | 'unknown' | `event_master` の主キー。最終イベントに対応（§5参照） |

`post_date_jst` にはインデックス `idx_obs_post_date_jst` が付与される。

---

## 3. 時刻・日付バケットの基準

### 3.1 正式な投稿時刻（post_time_utc）

- **Nostr観測**: `nostr_created_at`（NostrはUTCで取得される）をそのまま `post_time_utc` として使用する。
- **手動観測**: 観測時刻 `timestamp`（PCローカル時間 = JST +9）をUTCへ変換した値を `post_time_utc` として使用する（9時間減算）。

### 3.2 日次バケット（post_date_jst）

- `post_date_jst` = `post_time_utc` に9時間を加算した日付（JSTの日付）。
- 例: `post_time_utc = '2026-08-16 16:15:41'` → `post_date_jst = '2026-08-17'`。
- **日次の集計・日誌生成は `post_date_jst` で判定する**（`generate_journal` は `date(timestamp)` ではなく `post_date_jst` を参照する）。JSTの 00:00〜08:59 に投稿されたNostr投稿が、UTC基準だと前日に割り当てられる問題を回避する。

### 3.3 バックフィル（既存データ）

- `nostr_created_at` が非空の行: `post_time_utc = nostr_created_at`、`post_date_jst = date(nostr_created_at, '+9 hours')`。
- それ以外の行: `post_time_utc = datetime(timestamp, '-9 hours')`、`post_date_jst = date(timestamp)`。
- 既に `post_time_utc` が設定されている行は変更しない。

---

## 4. failure_code の定義

保存時に観測行の分類失敗を単一のコードで記録する。判定ロジックは `_determine_failure_code(ai_result, ai_enabled)` に集約される。

| コード | 判定条件 | 意味 |
|--------|---------|------|
| NONE | 上記以外 | 正常分類 |
| AI_DISABLED | `ai_result` が得られず、AIが無効 | AI解析を実行していない |
| AI_CALL_ERROR | `ai_result` が得られず、AIが有効（呼び出し例外） | AI呼び出し失敗 |
| JSON_PARSE_ERROR | `ai_result.state == "AI解析失敗"` | AIレスポンスのJSON解析失敗 |
| FIELD_MISSING | `ai_result.state == "フィールド不備"` | イベント情報等の必須フィールド不足 |
| UNKNOWN_EVENT | `ai_result` のイベント名が「未知イベント」 | 分類不能 |
| INVALID_EVENT_NAME | イベント名が `ALLOWED_EVENTS` に存在しない | 不正なイベント名 |
| EMPTY_REASON | `ai_result.reason` が空 | 理由欠落 |
| FALLBACK_USED | `ai_result.state ∈ ("第一候補棄却", "意味あり文章")` | フォールバック分類を使用 |

### 4.1 トリガーによる自動伝播

`observation_analysis` に分析行がINSERTされたとき、トリガー `obs_failure_code_v11` が以下を満たす場合に観測行へ伝播する。

- 観測行の `failure_code` が `'NONE'` である
- `final_result` の `trace.failure_code` が非NULL・非空・`'NONE'` 以外である

これにより、保存時に失敗コードが付与されなかった観測行（旧コードによる挿入等）にも、分析結果から失敗コードが付与される。

### 4.2 過去データの扱い

既存データのバックフィル（`_backfill_failure_code`）は、`observation_analysis.final_result` の `trace.failure_code` が判定できる行のみ更新する。分析行が存在しない既存行（AI無効・AI呼び出し例外等）は遡及判別ができないため変更しない（`'NONE'` のまま）。

---

## 5. event_id（event_master連携）

### 5.1 event_master

イベントのマスタ定義。主キーは `event_id`（TEXT）。

| カラム | 型 | 説明 |
|--------|-----|------|
| event_id | TEXT PK | 機械用ID（例: vocalization, chat, fuel） |
| display_name | TEXT | 表示名（例: 鳴き声, 雑談） |
| description | TEXT | 定義 |
| aliases | TEXT | 別名JSON配列 |
| is_active | INTEGER | 有効フラグ |
| created_at | TEXT | 作成日時 |

### 5.2 観測行への割当

- 保存時に最終イベント名を `get_event_id` で `event_id` に解決し、`observations.event_id` へ保存する。
- 最終イベントの解決順: **`corrected_event` → `ai_event_type` → `event_type`**。
- 解決できない場合は `'unknown'`（未知イベント）のままとする。
- `event_master` への自動追加は行わない。
- 訂正時（`save_correction`）は訂正後イベント名に対応する `event_id` へ更新する。

---

## 6. observation_snapshots テーブル（新規）

観測時の状態・行動のスナップショットを保存する。

| カラム | 型 | 説明 |
|--------|-----|------|
| id | INTEGER PK | 自動採番 |
| observation_id | INTEGER UNIQUE NOT NULL | 対応する観測ID（重複不可） |
| energy | TEXT | 状態スナップショット: energy（high / standard / low / unknown） |
| mood | TEXT | 状態スナップショット: mood（positive / neutral / negative / mixed / unknown） |
| fatigue | TEXT | 状態スナップショット: fatigue（none / mild / severe / unknown） |
| action_type | TEXT | 観測: action_type（eat / game / work / sleep / none） |
| action_status | TEXT | 観測: action_status（completed / desire / ongoing / planned / none） |
| expressed_emotion | TEXT | 観測: expressed_emotion |
| intention | TEXT | 観測: intention |
| time_context | TEXT | 観測: time_context |
| object | TEXT | 観測: 対象物 |
| created_at | TEXT | 保存日時 |

- AI解析結果が **`observation` / `state_snapshot` を出力した場合のみ** 登録する（`INSERT OR IGNORE`、`observation_id` はUNIQUE）。
- 出力がない観測はスナップショットなし（0行）となる。
- 既存データは `_backfill_snapshots` により `final_result` から復元できる行のみ登録する。`raw_response` / `final_result` は変更しない。

---

## 7. observation_journal 追加カラム（journalメタ情報）

v1.0のカラムに加え、以下が追加される。

| カラム | 型 | デフォルト | 説明 |
|--------|-----|-----------|------|
| ai_model | TEXT | '' | 要約生成に使用したモデル |
| prompt_version | TEXT | '' | 要約生成に使用したプロンプトバージョン |
| updated_at | TEXT | '' | 最終更新日時 |
| first_obs_id | INTEGER | 0 | 対象日の先頭観測ID |
| last_obs_id | INTEGER | 0 | 対象日の末尾観測ID |
| generation_count | INTEGER | 1 | 生成回数（再生成で増加） |

- 保存時、AI要約が生成された場合のみ `ai_model` / `prompt_version` に値を記録する（要約が空なら空のまま）。
- `updated_at` は生成・再生成時の日時。
- `first_obs_id` / `last_obs_id` は対象日の観測ID範囲（`post_date_jst` 基準）。
- `generation_count` は既存行の再生成時に `+1` される。
- 過去データのバックフィル（`_backfill_journal_meta`）: `updated_at` は `created_at`、`generation_count` は 1、`first_obs_id` / `last_obs_id` は対象日の観測から算出する。`ai_model` / `prompt_version` は過去に実際に使用したものを確定できないため空のままとする（推測で埋めない）。

---

## 8. migrate_db による冪等マイグレーション

既存DB（v1.0）へ v1.1 を適用する際は `migrate_db(conn)` を実行する。

冪等性の保証:
- カラム追加は `PRAGMA table_info` で存在確認し、**存在しない場合のみ** `ALTER TABLE ADD COLUMN`
- インデックス・テーブル・トリガーは **`IF NOT EXISTS`**
- バックフィルは既存値を変更しない条件付きUPDATE

実行順:
1. `observations` へのカラム追加 + `post_date_jst` インデックス
2. `learning_memory` / `corrections` 等の既存マイグレーション（v1.0からの継続）
3. `observation_journal` へのメタカラム追加
4. `observation_snapshots` テーブル作成
5. `_init_event_master`（マスタ初期化）
6. `_backfill_post_time` / `_backfill_failure_code` / `_backfill_snapshots` / `_backfill_event_id` / `_backfill_journal_meta`
7. トリガー `obs_failure_code_v11` 作成

何度実行しても観測データの件数・内容（`raw_response` / `final_result` を含む）は変更しない。

---

## Version History

### v1.1

- post_time_utc / post_date_jst を追加し、時刻・日次バケットの基準を明文化
- failure_code を追加（分類失敗の記録）
- event_id を追加（event_master 連携）
- observation_snapshots テーブルを追加
- observation_journal にメタ情報（ai_model / prompt_version / updated_at / first_obs_id / last_obs_id / generation_count）を追加
- migrate_db による冪等マイグレーションを導入
- トリガー obs_failure_code_v11 を追加
