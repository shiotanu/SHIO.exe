"""SHIO.exe モデル比較検証ツール

ai_observer.py のプロンプト・JSON抽出・repair処理をそのまま利用し、
llama3.2:3b と LFM2.5-2.6B-GGUF の観察タスク向け出力を比較する。

使い方の例:
    python test_model_compare.py
    python test_model_compare.py --models llama3.2:3b hf.co/LiquidAI/LFM2.5-2.6B-GGUF:Q4_K_M
    python test_model_compare.py --posts "眠い" "ご飯食べた" "スプラやろう"
    python test_model_compare.py --input posts.txt
    python test_model_compare.py --db shio_observation.db --limit 200
    python test_model_compare.py --num-predict 1024 --think false --output result

出力:
    <output>.json  全件の詳細 (raw_response 全文含む)
    <output>.csv   表計算用に平坦化した比較結果
"""

import argparse
import csv
import datetime
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

import ai_observer

DEFAULT_MODELS = [
    "llama3.2:3b",
    "hf.co/LiquidAI/LFM2.5-2.6B-GGUF:Q4_K_M",
]
DEFAULT_HOST = "http://localhost:11434"
DEFAULT_TIMEOUT = 60
DEFAULT_NUM_PREDICT = 512
DEFAULT_TEMPERATURE = 0.0
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_DB = os.path.join(SCRIPT_DIR, "shio_observation.db")

THINK_MARKERS = [
    ("<think", "</think"),
    ("<|thinking|>", "<|/thinking|>"),
    ("<|start_of_think|>", "<|end_of_think|>"),
    ("<|startofthink|>", "<|endofthink|>"),
]


def build_system_prompt(content):
    system_parts = [ai_observer.SYSTEM_PROMPT]
    detected = ai_observer.detect_domain_keywords(content, None)
    if detected:
        lines = ["【参考情報: ドメインキーワード】"]
        for cat, hits in detected.items():
            label = ai_observer.CATEGORY_LABELS.get(cat, cat)
            for h in hits:
                lines.append(f"・{label}: {h}")
        lines.append("最終判断は必ず投稿本文を優先してください。")
        system_parts.append("\n".join(lines))
    system_parts.append(
        "【重要】上記の参考情報は全てあなたの内部知識です。"
        "出力には「投稿:」に続く投稿内容の分析結果（JSON）のみを返してください。"
        "参考情報のテキストをそのままコピーして出力しないでください。"
    )
    return "\n\n".join(system_parts)


def call_ollama(model, system, prompt, host, timeout,
                num_predict, temperature, think, format_json):
    payload = {
        "model": model,
        "system": system,
        "prompt": prompt,
        "stream": False,
        "options": {
            "temperature": temperature,
            "num_predict": num_predict,
        },
    }
    if think is not None:
        payload["think"] = think
    if format_json:
        payload["format"] = "json"
    data_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        host + "/api/generate",
        data=data_bytes,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    start = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as res:
        body = res.read().decode("utf-8")
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    return json.loads(body), elapsed_ms


def detect_think(raw):
    if not raw:
        return False, 0
    for open_marker, close_marker in THINK_MARKERS:
        lo = raw.lower().find(open_marker.lower())
        if lo == -1:
            continue
        lc = raw.lower().find(close_marker.lower(), lo + len(open_marker))
        if lc == -1:
            end = len(raw)
            first_brace = raw.find("{", lo)
            if first_brace != -1:
                end = first_brace
            block = raw[lo:end]
        else:
            block = raw[lo:lc + len(close_marker)]
        return True, len(block)
    return False, 0


def parse_with_tracking(raw, model, content):
    counter = {"repair": 0}
    original = ai_observer._repair_json

    def tracked(text):
        counter["repair"] += 1
        return original(text)

    ai_observer._repair_json = tracked
    try:
        result = ai_observer._parse_response(raw, model, content)
    finally:
        ai_observer._repair_json = original
    json_ok = result.get("state") != "AI解析失敗"
    return {
        "json_ok": json_ok,
        "repair_invoked": counter["repair"] > 0,
        "result": result,
    }


