# Observation Specification v1.0

> 本仕様書はSHIO.exe観測AIの正式仕様である。
> SHIO.exe は「観測AI」であり、投稿分類AIではない。
> 投稿から対象者の状態を観測し、その観測結果を蓄積し、将来的な状態推論へ繋げることを目的とする。
> v2以降の仕様変更は本仕様書を直接編集せず、新しい仕様書として管理する。

---

## 1. 概要

SHIO.exe は Nostr 投稿を観測し、AI によるイベント分類を行う。
観測結果は SQLite に保存され、ユーザーのフィードバックによる学習が行われる。

## 2. イベント定義

以下の10個のみ使用可。それ以外の名前は認められない。

| No | イベント名 | 定義 | 例 |
|----|-----------|------|-----|
| 1 | 鳴き声 | 意味を持たない発声・鳴き・擬音・SHIO固有の鳴き表現のみ | ぴぽぽわ～、にゃー、うにうに |
| 2 | 遊戯モード | ゲームプレイに関わる行動・意思・募集・予定 | イカやりたい、スプラしよう、APEXやる？ |
| 3 | 燃料補給 | 食事・飲酒の行動 | ご飯食べた、ラーメン |
| 4 | スリープ状態 | 就寝・起床の事実 | 寝る、起きた |
| 5 | 稼働状態（タスク処理中） | 仕事・作業・キャリア活動 | 仕事中、タスクやった |
| 6 | 疲労傾向 | 疲労・眠気の表明 | 眠い、だるい、疲れた |
| 7 | ポジティブ感情表出 | 嬉しい・楽しい等の前向きな感情 | やったー！最高！ |
| 8 | ネガティブ感情表出 | つらい・しんどい等のネガティブな感情 | 最悪だ… |
| 9 | 雑談 | 意味のある文章だが、行動・感情・状態変化を明確には表していない投稿 | 夏かあ、今日は暑い |
| 10 | 未知イベント | 判断不能な場合のみ | — |

## 3. 分類の優先順位

以下の順序で判定する。上位で該当したら下位は見ない。

1. **明確な行動があるか？** → 遊戯モード / 燃料補給 / スリープ状態 / 稼働状態（タスク処理中）
2. **明確な感情表現があるか？** → ポジティブ感情表出 / ネガティブ感情表出
3. **意味のある文章として成立しているか？** → 雑談
4. **発声・鳴き・擬音のみで構成されているか？** → 鳴き声
5. **どれにも該当しない** → 未知イベント

## 4. 絶対ルール

1. primary_event は10個の正確な名前のみ使用すること
2. 「感情系」「感情」「感想」などカテゴリ名として存在しない名前を使わない
3. 出力はJSONのみ。最初の文字{、最後の文字}
4. ゲームタイトル・武器名・プレイ意思・誘い・募集は遊戯モードの重要判断材料
5. 「〜かあ」「〜だなあ」「〜かな」は独り言→雑談。行動にしない
6. 本文に行動根拠がない場合は行動イベントを選択しない
7. 文脈を無視して単語だけで判断しない
8. 根拠のない推測・創作を理由に書かない
9. 食品名があっても本人の飲食とは限らない
10. 単位（cm,kg,円等）は飲食行動ではない
11. 他人・AI・システムについての発言は本人の行動にしない
12. 画像内容を確認できない場合、推測しない

## 5. 出力形式

```json
{
  "primary_event": "分類名",
  "secondary_events": [],
  "state": "状態",
  "confidence": 85,
  "reason": "理由"
}
```

- primary_event: 上記10個の正確な名前
- secondary_events: primary_event以外に該当があれば追記。なければ `[]`
- confidence: 0-100
- reason: 投稿本文の内容に基づく。15文字以内

## 6. 状態（state）

### 6.1 観測軸（observation）

| 軸 | 値候補 |
|----|--------|
| action_type | eat, game, work, sleep, none |
| action_status | completed, desire, ongoing, planned, none |
| time_context | past, present, future, unknown |
| expressed_emotion | positive, neutral, negative, mixed, unknown |
| intention | want, avoid, none, unknown |

### 6.2 状態スナップショット（state_snapshot）

| 軸 | 値候補 |
|----|--------|
| energy | high, standard, low, unknown |
| mood | positive, neutral, negative, mixed, unknown |
| fatigue | none, mild, severe, unknown |

