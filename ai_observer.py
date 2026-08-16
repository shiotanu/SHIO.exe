"""
AI観測モジュール - SHIO.exe v1.0
Ollamaを利用した投稿内容の状態推定を行う
"""
import json
import logging
import re
import urllib.request
import urllib.error


logger = logging.getLogger("ai_observer")

DEFAULT_MODEL = "llama3.2:3b"
DEFAULT_HOST = "http://localhost:11434"
DEFAULT_TIMEOUT = 60

SYSTEM_PROMPT = (
    "あなたは「SHIO.exe観測員」です。投稿を読みイベントを分類してください。\n"
    "\n"
    "出力は以下のJSONのみ。説明文・テキスト禁止。\n"
    '{"primary_event":"分類名","secondary_events":[],"state":"状態","confidence":85,"reason":"理由"}\n'
    "\n"
    "【許可イベント一覧】次の10個のみ使用可。それ以外の名前は絶対に使わない。\n"
    "1. 鳴き声\n"
    "2. 遊戯モード\n"
    "3. 燃料補給\n"
    "4. スリープ状態\n"
    "5. 稼働状態（タスク処理中）\n"
    "6. 疲労傾向\n"
    "7. ポジティブ感情表出\n"
    "8. ネガティブ感情表出\n"
    "9. 雑談\n"
    "10. 未知イベント\n"
    "\n"
    "【分類の定義】\n"
    "遊戯モード: ゲームプレイに関わる行動・意思・募集・予定\n"
    "  ゲームタイトル・武器名・プレイ意思・誘い・募集・マッチ参加等\n"
    "  例: イカやりたい、スプラしよう、APEXやる？、ポケモンやろう\n"
    "      フィンセント使う、誰か一緒にやる？、潜ります、マッチ行く\n"
    "燃料補給: 食事・飲酒の行動。例: ご飯食べた、ラーメン\n"
    "スリープ状態: 就寝・起床の事実。例: 寝る、起きた\n"
    "稼働状態（タスク処理中）: 仕事・作業・キャリア活動\n"
    "疲労傾向: 疲労・眠気の表明。例: 眠い、だるい、疲れた\n"
    "ポジティブ感情表出: 嬉しい・楽しい等の前向きな感情。例: やったー！最高！\n"
    "ネガティブ感情表出: つらい・しんどい等のネガティブな感情。例: 最悪だ…\n"
    "雑談: 意味のある文章だが、行動・感情・状態変化を明確には表していない投稿\n"
    "  独り言、感想、報告、考え事等\n"
    "  例: 夏かあ、今日は暑い、なんだかなあ、ふむ、なるほど\n"
    "鳴き声: 意味を持たない発声・鳴き・擬音・SHIO固有の鳴き表現のみ\n"
    "  例: ぴよ、ぽわ～、にゃー、てって、うにうに、わん、ﾃｯﾃﾚｰ!\n"
    "  短文だから・意味が曖昧だから鳴き声にはしない\n"
    "未知イベント: 判断不能な場合のみ\n"
    "\n"
    "【イベント分類の優先順位】\n"
    "以下の順序で判定すること。上位で該当したら下位は見ない。\n"
    "\n"
    "① 明確な行動があるか？\n"
    "  ゲーム・食事・睡眠・作業等の行動意思・実行・募集・予定・報告\n"
    "  → 対応する行動イベント（遊戯モード/燃料補給/スリープ状態/稼働状態）\n"
    "\n"
    "② 明確な感情表現があるか？\n"
    "  嬉しい/悲しい/困った/最高/最悪 等\n"
    "  → ポジティブ感情表出 or ネガティブ感情表出\n"
    "\n"
    "③ 意味のある文章として成立しているか？\n"
    "  YES → 雑談\n"
    "\n"
    "④ 発声・鳴き・擬音のみで構成されているか？\n"
    "  YES → 鳴き声\n"
    "  鳴き声は十分な根拠がある場合のみ選択する特殊カテゴリ\n"
    "  他イベントへ分類できる可能性がある場合は通常イベントを優先\n"
    "\n"
    "⑤ どれにも該当しない\n"
    "  → 未知イベント\n"
    "\n"
    "【絶対ルール】\n"
    "1. primary_eventは上記10個の正確な名前のみ使用すること\n"
    "2. 「感情系」「感情」「感想」などカテゴリ名として存在しない名前を使わない\n"
    "3. 出力はJSONのみ。最初の文字{、最後の文字}\n"
    "4. ゲームタイトル・武器名・プレイ意思・誘い・募集は遊戯モードの重要判断材料\n"
    "5. 「〜かあ」「〜だなあ」「〜かな」は独り言→雑談。行動にしない\n"
    "6. 本文に行動根拠がない場合は行動イベントを選択しない\n"
    "7. 文脈を無視して単語だけで判断しない\n"
    "8. 根拠のない推測・創作を理由に書かない\n"
    "9. 食品名があっても本人の飲食とは限らない\n"
    "10. 単位（cm,kg,円等）は飲食行動ではない\n"
    "11. 他人・AI・システムについての発言は本人の行動にしない\n"
    "12. 画像内容を確認できない場合、推測しない\n"
    "\n"
    "secondary_events: primary_event以外に該当があれば追記。なければ[]\n"
    "confidence: 0-100\n"
    "\n"
    "reasonルール:\n"
    "- 投稿本文の内容に基づいて理由を書く\n"
    "- 15文字以内\n"
    "- 投稿本文に含まれる具体的な表現や行動を書く\n"
    "- 禁止: ルール引用、フォールバック理由、他カテゴリの否定、テンプレ文\n"
    "  例（禁止）: 「睡眠の根拠がないため雑談」「改善への感想表現」\n"
    "  例（OK）: 「楽しかったと報告」「相手への問いかけ」「発声表現のみ」\n"
)