def process_post(model, content, args, index):
    system = build_system_prompt(content)
    prompt = f"投稿: {content}\n\n分類結果:"
    record = {
        "model_name": model,
        "index": index,
        "post": content,
        "json_extract_success": False,
        "repair_count": 0,
        "repair_saved": False,
        "think_detected": False,
        "think_chars": 0,
        "primary_event": None,
        "secondary_events": [],
        "state": None,
        "confidence": None,
        "reason": None,
        "raw_response": "",
        "attempts": 0,
        "retry_used": False,
        "response_time_ms": 0.0,
        "eval_count": 0,
        "prompt_eval_count": 0,
        "total_duration_ms": 0.0,
        "done_reason": "",
        "ollama_error": None,
    }
    max_attempts = 1 + max(0, args.retries)
    for attempt in range(max_attempts):
        try:
            data, elapsed_ms = call_ollama(
                model, system, prompt,
                args.host, args.timeout,
                args.num_predict, args.temperature,
                args.think, args.format_json,
            )
        except urllib.error.HTTPError as e:
            record["ollama_error"] = f"HTTPError {e.code}: {e.reason}"
            if e.code == 404:
                record["ollama_error"] += " (モデルが未導入です。ollama pull してください)"
            break
        except (urllib.error.URLError, OSError, ValueError,
                json.JSONDecodeError) as e:
            record["ollama_error"] = f"{type(e).__name__}: {e}"
            break

        raw = data.get("response", "").strip()
        record["attempts"] += 1
        if attempt > 0:
            record["retry_used"] = True
        record["response_time_ms"] += elapsed_ms
        record["eval_count"] += int(data.get("eval_count", 0) or 0)
        record["prompt_eval_count"] = int(data.get("prompt_eval_count", 0) or 0)
        record["total_duration_ms"] = (data.get("total_duration", 0) or 0) / 1_000_000.0
        record["done_reason"] = data.get("done_reason", "")

        think_detected, think_chars = detect_think(raw)
        thinking_field = data.get("thinking", "")
        if thinking_field:
            think_detected = True
            think_chars = len(thinking_field)
        if think_detected:
            record["think_detected"] = True
            record["think_chars"] = max(record["think_chars"], think_chars)

        parsed = parse_with_tracking(raw, model, content)
        if parsed["repair_invoked"]:
            record["repair_count"] += 1
        if parsed["repair_invoked"] and parsed["json_ok"]:
            record["repair_saved"] = True

        if parsed["json_ok"]:
            result = parsed["result"]
            record["json_extract_success"] = True
            record["primary_event"] = result.get("primary_event") or result.get("event")
            record["secondary_events"] = result.get("secondary_events", [])
            record["state"] = result.get("state")
            record["confidence"] = result.get("confidence")
            record["reason"] = result.get("reason")
            record["raw_response"] = raw
            break
        record["raw_response"] = raw
    return record


def load_posts_from_db(db_path, limit, dedupe):
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT input_text FROM observations "
            "WHERE input_text IS NOT NULL AND TRIM(input_text) != '' "
            "ORDER BY id DESC"
        ).fetchall()
    finally:
        conn.close()
    posts = [r[0] for r in rows]
    if limit:
        posts = posts[:limit]
    if dedupe:
        seen = set()
        deduped = []
        for p in posts:
            if p not in seen:
                seen.add(p)
                deduped.append(p)
        posts = deduped
    return posts