### 6.3 状態変化（state_change）

| 軸 | 値候補 |
|----|--------|
| type | fatigue, mood, energy, motivation |
| delta | increased, decreased, stable |
| strength | mild, medium, strong |

不正値は `unknown` にフォールバックする。

## 7. reason ルール

- 投稿本文の内容に基づいて理由を書く
- 15文字以内
- 投稿本文に含まれる具体的な表現や行動を書く
- 禁止: ルール引用、フォールバック理由、他カテゴリの否定、テンプレ文

## 8. 学習システム

### 8.1 学習ルール（rule）

- ユーザー固有の口癖・言い回し・表現傾向を抽出
- `pattern` / `meaning` / `event` / `state` / `reason` / `confidence` で構成
- `rule_version` でバージョン管理
- フィードバック履歴（最大30件）から AI が提案

### 8.2 学習記憶（memory）

- フィードバック時に自動保存
- phrase + event で重複検出
- confidence は観測回数に応じて増加（最大100）

### 8.3 学習履歴（learn_history）

- ごとに実行記録を保存
- デバッグ・保守用

## 9. テーブル定義

### observations

| カラム | 型 | 説明 |
|--------|-----|------|
| id | INTEGER PK | 自動採番 |
| timestamp | TEXT | 投稿時刻 |
| input_text | TEXT | 投稿本文 |
| event_type | TEXT | 最終分類結果 |
| estimated_state | TEXT | 推定状態 |
| confidence_score | INTEGER | 信頼度 |
| ai_event_type | TEXT | AI元分類 |
| ai_estimated_state | TEXT | AI元状態 |
| ai_confidence | INTEGER | AI信頼度 |
| ai_reasoning | TEXT | AI理由 |
| ai_model | TEXT | 使用モデル |
| secondary_events | TEXT | 副分類JSON |
| prompt_version | TEXT | 観測プロンプトバージョン |

### learning_memory

| カラム | 型 | 説明 |
|--------|-----|------|
| id | INTEGER PK | 自動採番 |
| phrase | TEXT | 投稿テキスト |
| normalized_phrase | TEXT | 正規化済みテキスト |
| event | TEXT | イベント名 |
| state | TEXT | 状態 |
| confidence | INTEGER | 信頼度 |
| count | INTEGER | 観測回数 |
| memory_type | TEXT | example / rule |
| pattern | TEXT | 学習パターン |
| meaning | TEXT | パターンの意味 |
| reason_text | TEXT | 理由 |
| rule_version | TEXT | ルールバージョン |

### learn_history

| カラム | 型 | 説明 |
|--------|-----|------|
| id | INTEGER PK | 自動採番 |
| executed_at | TEXT | 実行日時 |
| rule_version | TEXT | ルールバージョン |
| input_count | INTEGER | 入力件数 |
| raw_response | TEXT | AI生レスポンス |
| json_data | TEXT | JSON抽出後データ |
| ai_generated | INTEGER | AI生成件数 |
| dedup_removed | INTEGER | 重複除去件数 |
| quality_removed | INTEGER | 品質チェック除外件数 |
| saved | INTEGER | 保存件数 |
| elapsed_seconds | REAL | 処理時間 |

## 10. コマンド一覧

### 観測

| コマンド | 説明 |
|----------|------|
| !history | 過去の観測履歴を表示 |
| !fix \<ID\> | 過去の観測を訂正 |
| !journal | 今日の観測日誌を保存 |
| !memory | 過去の観測記憶を確認 |

### フィードバック

| コマンド | 説明 |
|----------|------|
| !feedback | AI観測メモにフィードバックを追加 |
| !feedbacksc type:delta | state_change追加 |

### 振り返り

| コマンド | 説明 |
|----------|------|
| !accuracy | 観測一致率を確認 |
| !reflections | 過去の観測補足履歴を確認 |

### 管理

| コマンド | 説明 |
|----------|------|
| !rules | 蓄積ルールを確認 |
| !learn | 観測経験からルールを更新 |
| !learnlog | 学習実行履歴を確認 |
| !learntest | 学習ロジックの自己診断 |

---

## Version History

### v1.0

- 初版作成
- 観測軸を6分類へ整理
- イベント定義を整理
- 優先順位ルールを明文化
- 複数観測を許可
- AIエラーと未知イベントを分離