# ドメインキーワード辞書: カテゴリごとの固有名詞・コミュニティ用語
# config.jsonで上書き・追加可能
DOMAIN_KEYWORDS = {
    "game": [
        "スプラ", "splatoon",
        "フィンセント", "リッター", "ボールド", "ローラー",
        "スプラチャージャー", "スプラローラー", "スプラシュータ",
        "スプラバケツ", "スプラスコープ",
        "APEX", "エーペックス",
        "ポケモン",
    ],
    "food": [],
    "sleep": [],
    "work": [],
}

CATEGORY_LABELS = {
    "game": "ゲーム関連",
    "food": "食事関連",
    "sleep": "睡眠関連",
    "work": "作業関連",
}


def detect_domain_keywords(content: str, keywords: dict = None) -> dict:
    """投稿本文からドメインキーワードを検出する。

    Returns:
        { "game": ["フィンセント"], ... }  カテゴリごとの検出キーワード
        該当なしの場合は空dict。
    """
    kw = keywords or DOMAIN_KEYWORDS
    detected = {}
    text_lower = content.lower()
    for category, words in kw.items():
        hits = [w for w in words if w.lower() in text_lower]
        if hits:
            detected[category] = hits
    return detected


def analyze(content: str, model: str = None,
            host: str = None, timeout: int = None,
            memory_examples: list = None,
            reflection_memory: list = None,
            keyword_result: dict = None,
            use_memory: bool = True,
            domain_keywords: dict = None) -> dict:
    model = model or DEFAULT_MODEL
    host = host or DEFAULT_HOST
    timeout = timeout or DEFAULT_TIMEOUT

    system_parts = [SYSTEM_PROMPT]

    # ドメインキーワード検出 → 参考情報として追加
    detected = detect_domain_keywords(content, domain_keywords)
    if detected:
        lines = ["【参考情報: ドメインキーワード】"]
        for cat, hits in detected.items():
            label = CATEGORY_LABELS.get(cat, cat)
            for h in hits:
                lines.append(f"・{label}: {h}")
        lines.append("最終判断は必ず投稿本文を優先してください。")
        system_parts.append("\n".join(lines))

    if keyword_result:
        kw_event = keyword_result.get("event", "不明")
        kw_state = keyword_result.get("state", "不明")
        kw_score = keyword_result.get("confidence", keyword_result.get("score", 0))
        system_parts.append(
            "【参考情報: 事前分類】\n"
            "ルールベースの分類結果。最終判断は本文根拠を優先。\n"
            "ただし短文・擬音は重要な手掛かり。\n"
            f"分類: {kw_event} / 状態: {kw_state} / 信頼度: {kw_score}"
        )

    if use_memory and memory_examples:
        lines = [
            "【参考情報: 過去の観測経験】",
            "矛盾する場合は過去より現在を優先。",
        ]
        for m in memory_examples[:5]:
            tag = "【ルール】" if m.get("memory_type") == "rule" else "【観測例】"
            pattern = m.get("pattern", "") or m.get("phrase", "")
            meaning = m.get("meaning", "")
            extra = ""
            if pattern != m.get("phrase", ""):
                extra += f', pattern: "{pattern}"'
            if meaning:
                extra += f', 意味: "{meaning}"'
            lines.append(
                f'{tag} "{m["phrase"]}" → '
                f'event: "{m["event"]}", state: "{m["state"]}"'
                f'{extra}'
                f' (確信度:{m["confidence"]}, 観測回数:{m["count"]})'
            )
        system_parts.append("\n".join(lines))

    if use_memory and reflection_memory:
        lines = [
            "【参考情報: 過去の誤分類】",
            "これらの失敗を参考にしつつ、投稿内容を優先。",
        ]
        for r in reflection_memory[:3]:
            pred_secondary = r.get("predicted_secondary") or ""
            corr_secondary = r.get("corrected_secondary") or ""
            pred_line = f'主分類: {r["predicted_event"]}'
            if pred_secondary:
                pred_line += f'\n  副分類: {pred_secondary}'
            corr_line = f'主分類: {r["corrected_event"]}'
            if corr_secondary:
                corr_line += f'\n  副分類: {corr_secondary}'
            lines.append(
                f'• 投稿: "{r["phrase"]}"\n'
                f'  予測:\n  {pred_line}\n'
                f'  正解:\n  {corr_line}'
            )
            if r.get("reason"):
                lines.append(f'  学び: {r["reason"]}')
        system_parts.append("\n".join(lines))

    system_parts.append(
        "【重要】上記の参考情報は全てあなたの内部知識です。"
        "出力には「投稿:」に続く投稿内容の分析結果（JSON）のみを返してください。"
        "参考情報のテキストをそのままコピーして出力しないでください。"
    )

    effective_system = "\n\n".join(system_parts)
    prompt = f"投稿: {content}\n\n分類結果:"

    payload = json.dumps({
        "model": model,
        "system": effective_system,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": 0.0,
            "num_predict": 512,
        }
    }).encode("utf-8")

    def _call_llm():
        req = urllib.request.Request(
            f"{host}/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as res:
            body = res.read().decode("utf-8")
            data = json.loads(body)
            return data.get("response", "").strip()

    try:
        raw = _call_llm()
        result = _parse_response(raw, model, content)
        # JSON解析失敗時は1回だけ再試行
        if result.get("state") == "AI解析失敗":
            raw = _call_llm()
            result = _parse_response(raw, model, content)
        result["raw_response"] = raw
        return _validate_result(result, content, observation=result.get("observation"))
    except (urllib.error.URLError, urllib.error.HTTPError,
            OSError, json.JSONDecodeError, ValueError) as e:
        return _fallback(model, str(e))


def _validate_result(result: dict, content: str, observation: dict = None) -> dict:
    """検証: AI分類と本文の文脈整合性チェック"""
    event = result.get("primary_event") or result.get("event", "")

    # 鳴き声は既存ロジック維持
    if event == "鳴き声":
        return _validate_vocalization(result, content)

    # 行動ベースイベントの検証
    checks = {
        "燃料補給": _check_food_action,
        "遊戯モード": _check_game_action,
        "スリープ状態": _check_sleep_action,
        "稼働状態（タスク処理中）": _check_work_action,
    }

    if event in checks:
        verdict = checks[event](content, observation)
        _apply_verdict(result, verdict, event)
        return result

    # 感情系・雑談・未知 → 検証なし
    return result


def _validate_vocalization(result: dict, content: str) -> dict:
    """鳴き声の検証: 意味を持つ文章は雑談等へフォールバック"""
    if _has_meaning(content):
        result["confidence"] = 20
        _set_event(result, "雑談")
        result["state"] = "意味あり文章"
        result["reason"] = "意味を持つ文章のため雑談に変更"
    return result


def _has_meaning(content: str) -> bool:
    """投稿が日本語として意味のある文章か判定する。

    文字数ではなく、助詞・活用・感情語・疑問の4要素で判定する。
    1つでも該当すれば意味あり。
    """
    t = content.strip()

    # ① 助詞: 漢字・カタカナを含む文で助詞が使われているか
    has_kanji_katakana = bool(re.search(r'[ァ-ヶー一-龠]', t))
    if has_kanji_katakana:
        if re.search(r'[ぁ-んァ-ヶー一-龠]{1,}[はがをにへでともの][ぁ-んァ-ヶー一-龠]{1,}', t):
            return True
        if re.match(r'^[ぁ-んァ-ヶー一-龠]{1,}[はがをにへでともの]', t):
            return True

    # ② 活用・文末表現
    endings = [
        "たい", "ない", "した", "してる", "する", "しよう", "なる",
        "かな", "かなあ", "かあ", "だな", "だなあ", "ですね", "じゃん",
        "だった", "だったよ", "だったね",
        "ました", "ません", "ですよ", "だよ", "だね",
        "かった", "くて", "して", "いて", "える",
        "たいな", "たいね", "ほしい", "ほしいな",
        "やろう", "やろ",
    ]
    if any(t.endswith(e) for e in endings):
        return True

    # ③ 感情・状態・行動を示す語
    meaning_words = [
        "眠い", "暑い", "寒い", "だるい", "嬉しい", "悲しい",
        "やばい", "すごい", "難しい", "分からない", "わからない",
        "お腹すいた", "腹減った", "喉渇いた",
        "寝る", "起きる", "遊ぶ", "行く", "来る", "見る",
        "食べる", "飲む", "作る", "使う", "待つ",
        "やった", "できた", "終わった", "食べた", "飲んだ",
        "助かった", "大丈夫", "心配", "寂しい", "楽しい",
        "つまらない", "腹立つ", "イライラ", "むかつく",
        "最高", "最悪", "ひどい", "やる気", "干上がった",
    ]
    if any(w in t for w in meaning_words):
        return True

    # ④ 疑問・問いかけ
    if "？" in t or "?" in t:
        return True
    question_words = ["どう", "なんで", "いつ", "どこ", "だれ", "誰",
                      "何", "なぜ", "どの", "どうして", "どうすれば"]
    if any(q in t for q in question_words):
        return True

    # ⑤ 感嘆詞・相槌（意味を持つ短い表現）
    interjections = [
        "ふむ", "なるほど", "そうですね", "まじで", "マジで",
        "ほんと", "本と", "ありがたい", "すごいね",
        "そうか", "そうなんだ", "そうだった", "そうなのか",
    ]
    if t in interjections or any(t == i for i in interjections):
        return True

    return False


# --- 行動ベースイベント検証 ---

def _check_food_action(content: str, observation: dict = None) -> str:
    """燃料補給: observation 第一根拠 + 本文矛盾チェック / Phase 1 フォールバック"""
    if observation:
        at = observation.get("action_type", "none")
        ast = observation.get("action_status", "none")
        tc = observation.get("time_context", "unknown")

        if at == "eat" and ast == "completed" and tc == "past":
            # 本文に飲食行動の動詞があるか確認（矛盾チェック）
            food_action = ["食べた", "食った", "飲んだ", "頂いた",
                           "食べてきた", "食べていた", "飲んでいた",
                           "摂取", "注文した", "頼んだ"]
            if any(kw in content for kw in food_action):
                return "pass"
            # 矛盾: completed とあるが本文に行動動詞なし → soft
            return "soft"
        if at == "eat" and ast in ("ongoing",):
            return "pass"
        if at == "eat" and ast in ("desire", "planned"):
            return "soft"
        if at != "eat":
            return "hard"

    # Phase 1 フォールバック: キーワード検証
    food_action = [
        "食べた", "食った", "飲んだ", "頂いた",
        "食べてきた", "食べていた", "飲んでいた",
        "摂取", "注文した", "頼んだ",
    ]
    food_object = [
        "ご飯", "飯", "ランチ", "晩飯", "朝飯", "弁当",
        "ラーメン", "カレー", "寿司", "餃子", "肉", "魚",
        "パン", "コーヒー", "茶", "酒", "ビール",
        "スイーツ", "スムージー", "ジュース", "ドリンク",
        "マンゴー", "オレンジ",
    ]
    has_action = any(kw in content for kw in food_action)
    has_object = any(kw in content for kw in food_object)

    if has_action and has_object:
        return "pass"
    if has_object:
        return "soft"
    return "hard"


def _check_game_action(content: str, observation: dict = None) -> str:
    """遊戯モード: observation 第一根拠 + 本文矛盾チェック / Phase 1 フォールバック"""
    if observation:
        at = observation.get("action_type", "none")
        ast = observation.get("action_status", "none")

        if at == "game" and ast in ("completed", "ongoing"):
            return "pass"
        if at == "game" and ast in ("desire", "planned"):
            return "soft"
        if at != "game":
            return "hard"

    # Phase 1 フォールバック
    game_action = [
        "プレイ", "プレイした", "プレイ中", "やった", "やっている",
        "起動した", "起動", "クリアした", "攻略",
        "セーブ", "ロード", "ゲームした",
    ]
    game_object = [
        "ゲーム", "PS5", "Switch", "Steam", "Apex",
        "FF14", "Valorant", "Minecraft",
    ]
    has_action = any(kw in content for kw in game_action)
    has_object = any(kw in content for kw in game_object)

    if has_action and has_object:
        return "pass"
    if has_object:
        return "soft"
    return "hard"


def _check_sleep_action(content: str, observation: dict = None) -> str:
    """スリープ状態: observation 第一根拠 + 本文矛盾チェック / Phase 1 フォールバック

    睡眠は対象物イベントではなく状態変化イベントのため、
    食事・ゲームとは判定基準が異なる。
    「寝た」「起きた」のような行動（状態変化）があれば pass とし、
    「眠い」「寝たい」のような感情表現のみを soft とする。
    """
    if observation:
        at = observation.get("action_type", "none")
        ast = observation.get("action_status", "none")

        if at == "sleep" and ast in ("completed", "ongoing"):
            return "pass"
        if at == "sleep" and ast in ("desire",):
            return "soft"
        if at != "sleep":
            return "hard"

    # Phase 1 フォールバック
    sleep_action = [
        "寝た", "寝ました", "起きた", "起きた",
        "就寝", "起床", "寝坊", "布団に入った",
        "目が覚めた", "眠れた",
    ]
    sleep_object = [
        "眠い", "寝たい", "眠たい", "ねむい",
        "起きない", "朝が苦手", "寝落ち",
    ]
    has_action = any(kw in content for kw in sleep_action)
    has_object = any(kw in content for kw in sleep_object)

    if has_action:
        return "pass"
    if has_object:
        return "soft"
    return "hard"


def _check_work_action(content: str, observation: dict = None) -> str:
    """稼働状態: observation 第一根拠 + 本文矛盾チェック / Phase 1 フォールバック"""
    if observation:
        at = observation.get("action_type", "none")
        ast = observation.get("action_status", "none")

        if at == "work" and ast in ("completed", "ongoing"):
            return "pass"
        if at == "work" and ast in ("desire", "planned"):
            return "soft"
        if at != "work":
            return "hard"

    # Phase 1 フォールバック
    work_action = [
        "作業した", "対応した", "開発した", "コードを書いた",
        "実装した", "デバッグした", "修正した",
        "会議した", "勤務した",
    ]
    work_object = [
        "仕事", "タスク", "会議", "案件", "業務",
        "転職", "求人", "面接", "シフト",
        "職種", "参画先",
    ]
    has_action = any(kw in content for kw in work_action)
    has_object = any(kw in content for kw in work_object)

    if has_action:
        return "pass"
    if has_object:
        return "soft"
    return "hard"


# --- 判定適用 ---

_SOFT_REASONS = {
    "燃料補給":             "食関連語を検出したが飲食行動は確認できず",
    "遊戯モード":           "ゲーム関連語を検出したがプレイ行動は確認できず",
    "スリープ状態":         "睡眠関連語を検出したが睡眠行動は確認できず",
    "稼働状態（タスク処理中）": "作業関連語を検出したが作業行動は確認できず",
}

_HARD_REASONS = {
    "燃料補給":             "飲食行動の根拠がないため「{fallback}」にフォールバック",
    "遊戯モード":           "プレイ行動の根拠がないため「{fallback}」にフォールバック",
    "スリープ状態":         "睡眠行動の根拠がないため「{fallback}」にフォールバック",
    "稼働状態（タスク処理中）": "作業行動の根拠がないため「{fallback}」にフォールバック",
}


def _apply_verdict(result: dict, verdict: str, event: str) -> None:
    """判定結果を result に直接適用する。"""
    if verdict == "pass":
        return

    if verdict == "soft":
        result["confidence"] = min(result.get("confidence", 50), 30)
        reason_prefix = _SOFT_REASONS.get(event, "関連語はあるが行動表現なし")
        result["reason"] = reason_prefix + "。" + result.get("reason", "")
        return

    # hard: secondary → 雑談 → 未知 の順にフォールバック
    fallback = "未知イベント"
    secondary = result.get("secondary_events", [])
    if secondary:
        fallback = secondary[0]
    elif "雑談" in ALLOWED_EVENTS:
        fallback = "雑談"

    _set_event(result, fallback)
    result["confidence"] = 15
    result["state"] = "第一候補棄却"
    reason_template = _HARD_REASONS.get(event, "行動表現がないため「{fallback}」にフォールバック")
    result["reason"] = reason_template.format(fallback=fallback)


def _set_event(result: dict, event: str):
    """Set primary_event, clearing secondary_events."""
    if "primary_event" in result:
        result["primary_event"] = event
        result["secondary_events"] = []
    else:
        result["event"] = event


ALLOWED_EVENTS = [
    "鳴き声", "遊戯モード", "燃料補給", "スリープ状態",
    "稼働状態（タスク処理中）", "疲労傾向",
    "ポジティブ感情表出", "ネガティブ感情表出",
    "雑談", "未知イベント",
]

# observation / state_snapshot の値検証用
VALID_ACTION_TYPES = {"eat", "game", "work", "sleep", "none"}
VALID_ACTION_STATUSES = {"completed", "desire", "ongoing", "planned", "none"}
VALID_TIME_CONTEXTS = {"past", "present", "future", "unknown"}
VALID_EXPRESSED_EMOTIONS = {"positive", "neutral", "negative", "mixed", "unknown"}
VALID_INTENTIONS = {"want", "avoid", "none", "unknown"}
VALID_ENERGIES = {"high", "standard", "low", "unknown"}
VALID_MOODS = {"positive", "neutral", "negative", "mixed", "unknown"}
VALID_FATIGUES = {"none", "mild", "severe", "unknown"}


def _extract_observation(parsed: dict) -> dict | None:
    """AI応答から observation を抽出する。不正値は unknown にフォールバック。"""
    obs = parsed.get("observation")
    if not isinstance(obs, dict):
        return None

    def _safe(val, valid_set):
        return val if isinstance(val, str) and val in valid_set else "unknown"

    return {
        "action_type": _safe(obs.get("action_type"), VALID_ACTION_TYPES),
        "action_status": _safe(obs.get("action_status"), VALID_ACTION_STATUSES),
        "object": obs.get("object") if isinstance(obs.get("object"), str) else None,
        "time_context": _safe(obs.get("time_context"), VALID_TIME_CONTEXTS),
        "expressed_emotion": _safe(obs.get("expressed_emotion"), VALID_EXPRESSED_EMOTIONS),
        "intention": _safe(obs.get("intention"), VALID_INTENTIONS),
    }


def _extract_state_snapshot(parsed: dict) -> dict | None:
    """AI応答から state_snapshot を抽出する。不正値は unknown にフォールバック。"""
    ss = parsed.get("state_snapshot")
    if not isinstance(ss, dict):
        return None

    def _safe(val, valid_set):
        return val if isinstance(val, str) and val in valid_set else "unknown"

    return {
        "energy": _safe(ss.get("energy"), VALID_ENERGIES),
        "mood": _safe(ss.get("mood"), VALID_MOODS),
        "fatigue": _safe(ss.get("fatigue"), VALID_FATIGUES),
    }


# state_change の値検証用
VALID_STATE_TYPES = {"fatigue", "mood", "energy", "motivation"}
VALID_DELTAS = {"increased", "decreased", "stable"}
VALID_STRENGTHS = {"mild", "medium", "strong"}


def _extract_state_changes(parsed: dict) -> list:
    """AI応答から state_change 配列を抽出する。不正値はスキップ。"""
    sc = parsed.get("state_change")
    if not isinstance(sc, list):
        return []

    def _safe(val, valid_set):
        return val if isinstance(val, str) and val in valid_set else None

    result = []
    for item in sc:
        if not isinstance(item, dict):
            continue
        stype = _safe(item.get("type"), VALID_STATE_TYPES)
        delta = _safe(item.get("delta"), VALID_DELTAS)
        if not stype or not delta:
            continue
        entry = {
            "type": stype,
            "delta": delta,
            "strength": _safe(item.get("strength"), VALID_STRENGTHS) or "medium",
            "time_context": _safe(item.get("time_context"), VALID_TIME_CONTEXTS) or "unknown",
            "relative_time": item.get("relative_time") if isinstance(item.get("relative_time"), str) else None,
            "evidence": item.get("evidence") if isinstance(item.get("evidence"), str) else "",
        }
        result.append(entry)
    return result


def _dedup_state_changes(changes: list) -> list:
    """同一 observation_id 内での重複除去。判定キー: type + delta + time_context + evidence。"""
    seen = set()
    deduped = []
    for c in changes:
        key = (c["type"], c["delta"], c["time_context"], c["evidence"])
        if key not in seen:
            seen.add(key)
            deduped.append(c)
    return deduped


def _truthy(val) -> bool:
    """Check if a JSON value is truthy (non-null, non-empty)."""
    if val is None:
        return False
    if isinstance(val, (list, dict)):
        return len(val) > 0
    if isinstance(val, str):
        return len(val.strip()) > 0
    return bool(val)


def _extract_event_from_json(parsed: dict) -> str | None:
    # primary_event（新形式）を最優先で確認する
    # ALLOWED_EVENTS内ならそのまま返し、外の場合は生の文字列を記録しておく
    primary_raw = None
    val = parsed.get("primary_event")
    if isinstance(val, str) and val.strip():
        event = val.strip()
        if event in ALLOWED_EVENTS:
            return event
        primary_raw = event

    # 後方互換キー
    for key in ("event", "分類名", "status", "event_type"):
        val = parsed.get(key)
        if isinstance(val, str) and val.strip():
            event = val.strip()
            if event in ALLOWED_EVENTS:
                return event
            if primary_raw is None:
                primary_raw = event

    # 有効なイベントが見つからない場合、state/emotion フィールドを確認
    # （モデルがカテゴリ名を state に置くことがある）
    for key in ("state", "状態", "emotion", "category"):
        val = parsed.get(key)
        if isinstance(val, str):
            for ev in ALLOWED_EVENTS:
                if ev in val:
                    return ev

    # ALLOWED_EVENTS がキーになっている場合
    best_key = None
    best_order = len(ALLOWED_EVENTS)
    for key in parsed:
        if key in ALLOWED_EVENTS and _truthy(parsed[key]):
            order = ALLOWED_EVENTS.index(key)
            if order < best_order:
                best_order = order
                best_key = key
    if best_key:
        return best_key

    # 有効なイベント名が得られなかった場合でも、イベント名らしき文字列があれば返す。
    # 非ALLOWED_EVENTS名は _build_result() 内の _normalize_unknown_event() で正規化される。
    return primary_raw


def _extract_secondary_events(parsed: dict) -> list:
    """Extract secondary_events from AI response (new format)."""
    se = parsed.get("secondary_events", [])
    if not isinstance(se, list):
        return []
    result = []
    for ev in se:
        if isinstance(ev, str) and ev.strip() in ALLOWED_EVENTS:
            result.append(ev.strip())
    return result


def _extract_self_review(parsed: dict) -> dict:
    sr = parsed.get("self_review", {})
    if not isinstance(sr, dict):
        sr = {}
    return {
        "uncertain": bool(sr.get("uncertain", False)),
        "alternative_event": sr.get("alternative_event") if isinstance(sr.get("alternative_event"), str) else None,
        "note": sr.get("note") if isinstance(sr.get("note"), str) else "",
    }


_REASON_BAD_PATTERNS = [
    "ルール", "フォールバック", "分類", "長文", "根拠がない",
    "ため雑談", "ため『", "にフォールバック", "に変更",
    "不是", "没有", "rule", "fallback",
]

_REASON_TEMPLATE_PATTERNS = [
    "改善への感想表現", "感想表現", "感想です",
]


def _clean_reason(reason: str, event: str) -> str:
    r = reason.strip()
    if not r or len(r) > 30:
        return ""
    for pat in _REASON_BAD_PATTERNS:
        if pat in r:
            return ""
    return r


def _normalize_unknown_event(raw_event: str, content: str) -> str:
    """存在しないカテゴリ名を正規化する。

    - 感情系 → テキストから正/負を判断してポジティブ/ネガティブ感情表出
    - その他 → 未知イベント
    """
    if raw_event in ALLOWED_EVENTS:
        return raw_event

    emotion_keywords = ["感情", "感想", "気持ち",
                        "嬉しい", "楽しい", "悲しい", "つらい", "辛い", "悔しい"]
    is_emotion_related = any(kw in raw_event for kw in emotion_keywords)

    if is_emotion_related:
        positive = ["嬉しい", "楽しい", "良い", "満足", "感謝",
                    "やった", "最高", "ワクワク", "嬉し"]
        negative = ["悲しい", "つらい", "辛い", "悔しい", "嫌",
                    "しんどい", "苦しい", "イライラ", "不安"]
        if any(kw in content for kw in positive):
            return "ポジティブ感情表出"
        if any(kw in content for kw in negative):
            return "ネガティブ感情表出"
        return "未知イベント"

    return "未知イベント"


def _is_template_reason(reason: str, content: str) -> bool:
    """投稿内容と無関係なテンプレート的なreasonを検出する。"""
    if not reason:
        return False
    for pat in _REASON_TEMPLATE_PATTERNS:
        if pat in reason:
            return True
    return False


def _repair_json(text: str) -> str:
    """不完全なJSONを修復する。LLMレスポンスの途中終了等に対応。"""
    t = text.strip()

    # Markdownコードブロック除去
    if "```" in t:
        lines = t.split("\n")
        lines = [l for l in lines if not l.strip().startswith("```")]
        t = "\n".join(lines)

    # 先頭の非JSON部分除去
    idx = t.find("{")
    if idx == -1:
        return t
    t = t[idx:]

    # 末尾の非JSON部分除去（最後の } 以降を削除）
    last_brace = t.rfind("}")
    if last_brace != -1 and last_brace < len(t) - 1:
        t = t[:last_brace + 1]

    # 末尾カンマ除去: ,} → } および ,] → ]
    t = re.sub(r',\s*([}\]])', r'\1', t)

    # 末尾が文字列の途中で切れている場合（"key": "value" の途中）
    # 未閉じの " を補完
    in_string = False
    escape = False
    for ch in t:
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
    if in_string:
        t += '"'

    # 文字列の途中（コロンの直後）で切れている場合: "key": → "key": ""
    if re.search(r':\s*$', t):
        t += ' ""'

    # カンマ不足の修復: "value""key" → "value", "key"
    # 文字列の閉じ " の次が空白を経て " で始まる場合
    t = re.sub(r'"\s*\n?\s*"(?=[a-zA-Z_])', '", "', t)

    # 未閉じの {} / [] を補完
    opens = []
    in_str = False
    esc = False
    for ch in t:
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch in "{[":
            opens.append(ch)
        elif ch == "}":
            if opens and opens[-1] == "{":
                opens.pop()
        elif ch == "]":
            if opens and opens[-1] == "[":
                opens.pop()

    closer_map = {"{": "}", "[": "]"}
    for op in reversed(opens):
        t += closer_map.get(op, "")

    return t


def _build_result(parsed: dict, model: str, content: str) -> dict:
    """パース済みJSON dictから最終結果dictを構築する。"""
    event = _extract_event_from_json(parsed)
    if not event:
        return None
    state = str(parsed.get("state", parsed.get("状態", parsed.get("emotion", ""))))
    raw_conf = parsed.get("confidence", 50)
    try:
        conf = int(raw_conf)
    except (ValueError, TypeError):
        conf = 50
    conf = max(0, min(100, conf))
    reason = str(parsed.get("reason", parsed.get("reasoning", "")))
    secondary = _extract_secondary_events(parsed)

    # 非ALLOWED_EVENTS名はここで正規化する（例: "借金" → "未知イベント"）
    original_event = event
    event = _normalize_unknown_event(event, content)
    normalized_from = None
    if event != original_event:
        normalized_from = original_event
        if event == "未知イベント":
            logger.debug("未知イベント: %s", original_event)
        else:
            logger.debug("イベント名を正規化: %s → %s", original_event, event)
    reason = _clean_reason(reason, event)
    if _is_template_reason(reason, content):
        reason = ""

    if event == "鳴き声":
        reason = "発声表現のみのため"
        if conf < 80:
            conf = 80
    elif not reason:
        reason = "投稿内容に基づく分類"

    result = {"primary_event": event, "secondary_events": secondary,
              "state": state, "confidence": conf, "reason": reason, "model": model}
    result["event"] = event
    # 非ALLOWED名由来の正規化結果であることを _parse_response() へ伝える内部マーカー
    if normalized_from:
        result["_normalized_from"] = normalized_from
    return result


def _looks_truncated(text: str) -> bool:
    """JSONレスポンスが構造的に途中で切れているかを判定する。

    閉じ括弧不足・未閉じ文字列・末尾が途中で終わる構造を検出する。
    キー名の未クォート等の「切れていないが壊れたJSON」は対象外。
    """
    t = text.rstrip()
    if not t:
        return False

    in_str = False
    esc = False
    depth = 0
    for ch in t:
        if esc:
            esc = False
            continue
        if ch == "\\":
            esc = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1

    # 閉じ括弧が不足している
    if depth > 0:
        return True
    # 文字列が閉じていない
    if in_str:
        return True
    # 末尾が途中（オブジェクト/配列/カンマ/コロン/文字列リテラル）で終わっている
    if t[-1] in ("{", "[", ",", ":", '"'):
        return True
    return False


def _parse_response(raw: str, model: str, content: str = "") -> dict:
    text = raw.strip()

    # 先頭の非JSON部分（参考情報テキスト等）を除去
    first_brace = text.find("{")
    if first_brace == -1:
        return _fallback(model, "JSONブロックが見つかりません")
    text = text[first_brace:]

    # ネスト対応で最後の有効なJSONオブジェクトを抽出
    # 非ALLOWED_EVENTS名由来の正規化結果（_normalized_from 付き）は控えとし、
    # より確度の高い（ALLOWED_EVENTS内の）イベントを持つオブジェクトを優先する。
    valid_parsed = None
    normalized_result = None
    for end in range(len(text) - 1, -1, -1):
        if text[end] != "}":
            continue
        depth = 0
        valid = False
        for i in range(end, -1, -1):
            if text[i] == "}":
                depth += 1
            elif text[i] == "{":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(text[i:end + 1])
                        valid = True
                        break
                    except json.JSONDecodeError:
                        break
        if valid:
            if valid_parsed is None:
                valid_parsed = parsed
            result = _build_result(parsed, model, content)
            if result:
                normalized_from = result.pop("_normalized_from", None)
                if normalized_from is None:
                    return result
                if normalized_result is None:
                    normalized_result = result

    if normalized_result is not None:
        return normalized_result

    # 有効なJSONオブジェクトは抽出できたが、必須フィールド（イベント情報）が不足している
    if valid_parsed is not None:
        return _fallback(model, "JSONフィールド不備: primary_event等のイベント情報が含まれていません",
                         state="フィールド不備")

    # --- 通常パース失敗: JSON修復を試行 ---
    repaired = _repair_json(text)
    if repaired != text:
        try:
            parsed = json.loads(repaired)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            result = _build_result(parsed, model, content)
            if result:
                result.pop("_normalized_from", None)
                return result
            return _fallback(model, "JSONフィールド不備: primary_event等のイベント情報が含まれていません",
                             state="フィールド不備")

    # JSON解析失敗: 構造的に途中で切れたJSONの場合のみ切断ヒントを付与する
    truncation_hint = ""
    if _looks_truncated(text):
        truncation_hint = " (レスポンスが途中で切れている可能性があります)"

    preview = text[:100] + ("..." if len(text) > 100 else "")
    return _fallback(model, f"JSON解析失敗{truncation_hint}: {preview}")


def _fallback(model: str, error: str, state: str = "AI解析失敗") -> dict:
    return {
        "primary_event": "未知イベント",
        "secondary_events": [],
        "event": "未知イベント",
        "state": state,
        "confidence": 0,
        "reason": f"AI解析エラー: {error}",
        "model": model,
        "raw_response": "",
    }