def load_posts_from_file(path):
    posts = []
    with open(path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            posts.append(line)
    return posts


def write_output(records, base_path):
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    if base_path:
        if base_path.lower().endswith(".json"):
            json_path = base_path
            csv_path = base_path[:-5] + ".csv"
        elif base_path.lower().endswith(".csv"):
            csv_path = base_path
            json_path = base_path[:-4] + ".json"
        else:
            json_path = base_path + ".json"
            csv_path = base_path + ".csv"
    else:
        json_path = os.path.join(SCRIPT_DIR, f"model_compare_{ts}.json")
        csv_path = os.path.join(SCRIPT_DIR, f"model_compare_{ts}.csv")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump({"generated_at": ts, "records": records}, f,
                  ensure_ascii=False, indent=2)

    fields = [
        "model_name", "index", "json_extract_success",
        "repair_count", "repair_saved",
        "think_detected", "think_chars",
        "primary_event", "secondary_events", "state", "confidence", "reason",
        "attempts", "retry_used",
        "response_time_ms", "eval_count", "prompt_eval_count",
        "total_duration_ms", "done_reason", "ollama_error",
        "post", "raw_response",
    ]
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for r in records:
            row = dict(r)
            row["secondary_events"] = json.dumps(
                r.get("secondary_events", []), ensure_ascii=False)
            writer.writerow(row)
    return json_path, csv_path


def print_summary(records, models):
    print("=" * 110)
    print("比較サマリー")
    print("=" * 110)
    header = (
        f"{'model':<46} {'件数':>4} {'JSON成功':>7} {'成功率':>7} "
        f"{'repair':>6} {'救済':>4} {'think':>5} {'trunc':>5} "
        f"{'平均応答ms':>9} {'平均eval':>8}"
    )
    print(header)
    print("-" * len(header))
    for model in models:
        recs = [r for r in records if r["model_name"] == model]
        if not recs:
            continue
        n = len(recs)
        ok = sum(1 for r in recs if r["json_extract_success"])
        repair = sum(r["repair_count"] for r in recs)
        saved = sum(1 for r in recs if r["repair_saved"])
        think = sum(1 for r in recs if r["think_detected"])
        trunc = sum(1 for r in recs if r["done_reason"] == "length")
        err = sum(1 for r in recs if r["ollama_error"])
        avg_ms = sum(r["response_time_ms"] for r in recs) / n
        avg_eval = sum(r["eval_count"] for r in recs) / n
        rate = ok / n * 100 if n else 0
        print(
            f"{model:<46} {n:>4} {ok:>7} {rate:>6.1f}% {repair:>6} {saved:>4} "
            f"{think:>5} {trunc:>5} {avg_ms:>9.0f} {avg_eval:>8.0f}"
        )
        if err:
            print(f"  ※ Ollamaエラー {err}件: "
                  f"{next(r['ollama_error'] for r in recs if r['ollama_error'])}")
    print()
    for model in models:
        recs = [r for r in records if r["model_name"] == model]
        if not recs:
            continue
        print(f"--- {model} カテゴリ分布 ---")
        dist = {}
        for r in recs:
            ev = r.get("primary_event") or "(抽出失敗)"
            dist[ev] = dist.get(ev, 0) + 1
        for ev, cnt in sorted(dist.items(), key=lambda x: -x[1]):
            print(f"  {ev:<28} {cnt}")
        print()


def main():
    parser = argparse.ArgumentParser(
        description="SHIO.exe 観察AI用モデル比較ツール",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--models", nargs="+", default=DEFAULT_MODELS,
                        help="比較するOllamaモデル名")
    parser.add_argument("--db", default=DEFAULT_DB,
                        help="過去ログ読み込み元DB")
    parser.add_argument("--input", default=None,
                        help="投稿テキストファイル (1行1投稿, UTF-8, # はコメント)")
    parser.add_argument("--posts", nargs="+", default=None,
                        help="コマンドラインで投稿を直接指定")
    parser.add_argument("--limit", type=int, default=100,
                        help="DB読み込み時の最大投稿数")
    parser.add_argument("--no-dedupe", action="store_true",
                        help="DB読み込み時に重複投稿を除外しない")
    parser.add_argument("--num-predict", type=int, default=DEFAULT_NUM_PREDICT,
                        help="最大生成トークン数")
    parser.add_argument("--temperature", type=float, default=DEFAULT_TEMPERATURE)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    parser.add_argument("--retries", type=int, default=1,
                        help="JSON解析失敗時の再試行回数 (ai_observer.py と同等)")
    parser.add_argument("--think", default=None,
                        help="Ollama think パラメータ (false/true/low/medium/high)。"
                             "未指定時は送信しない (SHIO.exe 本番と同一)")
    parser.add_argument("--format-json", action="store_true",
                        help="Ollama の format: json を有効化 (既定では無効)")
    parser.add_argument("--output", default=None,
                        help="出力ファイルのベースパス (.json/.csv が生成される)")
    parser.add_argument("--no-summary", action="store_true",
                        help="比較サマリーを表示しない")
    args = parser.parse_args()

    if args.posts:
        posts = args.posts
    elif args.input:
        posts = load_posts_from_file(args.input)
    elif os.path.exists(args.db):
        posts = load_posts_from_db(args.db, args.limit, dedupe=not args.no_dedupe)
    else:
        parser.error(
            f"投稿を指定してください (--posts / --input / --db)。"
            f"既定DB {args.db} が存在しません。"
        )

    if not posts:
        print("投稿が0件です。終了します。")
        sys.exit(1)

    think_value = None
    if args.think is not None:
        t = args.think.strip().lower()
        think_value = (t == "true") if t in ("true", "false") else t

    print(f"比較対象モデル: {', '.join(args.models)}")
    print(f"投稿数: {len(posts)} (重複除外: {'ON' if not args.no_dedupe else 'OFF'})")
    print(f"num_predict={args.num_predict} / temperature={args.temperature} "
          f"/ think={think_value} / format_json={args.format_json}")
    print()

    records = []
    for mi, model in enumerate(args.models):
        print(f"[{mi + 1}/{len(args.models)}] {model} を処理中...")
        model_records = []
        for pi, content in enumerate(posts):
            rec = process_post(model, content, args, pi)
            model_records.append(rec)
            if rec["ollama_error"]:
                status = "ERR"
            elif rec["json_extract_success"]:
                status = "OK"
            else:
                status = "FAIL"
            marks = []
            if rec["think_detected"]:
                marks.append("think")
            if rec["repair_saved"]:
                marks.append("repair")
            if rec["ollama_error"]:
                marks.append(rec["ollama_error"])
            print(
                f"  [{pi + 1}/{len(posts)}] {status} "
                f"{rec.get('primary_event') or '':<18} "
                f"{' '.join(marks)} ({rec['response_time_ms']:.0f}ms)"
            )
        records.extend(model_records)
        print()

    json_path, csv_path = write_output(records, args.output)
    print(f"JSON結果: {json_path}")
    print(f"CSV結果:  {csv_path}")
    print()

    if not args.no_summary:
        print_summary(records, args.models)


if __name__ == "__main__":
    main()
