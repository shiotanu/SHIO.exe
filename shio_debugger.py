# -*- coding: utf-8 -*-
"""
SHIO.exe Debugger v1.0 - 対象ユーザーSHIO.exeの生態観察プログラム
動作要件: Python 3.6+ / websockets / SQLite使用
"""

import sqlite3
import re
import json
import datetime
import threading
import sys
import logging
import urllib.request
import urllib.error
from pathlib import Path

try:
    import msvcrt
except ImportError:
    msvcrt = None

from nostr_observer import NostrObserver
from ai_observer import analyze as ai_analyze, ALLOWED_EVENTS, DOMAIN_KEYWORDS as DEFAULT_DOMAIN_KEYWORDS, detect_domain_keywords


DB_PATH = Path(__file__).parent / "shio_observation.db"
LOG_DIR = Path(__file__).parent / "logs"
PROMPT_VERSION = "v1.0"
ANALYSIS_VERSION = "v1.0"
RULE_VERSION = "v1.0"
KEYWORD_VERSION = "v1.0"
JST_OFFSET_HOURS = 9
JOURNAL_PROMPT_VERSION = "v1.0"
_log_file = None


def _init_log():
    global _log_file
    try:
        LOG_DIR.mkdir(exist_ok=True)
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        log_path = LOG_DIR / f"{today}.log"
        _log_file = open(log_path, "a", encoding="utf-8")
    except OSError:
        _log_file = None
    _wire_ai_logger()


def _wire_ai_logger():
    """ai_observer のDEBUGログ（例: 「未知イベント: 借金」）を日次ログファイルへ出力する。"""
    if not _log_file:
        return
    logger = logging.getLogger("ai_observer")
    logger.setLevel(logging.DEBUG)
    if not logger.handlers:
        handler = logging.StreamHandler(_log_file)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.propagate = False


def log(msg: str):
    print(msg)
    if _log_file:
        try:
            _log_file.write(msg + "\n")
            _log_file.flush()
        except OSError:
            pass


def get_db_conn() -> sqlite3.Connection:
    return sqlite3.connect(str(DB_PATH))

# イベント種別ごとの信頼度スコア（0-100）
CONFIDENCE_MAP = {
    "鳴き声": 65,
    "遊戯モード": 85,
    "燃料補給": 85,
    "スリープ状態": 90,
    "稼働状態（タスク処理中）": 70,
    "ポジティブ感情表出": 60,
    "ネガティブ感情表出": 60,
    "定形コミュニケーション": 90,
    "短縮反応": 30,
    "未知イベント": 15,
}

SLEEP_THRESHOLD_SEC = 1800  # 30分以上無入力→スリープ候補

# state_change の候補一覧（訂正UI用）
STATE_CHANGE_CANDIDATES = [
    ("fatigue", "疲労"),
    ("mood", "気分"),
    ("energy", "エネルギー"),
    ("motivation", "意欲"),
]
STATE_DELTA_CANDIDATES = ["increased", "decreased", "stable"]
STATE_DELTA_LABELS = {"increased": "↑上昇", "decreased": "↓低下", "stable": "→維持"}

# SHIO語 鳴き声パターン（search-based）
SHIO_VOCAL_RE = re.compile(
    r'(?:'
    r'うにうに|うにゃうにゃ|うにゃぴうにゃぴ|'
    r'う[～~〜]+に(?:うに[～~〜]*)?|'
    r'う[～~〜]+ん(?:ち|う?[～~〜]+ん)|'
    r'あ[～~〜]うに[ゃぁぴ]*うに[ゃぁぴ]*|'
    r'ぽわ[～ー〜]|'
    r'(?:ぶおん|ﾌﾞｵﾝ){2,}|'
    r'たんたかたんたん|'
    r'あた{4,}|'
    r'おわあ{2,}|'
    r'ぁぇ[～ー〜]|'
    r'ﾄｩﾝｸ'
    r')'
)


def confidence_label(score: int) -> str:
    if score >= 90:
        return "高"
    elif score >= 70:
        return "やや高"
    elif score >= 40:
        return "中"
    elif score >= 20:
        return "やや低"
    else:
        return "低"


def format_elapsed(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}秒"
    elif seconds < 3600:
        return f"{int(seconds // 60)}分{int(seconds % 60)}秒"
    else:
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        return f"{h}時間{m}分"


def _to_utc_from_jst(local_jst_str: str) -> str:
    """JSTローカル観測時刻文字列(%Y-%m-%d %H:%M:%S)をUTC文字列へ変換する。

    PCのローカルタイムゾーンがJST(+9)である前提のフォールバック変換。
    """
    dt = datetime.datetime.strptime(local_jst_str, "%Y-%m-%d %H:%M:%S")
    return (dt - datetime.timedelta(hours=JST_OFFSET_HOURS)).strftime("%Y-%m-%d %H:%M:%S")


def _jst_date_from_utc(utc_str: str) -> str:
    """UTC時刻文字列(%Y-%m-%d %H:%M:%S)からJSTの日付(YYYY-MM-DD)を算出する。"""
    dt = datetime.datetime.strptime(utc_str, "%Y-%m-%d %H:%M:%S")
    return (dt + datetime.timedelta(hours=JST_OFFSET_HOURS)).strftime("%Y-%m-%d")


# --- Event Management ---

DEFAULT_EVENTS = [
    {"event_id": "vocalization", "display_name": "鳴き声", "description": "反応・気分表現としての短い発声", "aliases": '["うに","うにうに","う～んち","ぽわ～"]'},
    {"event_id": "gaming", "display_name": "遊戯モード", "description": "ゲームプレイ中の行動", "aliases": '["ゲーム","PS5","Switch","Steam"]'},
    {"event_id": "fuel", "display_name": "燃料補給", "description": "食事・飲酒・喫煙行動", "aliases": '["食事","飲食","ランチ"]'},
    {"event_id": "sleep", "display_name": "スリープ状態", "description": "就寝・起床の事実", "aliases": '["寝","眠","お休み"]'},
    {"event_id": "work", "display_name": "稼働状態（タスク処理中）", "description": "仕事・作業・キャリア活動", "aliases": '["仕事","作業","タスク","転職"]'},
    {"event_id": "fatigue", "display_name": "疲労傾向", "description": "疲労・眠気・だるさの表明", "aliases": '["疲れた","眠い","だるい"]'},
    {"event_id": "positive", "display_name": "ポジティブ感情表出", "description": "嬉しい・楽しい等の肯定的感情", "aliases": '["嬉しい","楽しい","最高"]'},
    {"event_id": "negative", "display_name": "ネガティブ感情表出", "description": "悲しい・怒り等の否定的感情", "aliases": '["悲しい","つらい","怒り"]'},
    {"event_id": "chat", "display_name": "雑談", "description": "日常会話・感想・考え事", "aliases": '["雑談","会話"]'},
    {"event_id": "unknown", "display_name": "未知イベント", "description": "上記以外のイベント", "aliases": '[]'},
]

_event_name_to_id = {}
_event_id_to_name = {}


def _init_event_master(conn):
    count = conn.execute("SELECT COUNT(*) FROM event_master").fetchone()[0]
    if count == 0:
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for ev in DEFAULT_EVENTS:
            conn.execute(
                "INSERT OR IGNORE INTO event_master "
                "(event_id, display_name, description, aliases, is_active, created_at) "
                "VALUES (?, ?, ?, ?, 1, ?)",
                (ev["event_id"], ev["display_name"], ev["description"],
                 ev["aliases"], now)
            )
        conn.commit()
    _rebuild_event_caches(conn)


def _rebuild_event_caches(conn):
    global _event_name_to_id, _event_id_to_name
    rows = conn.execute("SELECT event_id, display_name FROM event_master").fetchall()
    _event_name_to_id = {name: eid for eid, name in rows}
    _event_id_to_name = {eid: name for eid, name in rows}


def get_event_id(conn, display_name: str) -> str:
    if display_name in _event_name_to_id:
        return _event_name_to_id[display_name]
    row = conn.execute(
        "SELECT event_id FROM event_master WHERE display_name = ?",
        (display_name,)
    ).fetchone()
    if row:
        _event_name_to_id[display_name] = row[0]
        return row[0]
    return "unknown"


def get_event_display_name(conn, event_id: str) -> str:
    if event_id in _event_id_to_name:
        return _event_id_to_name[event_id]
    row = conn.execute(
        "SELECT display_name FROM event_master WHERE event_id = ?",
        (event_id,)
    ).fetchone()
    if row:
        _event_id_to_name[event_id] = row[0]
        return row[0]
    return event_id


def convert_to_event_ids(conn, event_names: list) -> list:
    return [get_event_id(conn, name) for name in event_names if name]


def convert_to_display_names(conn, event_ids: list) -> list:
    return [get_event_display_name(conn, eid) for eid in event_ids]


def get_all_active_events(conn) -> list:
    """event_master から有効なイベント一覧を返す [(event_id, display_name), ...]"""
    rows = conn.execute(
        "SELECT event_id, display_name FROM event_master WHERE is_active = 1 "
        "ORDER BY event_id"
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def init_db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            input_text TEXT NOT NULL,
            event_type TEXT NOT NULL,
            estimated_state TEXT,
            confidence_score INTEGER DEFAULT 0,
            elapsed_seconds REAL DEFAULT 0,
            note TEXT,
            corrected_event TEXT,
            corrected_at TEXT,
            source_type TEXT DEFAULT 'manual',
            nostr_event_id TEXT,
            nostr_created_at TEXT,
            ai_event_type TEXT,
            ai_estimated_state TEXT,
            ai_confidence INTEGER,
            ai_reasoning TEXT,
            ai_model TEXT,
            post_time_utc TEXT,
            post_date_jst TEXT,
            failure_code TEXT NOT NULL DEFAULT 'NONE',
            event_id TEXT NOT NULL DEFAULT 'unknown'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS corrections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_id INTEGER,
            timestamp TEXT NOT NULL,
            input_text TEXT NOT NULL,
            original_event TEXT NOT NULL,
            corrected_event TEXT NOT NULL,
            original_score INTEGER,
            rule_hint TEXT,
            FOREIGN KEY (observation_id) REFERENCES observations(id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learning_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            phrase TEXT NOT NULL,
            normalized_phrase TEXT DEFAULT '',
            event TEXT NOT NULL,
            state TEXT DEFAULT '',
            confidence INTEGER DEFAULT 0,
            count INTEGER DEFAULT 1,
            last_seen TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            source TEXT DEFAULT 'correction',
            memory_type TEXT DEFAULT 'example'
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_memory_phrase ON learning_memory(phrase)
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observation_analysis (
            analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            model TEXT DEFAULT '',
            prompt_version TEXT DEFAULT 'v1',
            analysis_version TEXT DEFAULT 'v1',
            processing_time_ms INTEGER DEFAULT 0,
            primary_event_id TEXT DEFAULT 'unknown',
            secondary_event_ids TEXT DEFAULT '[]',
            candidate_events TEXT DEFAULT '[]',
            primary_reason TEXT DEFAULT '',
            secondary_reasons TEXT DEFAULT '[]',
            confidence INTEGER DEFAULT 0,
            certainty TEXT DEFAULT 'low',
            alternative_events TEXT DEFAULT '[]',
            needs_more_examples INTEGER DEFAULT 0,
            raw_response TEXT DEFAULT '',
            final_result TEXT DEFAULT '{}',
            FOREIGN KEY (observation_id) REFERENCES observations(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_analysis_obs
        ON observation_analysis(observation_id)
    """)
    conn.commit()
    migrate_db(conn)
    return conn


def migrate_db(conn):
    # --- observations ---
    existing_obs = [row[1] for row in conn.execute("PRAGMA table_info(observations)")]
    for col, col_type in [
        ("source_type", "TEXT DEFAULT 'manual'"),
        ("nostr_event_id", "TEXT"),
        ("nostr_created_at", "TEXT"),
        ("ai_event_type", "TEXT"),
        ("ai_estimated_state", "TEXT"),
        ("ai_confidence", "INTEGER"),
        ("ai_reasoning", "TEXT"),
        ("ai_model", "TEXT"),
        ("secondary_events", "TEXT DEFAULT '[]'"),
        ("prompt_version", "TEXT DEFAULT ''"),
        ("post_time_utc", "TEXT"),
        ("post_date_jst", "TEXT"),
        ("failure_code", "TEXT NOT NULL DEFAULT 'NONE'"),
        ("event_id", "TEXT NOT NULL DEFAULT 'unknown'"),
    ]:
        if col not in existing_obs:
            conn.execute(f"ALTER TABLE observations ADD COLUMN {col} {col_type}")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_obs_post_date_jst
        ON observations(post_date_jst)
    """)

    # --- learning_memory ---
    mem_existing = [row[1] for row in conn.execute("PRAGMA table_info(learning_memory)")]
    for col, col_type in [
        ("normalized_phrase", "TEXT DEFAULT ''"),
        ("created_at", "TEXT DEFAULT ''"),
        ("updated_at", "TEXT DEFAULT ''"),
        ("memory_type", "TEXT DEFAULT 'example'"),
        ("pattern", "TEXT DEFAULT ''"),
        ("meaning", "TEXT DEFAULT ''"),
        ("reason_text", "TEXT DEFAULT ''"),
        ("secondary_events", "TEXT DEFAULT '[]'"),
        ("primary_event_id", "TEXT DEFAULT 'unknown'"),
        ("secondary_event_ids", "TEXT DEFAULT '[]'"),
        ("rule_version", "TEXT DEFAULT ''"),
    ]:
        if col not in mem_existing:
            conn.execute(f"ALTER TABLE learning_memory ADD COLUMN {col} {col_type}")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_memory_normalized
        ON learning_memory(normalized_phrase)
    """)

    # --- learn_history ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS learn_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            executed_at TEXT NOT NULL,
            rule_version TEXT DEFAULT '',
            input_count INTEGER DEFAULT 0,
            raw_response TEXT DEFAULT '',
            json_data TEXT DEFAULT '',
            ai_generated INTEGER DEFAULT 0,
            dedup_removed INTEGER DEFAULT 0,
            quality_removed INTEGER DEFAULT 0,
            saved INTEGER DEFAULT 0,
            elapsed_seconds REAL DEFAULT 0
        )
    """)

    # --- reflection_memory ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS reflection_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            phrase TEXT NOT NULL,
            predicted_event TEXT NOT NULL,
            predicted_state TEXT DEFAULT '',
            corrected_event TEXT NOT NULL,
            corrected_state TEXT DEFAULT '',
            reason TEXT DEFAULT '',
            times_repeated INTEGER DEFAULT 1,
            last_seen TEXT NOT NULL,
            predicted_secondary TEXT DEFAULT '',
            corrected_secondary TEXT DEFAULT '',
            predicted_primary_event_id TEXT DEFAULT 'unknown',
            predicted_secondary_event_ids TEXT DEFAULT '[]',
            corrected_primary_event_id TEXT DEFAULT 'unknown',
            corrected_secondary_event_ids TEXT DEFAULT '[]'
        )
    """)
    ref_existing = [row[1] for row in conn.execute("PRAGMA table_info(reflection_memory)")]
    for col, col_type in [
        ("predicted_secondary", "TEXT DEFAULT ''"),
        ("corrected_secondary", "TEXT DEFAULT ''"),
        ("predicted_primary_event_id", "TEXT DEFAULT 'unknown'"),
        ("predicted_secondary_event_ids", "TEXT DEFAULT '[]'"),
        ("corrected_primary_event_id", "TEXT DEFAULT 'unknown'"),
        ("corrected_secondary_event_ids", "TEXT DEFAULT '[]'"),
    ]:
        if col not in ref_existing:
            conn.execute(f"ALTER TABLE reflection_memory ADD COLUMN {col} {col_type}")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_reflection_phrase
        ON reflection_memory(phrase)
    """)

    # --- observation_journal ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observation_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL UNIQUE,
            post_count INTEGER DEFAULT 0,
            event_breakdown TEXT DEFAULT '{}',
            correction_count INTEGER DEFAULT 0,
            new_expressions TEXT DEFAULT '',
            ai_summary TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            ai_model TEXT DEFAULT '',
            prompt_version TEXT DEFAULT '',
            updated_at TEXT DEFAULT '',
            first_obs_id INTEGER DEFAULT 0,
            last_obs_id INTEGER DEFAULT 0,
            generation_count INTEGER DEFAULT 1
        )
    """)
    journal_existing = [row[1] for row in conn.execute("PRAGMA table_info(observation_journal)")]
    for col, col_type in [
        ("ai_model", "TEXT DEFAULT ''"),
        ("prompt_version", "TEXT DEFAULT ''"),
        ("updated_at", "TEXT DEFAULT ''"),
        ("first_obs_id", "INTEGER DEFAULT 0"),
        ("last_obs_id", "INTEGER DEFAULT 0"),
        ("generation_count", "INTEGER DEFAULT 1"),
    ]:
        if col not in journal_existing:
            conn.execute(f"ALTER TABLE observation_journal ADD COLUMN {col} {col_type}")

    # --- observation_snapshots (v1.1) ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observation_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_id INTEGER NOT NULL,
            energy TEXT,
            mood TEXT,
            fatigue TEXT,
            action_type TEXT,
            action_status TEXT,
            expressed_emotion TEXT,
            intention TEXT,
            time_context TEXT,
            object TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(observation_id)
        )
    """)

    # --- event_master ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS event_master (
            event_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            description TEXT DEFAULT '',
            aliases TEXT DEFAULT '[]',
            is_active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        )
    """)

    # --- observation_analysis ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS observation_analysis (
            analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            model TEXT DEFAULT '',
            prompt_version TEXT DEFAULT 'v1',
            analysis_version TEXT DEFAULT 'v1',
            processing_time_ms INTEGER DEFAULT 0,
            primary_event_id TEXT DEFAULT 'unknown',
            secondary_event_ids TEXT DEFAULT '[]',
            candidate_events TEXT DEFAULT '[]',
            primary_reason TEXT DEFAULT '',
            secondary_reasons TEXT DEFAULT '[]',
            confidence INTEGER DEFAULT 0,
            certainty TEXT DEFAULT 'low',
            alternative_events TEXT DEFAULT '[]',
            needs_more_examples INTEGER DEFAULT 0,
            raw_response TEXT DEFAULT '',
            final_result TEXT DEFAULT '{}',
            FOREIGN KEY (observation_id) REFERENCES observations(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_analysis_obs
        ON observation_analysis(observation_id)
    """)

    # --- state_changes ---
    conn.execute("""
        CREATE TABLE IF NOT EXISTS state_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observation_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            state_type TEXT NOT NULL,
            delta TEXT NOT NULL,
            strength TEXT DEFAULT 'medium',
            time_context TEXT DEFAULT 'unknown',
            relative_time TEXT,
            evidence TEXT DEFAULT '',
            FOREIGN KEY (observation_id) REFERENCES observations(id)
        )
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_state_obs
        ON state_changes(observation_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_state_type
        ON state_changes(state_type)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_state_date
        ON state_changes(created_at)
    """)

    # --- corrections ---
    # 既存テーブルに新しいカラムを追加（Phase4対応）
    corr_existing = [row[1] for row in conn.execute("PRAGMA table_info(corrections)")]
    for col, col_type in [
        ("analysis_id", "INTEGER"),
        ("created_at", "TEXT DEFAULT ''"),
        ("original_event_id", "TEXT DEFAULT ''"),
        ("corrected_event_id", "TEXT DEFAULT ''"),
        ("original_secondary_ids", "TEXT DEFAULT '[]'"),
        ("corrected_secondary_ids", "TEXT DEFAULT '[]'"),
        ("original_state_change", "TEXT DEFAULT '[]'"),
        ("corrected_state_change", "TEXT DEFAULT '[]'"),
        ("feedback_diff", "TEXT DEFAULT '{}'"),
        ("feedback_type", "TEXT DEFAULT ''"),
        ("feedback_trace", "TEXT DEFAULT '{}'"),
        ("feedback_at", "TEXT DEFAULT ''"),
    ]:
        if col not in corr_existing:
            conn.execute(f"ALTER TABLE corrections ADD COLUMN {col} {col_type}")
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_correction_obs
        ON corrections(observation_id)
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_correction_analysis
        ON corrections(analysis_id)
    """)

    conn.commit()
    _init_event_master(conn)
    _backfill_post_time(conn)
    _backfill_failure_code(conn)
    _backfill_snapshots(conn)
    _backfill_event_id(conn)
    _backfill_journal_meta(conn)

    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS obs_failure_code_v11
        AFTER INSERT ON observation_analysis
        FOR EACH ROW
        WHEN NEW.final_result IS NOT NULL AND NEW.final_result != ''
        BEGIN
            UPDATE observations SET failure_code =
                json_extract(NEW.final_result, '$.trace.failure_code')
            WHERE id = NEW.observation_id
              AND failure_code = 'NONE'
              AND json_extract(NEW.final_result, '$.trace.failure_code') IS NOT NULL
              AND json_extract(NEW.final_result, '$.trace.failure_code') != ''
              AND json_extract(NEW.final_result, '$.trace.failure_code') != 'NONE';
        END;
    """)
    conn.commit()


def _backfill_post_time(conn):
    """post_time_utc / post_date_jst を既存観測へバックフィルする（冪等）。

    ① nostr_created_at が非NULL・非空の行: そのまま使用
    ② それ以外: timestamp をJST観測時刻としてUTCへ変換
    既に post_time_utc が設定されている行は変更しない。
    """
    conn.execute(
        "UPDATE observations SET "
        "post_time_utc = nostr_created_at, "
        "post_date_jst = date(nostr_created_at, '+9 hours') "
        "WHERE post_time_utc IS NULL "
        "AND nostr_created_at IS NOT NULL AND trim(nostr_created_at) != ''"
    )
    conn.execute(
        "UPDATE observations SET "
        "post_time_utc = datetime(timestamp, '-9 hours'), "
        "post_date_jst = date(timestamp) "
        "WHERE post_time_utc IS NULL"
    )
    conn.commit()


def _backfill_failure_code(conn):
    """failure_code を既存観測へバックフィルする（冪等）。

    observation_analysis.final_result の trace.failure_code が判定できる行のみ更新する。
    AI解析行が存在しない既存行（AI無効 or AI呼び出し例外）は遡及判別ができないため
    変更しない。仕様書では「過去データでは判別不能」と明記している。
    """
    conn.execute(
        "UPDATE observations SET failure_code = "
        "(SELECT json_extract(final_result, '$.trace.failure_code') "
        " FROM observation_analysis "
        " WHERE observation_analysis.observation_id = observations.id "
        " AND json_extract(final_result, '$.trace.failure_code') IS NOT NULL "
        " AND json_extract(final_result, '$.trace.failure_code') != '' "
        " AND json_extract(final_result, '$.trace.failure_code') != 'NONE' "
        " LIMIT 1) "
        "WHERE failure_code = 'NONE' AND EXISTS ("
        "  SELECT 1 FROM observation_analysis "
        "  WHERE observation_analysis.observation_id = observations.id "
        "  AND json_extract(final_result, '$.trace.failure_code') IS NOT NULL "
        "  AND json_extract(final_result, '$.trace.failure_code') != '' "
        "  AND json_extract(final_result, '$.trace.failure_code') != 'NONE'"
        ")"
    )
    conn.commit()


def _backfill_snapshots(conn):
    """observation_snapshots を既存の final_result からバックフィルする（冪等）。

    state_snapshot / observation が取得可能な行のみ登録する。
    observation_id は UNIQUE のため同じ行は二重登録されない。
    raw_response / final_result は変更しない。
    """
    rows = conn.execute(
        "SELECT a.observation_id, a.final_result FROM observation_analysis a "
        "LEFT JOIN observation_snapshots s ON s.observation_id = a.observation_id "
        "WHERE s.observation_id IS NULL"
    ).fetchall()
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for obs_id, final_result in rows:
        if not final_result:
            continue
        try:
            data = json.loads(final_result)
        except (ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        ss = data.get("state_snapshot")
        obs = data.get("observation")
        if not isinstance(ss, dict):
            ss = {}
        if not isinstance(obs, dict):
            obs = {}
        if not ss and not obs:
            continue
        conn.execute(
            "INSERT OR IGNORE INTO observation_snapshots "
            "(observation_id, energy, mood, fatigue, action_type, action_status, "
            "expressed_emotion, intention, time_context, object, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (obs_id, ss.get("energy"), ss.get("mood"), ss.get("fatigue"),
             obs.get("action_type"), obs.get("action_status"), obs.get("expressed_emotion"),
             obs.get("intention"), obs.get("time_context"), obs.get("object"), now)
        )
    conn.commit()


def _backfill_event_id(conn):
    """event_id を既存観測へバックフィルする（冪等）。

    最終イベントの解決順は corrected_event → ai_event_type → event_type。
    event_master への自動追加は行わず、解決できない場合は "unknown" のままにする。
    """
    rows = conn.execute(
        "SELECT id, event_type, ai_event_type, corrected_event, event_id "
        "FROM observations "
        "WHERE event_id IS NULL OR event_id = '' OR event_id = 'unknown'"
    ).fetchall()
    for obs_id, ev_type, ai_ev, corr, cur_eid in rows:
        final_name = corr or ai_ev or ev_type
        eid = get_event_id(conn, final_name)
        if eid and eid != "unknown" and eid != cur_eid:
            conn.execute("UPDATE observations SET event_id = ? WHERE id = ?", (eid, obs_id))
    conn.commit()


def _backfill_journal_meta(conn):
    """observation_journal の v1.1 メタ情報をバックフィルする（冪等）。

    ai_model / prompt_version は過去に実際に使用したものを確定できないため
    空のままにする（推測で埋めない）。
    """
    conn.execute(
        "UPDATE observation_journal SET updated_at = created_at "
        "WHERE updated_at IS NULL OR updated_at = ''"
    )
    conn.execute(
        "UPDATE observation_journal SET generation_count = 1 "
        "WHERE generation_count IS NULL OR generation_count < 1"
    )
    conn.execute(
        "UPDATE observation_journal SET "
        "first_obs_id = COALESCE((SELECT MIN(id) FROM observations "
        " WHERE post_date_jst = observation_journal.date), 0), "
        "last_obs_id = COALESCE((SELECT MAX(id) FROM observations "
        " WHERE post_date_jst = observation_journal.date), 0) "
        "WHERE first_obs_id = 0 AND last_obs_id = 0"
    )
    conn.commit()


BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"

def bech32_polymod(values):
    GEN = [0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3]
    chk = 1
    for v in values:
        b = chk >> 25
        chk = ((chk & 0x1ffffff) << 5) ^ v
        for i in range(5):
            if (b >> i) & 1:
                chk ^= GEN[i]
    return chk


def bech32_verify_checksum(hrp, data):
    hrp_expanded = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    return bech32_polymod(hrp_expanded + data) == 1


def bech32_decode(bech):
    if any(ord(c) < 33 or ord(c) > 126 for c in bech):
        return None, None
    bech = bech.lower()
    pos = bech.rfind("1")
    if pos < 1 or pos + 7 > len(bech) or len(bech) > 90:
        return None, None
    hrp = bech[:pos]
    data = [BECH32_CHARSET.find(c) for c in bech[pos + 1:]]
    if any(d < 0 for d in data):
        return None, None
    if not bech32_verify_checksum(hrp, data):
        return None, None
    return hrp, data[:-6]


def convertbits(data, frombits, tobits, pad=True):
    acc = 0
    bits = 0
    ret = []
    maxv = (1 << tobits) - 1
    for v in data:
        if v < 0 or (v >> frombits):
            return None
        acc = (acc << frombits) | v
        bits += frombits
        while bits >= tobits:
            bits -= tobits
            ret.append((acc >> bits) & maxv)
    if pad:
        if bits:
            ret.append((acc << (tobits - bits)) & maxv)
    elif bits >= frombits or ((acc << (tobits - bits)) & maxv):
        return None
    return ret


def npub_to_hex(npub: str) -> str:
    if not npub.startswith("npub1"):
        return None
    hrp, data = bech32_decode(npub)
    if hrp != "npub" or not data:
        return None
    decoded = convertbits(data, 5, 8, pad=False)
    if decoded is None or len(decoded) != 32:
        return None
    return "".join(f"{b:02x}" for b in decoded)


def pubkey_to_hex(pubkey: str) -> str:
    if pubkey.startswith("npub1"):
        return npub_to_hex(pubkey)
    if len(pubkey) == 64:
        try:
            int(pubkey, 16)
            return pubkey
        except ValueError:
            return None
    return None


CONFIG_PATH = Path(__file__).parent / "config.json"
CONFIG_LOCAL_PATH = Path(__file__).parent / "config.local.json"
NOSTR_STATE_PATH = Path(__file__).parent / "nostr_state.json"


def _deep_merge(base: dict, override: dict) -> dict:
    """base を基盤に、override の値で上書きする。ネストされた dict は再帰的にマージする。"""
    result = dict(base)
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result


def load_config():
    base_config = {}
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                base_config = json.load(f)
        except (json.JSONDecodeError, OSError):
            base_config = {}

    if CONFIG_LOCAL_PATH.exists():
        try:
            with open(CONFIG_LOCAL_PATH, encoding="utf-8") as f:
                local_config = json.load(f)
            base_config = _deep_merge(base_config, local_config)
        except (json.JSONDecodeError, OSError):
            pass

    return base_config if base_config else None


def read_last_since() -> int | None:
    if not NOSTR_STATE_PATH.exists():
        return None
    try:
        data = json.loads(NOSTR_STATE_PATH.read_text(encoding="utf-8"))
        ts = data.get("last_since")
        return int(ts) if ts is not None else None
    except (json.JSONDecodeError, OSError, ValueError):
        return None


def write_last_since(ts: int):
    try:
        NOSTR_STATE_PATH.write_text(
            json.dumps({"last_since": ts}, separators=(",", ":")),
            encoding="utf-8"
        )
    except OSError:
        pass


def analyze(text: str):
    text_stripped = text.strip()

    if SHIO_VOCAL_RE.search(text_stripped) and len(text_stripped) <= 30:
        return {
            "event": "鳴き声",
            "state": "発声状態",
            "note": "SHIO.exeの定例発声パターン。リラックス状態の指標。",
        }

    if re.fullmatch(r"うに[\.…]*", text_stripped) or re.fullmatch(r"うにうに[\.…]*", text_stripped) or re.fullmatch(r"う[～~〜]+んち[\.…]*", text_stripped):
        return {
            "event": "鳴き声",
            "state": "発声状態",
            "note": "SHIO.exeの定例発声パターン。リラックス状態の指標。",
        }

    work_keywords = ["仕事", "作業", "タスク", "〆切", "締切", "納期", "mtg", "会議",
                     "打合", "残業", "疲", "はかど", "進捗",
                     "職種", "業務", "勤務", "シフト", "早番", "遅番",
                     "土日祝", "月末月初", "カスタマーサポート", "受付",
                     "転職", "求人", "面接", "キャリア", "就職",
                     "雇用", "給与", "給料", "勤務時間", "参画先"]
    if any(kw in text_stripped for kw in work_keywords):
        return {
            "event": "稼働状態（タスク処理中）",
            "state": "ビジー状態",
            "note": "作業・キャリアに関する発言。リソース使用率上昇中。",
        }

    game_keywords = ["ゲームしてる", "ゲーム中", "ゲーム起動", "起動した",
                     "プレイ中", "プレイしてる", "プレイした",
                     "ps5", "switch", "steam",
                     "セーブ", "ロード",
                     "クリアした", "レベル上げ",
                     "アプデ", "アップデート", "パッチ", "配信"]
    if any(kw in text_stripped for kw in game_keywords):
        return {
            "event": "遊戯モード",
            "state": "ゲーム実行中",
            "note": "ゲームプレイに関する発言を検出。実行中のタイトル調査推奨。",
        }

    third_party_prefixes = re.compile(
        r'[\w\-\～~〜]*(?:たん|ちゃん|さん|くん|氏|殿|様|ちゃん|たち|ら)\s*(?:が|は|も|の|を|に)?\s*(?:美味|おいし|うま|すご|[動顔])'
    )
    is_third_party_eating = bool(third_party_prefixes.search(text_stripped))

    meal_keywords = ["食べ", "食う", "飯", "ランチ", "晩飯", "朝飯", "うま", "腹", "おなか",
                     "食堂", "カレー", "ラーメン", "スイーツ", "甘", "飲み", "飲んだ", "飲む", "飲んで",
                     "コーヒー", "茶", "スムージー", "ジュース", "ドリンク"]
    if any(kw in text_stripped for kw in meal_keywords) and not is_third_party_eating:
        return {
            "event": "燃料補給",
            "state": "摂食行動中",
            "note": "食事または喫煙に関する発言。稼働率維持のための補給行動。",
        }

    if re.search(r'ねっ+む', text_stripped):
        return {
            "event": "スリープ状態",
            "state": "休止モード",
            "note": "睡眠関連の発言（促音崩れ）。SHIO.exeのエネルギー再充填期間。",
        }

    sleep_keywords = ["寝", "眠", "睡眠", "お休み", "起床", "目覚", "ねむ", "zzz",
                      "ベッド", "布団", "ふとん", "就寝"]
    if any(kw in text_stripped for kw in sleep_keywords):
        return {
            "event": "スリープ状態",
            "state": "休止モード",
            "note": "睡眠関連の発言。SHIO.exeのエネルギー再充填期間。",
        }

    pos_keywords = ["嬉", "楽しい", "うれし", "幸せ", "最高", "やった", "わーい", "wwww", "草"]
    if any(kw in text_stripped for kw in pos_keywords):
        return {
            "event": "ポジティブ感情表出",
            "state": "高揚状態",
            "note": "肯定的な感情表現。セロトニンレベル上昇と推測。",
        }

    neg_keywords = ["悲し", "つらい", "しんど", "むり", "無理", "死", "消え", "怒", "ムカ",
                    "殺意", "病み"]
    if any(kw in text_stripped for kw in neg_keywords):
        return {
            "event": "ネガティブ感情表出",
            "state": "不安定状態",
            "note": "注意: ネガティブな発言を検出。要経過観察。",
        }

    greet_keywords = ["あおにゃ", "おあに", "こんばんは", "ぽやちみ", "ただいま",
                      "行ってきます", "いってきます",
                      "おけえり"]
    if any(kw in text_stripped for kw in greet_keywords):
        return {
            "event": "定形コミュニケーション",
            "state": "対話モード",
            "note": "社会的インタラクション。日常ルーチンの一部。",
        }

    if len(text_stripped) <= 5 and text_stripped[-1] in "！？!?":
        return {
            "event": "短縮反応",
            "state": "即時応答状態",
            "note": "短い感嘆。情報不足のため詳細な分類不可。",
        }

    return {
        "event": "未知イベント",
        "state": "判別不能",
        "note": "既存ルールに該当せず。新規行動パターンの可能性。継続観察推奨。",
    }


def save_observation(conn, text: str, result: dict, elapsed: float,
                     source_type: str = "manual",
                     nostr_event_id: str = None,
                     nostr_created_at: str = None,
                     ai_result: dict = None,
                     primary_event: str = None,
                     secondary_events: list = None,
                     failure_code: str = "NONE"):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if primary_event is None:
        primary_event = result["event"]
    if secondary_events is None:
        secondary_events = []
    score = CONFIDENCE_MAP.get(primary_event, 0)
    se_json = json.dumps(secondary_events, ensure_ascii=False)
    ai_event = ai_result.get("primary_event") or ai_result.get("event") if ai_result else None
    ai_state = ai_result.get("state") if ai_result else None
    ai_conf = ai_result.get("confidence") if ai_result else None
    ai_reason = ai_result.get("reason") if ai_result else None
    ai_model = ai_result.get("model") if ai_result else None

    # 正式な投稿時刻: nostr_created_at(UTC)があればそのまま。なければ観測時刻(timestamp, JST)をUTCへ。
    if nostr_created_at:
        post_time_utc = nostr_created_at
    else:
        post_time_utc = _to_utc_from_jst(now)
    post_date_jst = _jst_date_from_utc(post_time_utc)
    event_id = get_event_id(conn, primary_event)

    conn.execute(
        "INSERT INTO observations "
        "(timestamp, input_text, event_type, estimated_state, confidence_score, "
        "elapsed_seconds, note, source_type, nostr_event_id, nostr_created_at, "
        "ai_event_type, ai_estimated_state, ai_confidence, ai_reasoning, ai_model, "
        "secondary_events, prompt_version, post_time_utc, post_date_jst, "
        "failure_code, event_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (now, text, primary_event, result["state"], score, elapsed, result["note"],
         source_type, nostr_event_id, nostr_created_at,
         ai_event, ai_state, ai_conf, ai_reason, ai_model, se_json, PROMPT_VERSION,
         post_time_utc, post_date_jst, failure_code, event_id)
    )
    conn.commit()
    return conn.execute("SELECT last_insert_rowid()").fetchone()[0]


def _determine_failure_code(ai_result: dict, ai_enabled: bool) -> str:
    """観測行の failure_code を決定する（保存時・トレース共通の単一ロジック）。

    NONE / AI_DISABLED / AI_CALL_ERROR / JSON_PARSE_ERROR / FIELD_MISSING /
    UNKNOWN_EVENT / INVALID_EVENT_NAME / EMPTY_REASON / FALLBACK_USED
    """
    if ai_result:
        state = ai_result.get("state", "")
        event = ai_result.get("primary_event") or ai_result.get("event", "")
        reason = ai_result.get("reason", "")
        if state == "AI解析失敗":
            return "JSON_PARSE_ERROR"
        if state == "フィールド不備":
            return "FIELD_MISSING"
        if event == "未知イベント":
            return "UNKNOWN_EVENT"
        if event not in ALLOWED_EVENTS:
            return "INVALID_EVENT_NAME"
        if not reason:
            return "EMPTY_REASON"
        if state in ("第一候補棄却", "意味あり文章"):
            return "FALLBACK_USED"
        return "NONE"
    # AIが無効 or AI呼び出し例外で ai_result が得られなかった経路
    return "AI_DISABLED" if not ai_enabled else "AI_CALL_ERROR"


def _build_classification_trace(content: str, keyword_result: dict,
                                ai_result: dict, ai_enabled: bool,
                                memory_used: bool, domain_keywords: dict) -> dict:
    """分類根拠トレースを構築する（debug用）。

    ① versions: 使用した分類ロジックのバージョン
    ② confidence_sources: confidenceの根拠
    ③ domain: ドメインキーワード検出結果（カテゴリ別）
    ④ failure_code: 分類失敗コード
    ⑤ classification_path: 分類経路
    ⑥ extensions: 将来拡張用（空）
    """
    detected_kw = detect_domain_keywords(content, domain_keywords)
    detected_list = []
    for hits in detected_kw.values():
        detected_list.extend(hits)

    # --- ① versions ---
    versions = {
        "prompt": PROMPT_VERSION,
        "analysis": ANALYSIS_VERSION,
        "rule": RULE_VERSION,
        "keyword": KEYWORD_VERSION,
    }

    # --- ② confidence_sources ---
    confidence_sources = []
    if keyword_result:
        confidence_sources.append("keyword_match")
    if detected_list:
        confidence_sources.append("domain_keyword")
    if memory_used:
        confidence_sources.append("memory")
    if ai_result:
        confidence_sources.append("llm")
    if not confidence_sources:
        confidence_sources.append("none")

    # --- ③ domain (カテゴリ別) ---
    domain = {}
    for cat in domain_keywords:
        domain[cat] = detected_kw.get(cat, [])

    # --- ④ failure_code ---
    failure_code = _determine_failure_code(ai_result, ai_enabled)

    # --- ⑤ classification_path ---
    classification_path = []
    if keyword_result:
        classification_path.append("keyword_classify")
    if detected_list:
        classification_path.append("domain_keyword_detected")
    if memory_used:
        classification_path.append("memory_search")
    if ai_result:
        event = ai_result.get("primary_event") or ai_result.get("event", "")
        state = ai_result.get("state", "")
        if event == "鳴き声":
            classification_path.append("meaning_check")
            if state == "意味あり文章":
                classification_path.append("meaning_detected")
                classification_path.append("redirected_to:雑談")
            else:
                classification_path.append("vocalization_confirmed")
        elif event in ("遊戯モード", "燃料補給", "スリープ状態", "稼働状態（タスク処理中）"):
            classification_path.append("action_check")
            classification_path.append(f"selected:{event}")
        elif event in ("ポジティブ感情表出", "ネガティブ感情表出"):
            classification_path.append("emotion_check")
            classification_path.append(f"selected:{event}")
        elif event == "雑談":
            classification_path.append("meaning_check")
            classification_path.append("selected:雑談")
        else:
            classification_path.append(f"selected:{event}")
    classification_path.append("done")

    # --- ⑥ extensions ---
    extensions = {}

    return {
        "versions": versions,
        "confidence_sources": confidence_sources,
        "domain_keywords": detected_list,
        "domain": domain,
        "failure_code": failure_code,
        "classification_path": classification_path,
        "rule_based": keyword_result is not None,
        "ai_used": ai_result is not None,
        "reasoning_source": confidence_sources,
        "extensions": extensions,
    }


def save_ai_analysis(conn, obs_id: int, ai_result: dict,
                     keyword_result: dict = None,
                     memory_hits: list = None,
                     reflection_hits: list = None,
                     ai_time_ms: int = 0,
                     raw_response: str = "",
                     trace: dict = None):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not ai_result:
        return
    primary_name = ai_result.get("primary_event") or ai_result.get("event", "未知イベント")
    secondary_names = ai_result.get("secondary_events", [])
    primary_eid = get_event_id(conn, primary_name)
    secondary_eids = json.dumps(convert_to_event_ids(conn, secondary_names), ensure_ascii=False)
    sr = ai_result.get("self_review", {})
    observation = ai_result.get("observation")
    state_snapshot = ai_result.get("state_snapshot")
    state_change = ai_result.get("state_change", [])
    final_result = {
        "keyword_event": keyword_result.get("event") if keyword_result else None,
        "keyword_state": keyword_result.get("state") if keyword_result else None,
        "memory_hits_count": len(memory_hits) if memory_hits else 0,
        "reflection_hits_count": len(reflection_hits) if reflection_hits else 0,
        "ai_primary": primary_name,
        "ai_secondary": secondary_names,
        "ai_state": ai_result.get("state", ""),
        "ai_reason": ai_result.get("reason", ""),
        "selected": True,
        "observation_version": "v1",
        "observation": observation,
        "state_snapshot": state_snapshot,
        "state_change_version": "v1",
        "state_change": state_change,
        "trace": trace or {},
    }
    if keyword_result and keyword_result.get("event") != primary_name:
        final_result["keyword_event"] = keyword_result.get("event")
        final_result["selected_reason"] = "AI分類を採用"
    else:
        final_result["selected_reason"] = "一致またはAI優先"
    conn.execute(
        "INSERT INTO observation_analysis "
        "(observation_id, created_at, model, prompt_version, analysis_version, "
        "processing_time_ms, primary_event_id, secondary_event_ids, "
        "candidate_events, primary_reason, secondary_reasons, "
        "confidence, certainty, alternative_events, needs_more_examples, "
        "raw_response, final_result) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (obs_id, now, ai_result.get("model", ""),
         PROMPT_VERSION, ANALYSIS_VERSION, ai_time_ms,
         primary_eid, secondary_eids,
         json.dumps([], ensure_ascii=False),
         ai_result.get("reason", ""),
         json.dumps([], ensure_ascii=False),
         ai_result.get("confidence", 0),
         sr.get("certainty", "low") if isinstance(sr.get("certainty"), str) else ("high" if not sr.get("uncertain") else "low"),
         json.dumps([sr["alternative_event"]] if sr.get("alternative_event") else [], ensure_ascii=False),
         1 if sr.get("uncertain") else 0,
         raw_response,
         json.dumps(final_result, ensure_ascii=False))
    )

    # --- observation_snapshots 保存（AIが観測軸を出力した場合のみ登録） ---
    obs_data = ai_result.get("observation")
    ss_data = ai_result.get("state_snapshot")
    obs = obs_data if isinstance(obs_data, dict) else {}
    ss = ss_data if isinstance(ss_data, dict) else {}
    if obs or ss:
        conn.execute(
            "INSERT OR IGNORE INTO observation_snapshots "
            "(observation_id, energy, mood, fatigue, action_type, action_status, "
            "expressed_emotion, intention, time_context, object, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (obs_id, ss.get("energy"), ss.get("mood"), ss.get("fatigue"),
             obs.get("action_type"), obs.get("action_status"), obs.get("expressed_emotion"),
             obs.get("intention"), obs.get("time_context"), obs.get("object"), now)
        )
    conn.commit()


def save_state_changes(conn, obs_id: int, state_changes: list):
    """state_change 配列を state_changes テーブルに保存する。"""
    if not state_changes:
        return
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for sc in state_changes:
        conn.execute(
            "INSERT INTO state_changes "
            "(observation_id, created_at, state_type, delta, strength, "
            "time_context, relative_time, evidence) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (obs_id, now, sc["type"], sc["delta"], sc["strength"],
             sc["time_context"], sc["relative_time"], sc["evidence"])
        )
    conn.commit()


def get_correction(conn, obs_id: int) -> dict | None:
    """最新の訂正レコードを取得する。なければ None。"""
    row = conn.execute(
        "SELECT * FROM corrections "
        "WHERE observation_id = ? "
        "ORDER BY id DESC LIMIT 1",
        (obs_id,)
    ).fetchone()
    if not row:
        return None
    col_names = [d[1] for d in conn.execute("PRAGMA table_info(corrections)").fetchall()]
    result = dict(zip(col_names, row))
    result["original_secondary_ids"] = json.loads(result.get("original_secondary_ids", "[]"))
    result["corrected_secondary_ids"] = json.loads(result.get("corrected_secondary_ids", "[]"))
    result["original_state_change"] = json.loads(result.get("original_state_change", "[]"))
    result["corrected_state_change"] = json.loads(result.get("corrected_state_change", "[]"))
    return result


def get_corrected_event(conn, obs_id: int) -> str | None:
    """訂正があれば訂正値、なければ最新のAI判定値を返す。"""
    correction = get_correction(conn, obs_id)
    if correction:
        return correction["corrected_event_id"]
    row = conn.execute(
        "SELECT primary_event_id FROM observation_analysis "
        "WHERE observation_id = ? "
        "ORDER BY analysis_id DESC LIMIT 1",
        (obs_id,)
    ).fetchone()
    return row[0] if row else None


def get_corrected_secondary(conn, obs_id: int) -> list:
    """訂正があれば訂正値、なければ最新のAI判定値を返す。"""
    correction = get_correction(conn, obs_id)
    if correction:
        return correction["corrected_secondary_ids"]
    row = conn.execute(
        "SELECT secondary_event_ids FROM observation_analysis "
        "WHERE observation_id = ? "
        "ORDER BY analysis_id DESC LIMIT 1",
        (obs_id,)
    ).fetchone()
    if row and row[0]:
        return json.loads(row[0])
    return []


def get_corrected_state_change(conn, obs_id: int) -> list:
    """訂正があれば訂正値、なければ state_changes テーブルからAI値を返す。"""
    correction = get_correction(conn, obs_id)
    if correction:
        return correction["corrected_state_change"]
    rows = conn.execute(
        "SELECT state_type, delta, strength, time_context, relative_time, evidence "
        "FROM state_changes WHERE observation_id = ? "
        "ORDER BY state_type, delta",
        (obs_id,)
    ).fetchall()
    if rows:
        return [{"type": r[0], "delta": r[1], "strength": r[2],
                 "time_context": r[3], "relative_time": r[4], "evidence": r[5]}
                for r in rows]
    return []


def normalize_phrase(phrase: str) -> str:
    text = phrase.strip()
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'\s+', '', text)
    text = re.sub(r'っ{2,}', 'っ', text)
    text = re.sub(r'[～~〜]{2,}', '〜', text)
    text = re.sub(r'[ー－]{2,}', 'ー', text)
    return text


def save_memory(conn, phrase: str, event: str, state: str = "",
                confidence: int = 0, source: str = "correction",
                memory_type: str = "example",
                pattern: str = "", meaning: str = "", reason_text: str = "",
                secondary_events: list = None,
                primary_event_id: str = "unknown",
                secondary_event_ids: list = None,
                rule_version: str = ""):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    normalized = normalize_phrase(phrase)
    se_json = json.dumps(secondary_events or [], ensure_ascii=False)
    se_ids_json = json.dumps(secondary_event_ids or [], ensure_ascii=False)

    if memory_type == "rule" and pattern:
        dup = conn.execute(
            "SELECT id, count, confidence FROM learning_memory "
            "WHERE memory_type = 'rule' AND pattern = ? AND event = ?",
            (pattern, event)
        ).fetchone()
        if dup:
            new_conf = min(dup[2] + 5, 100)
            conn.execute(
                "UPDATE learning_memory SET count = count + 1, "
                "confidence = ?, last_seen = ?, updated_at = ? "
                "WHERE id = ?",
                (new_conf, now, now, dup[0])
            )
            conn.commit()
            return

    existing = conn.execute(
        "SELECT id, count, confidence FROM learning_memory "
        "WHERE phrase = ? AND event = ?",
        (phrase, event)
    ).fetchone()
    if existing:
        new_conf = min(existing[2] + 5, 100)
        conn.execute(
            "UPDATE learning_memory SET count = count + 1, "
            "confidence = ?, last_seen = ?, updated_at = ? "
            "WHERE id = ?",
            (new_conf, now, now, existing[0])
        )
    else:
        conn.execute(
            "INSERT INTO learning_memory "
            "(phrase, normalized_phrase, event, state, confidence, count, "
            "last_seen, created_at, updated_at, source, memory_type, "
            "pattern, meaning, reason_text, secondary_events, "
            "primary_event_id, secondary_event_ids, rule_version) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (phrase, normalized, event, state, confidence,
             now, now, now, source, memory_type,
             pattern, meaning, reason_text, se_json,
             primary_event_id, se_ids_json, rule_version)
        )
    conn.commit()


def search_memory(conn, phrase: str, limit: int = 5) -> list:
    normalized = normalize_phrase(phrase)
    words = re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', phrase)
    norm_words = set(re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', normalized))

    candidates = conn.execute(
        "SELECT phrase, normalized_phrase, event, state, confidence, count, "
        "source, memory_type, pattern, meaning, reason_text, secondary_events "
        "FROM learning_memory ORDER BY count DESC, last_seen DESC LIMIT 100"
    ).fetchall()

    scored = []
    for mem_phrase, mem_norm, event, state, conf, count, source, mtype, pattern, meaning, reason_text, se_json in candidates:
        base_score = 0.0

        if mem_phrase == phrase or mem_norm == normalized:
            base_score += 15.0
        elif phrase in mem_phrase or mem_phrase in phrase:
            base_score += 8.0
        elif normalized in mem_norm or mem_norm in normalized:
            base_score += 6.0

        if pattern:
            pat_words = set(re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', pattern))
            if pat_words:
                pat_overlap = len(pat_words & set(words))
                if pat_overlap > 0:
                    base_score += pat_overlap / max(len(pat_words), 1)

        mem_words = set(re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', mem_phrase))
        if mem_words and words:
            overlap = len(mem_words & set(words))
            if overlap > 0:
                base_score += overlap / max(len(mem_words), 1) + overlap / max(len(words), 1)

        if norm_words and mem_norm:
            norm_overlap = len(norm_words & set(re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', mem_norm)))
            if norm_overlap > 0:
                base_score += norm_overlap / max(len(mem_norm.split()), 1) * 0.5

        priority_bonus = 0.0
        if source == "correction" and mtype == "example":
            priority_bonus = 3.0
        elif mtype == "example":
            priority_bonus = 2.0
        elif mtype == "rule":
            priority_bonus = 1.0

        total = base_score + priority_bonus
        if total > 0:
            scored.append((total, mem_phrase, event, state, conf, count, source, mtype, pattern, meaning, reason_text, se_json))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [{
        "phrase": s[1], "event": s[2], "state": s[3],
        "confidence": s[4], "count": s[5], "source": s[6], "memory_type": s[7],
        "pattern": s[8], "meaning": s[9], "reason": s[10],
        "secondary_events": json.loads(s[11]) if s[11] else []
    } for s in scored[:limit]]


def save_reflection_memory(conn, phrase: str, predicted_event: str,
                           predicted_state: str, corrected_event: str,
                           corrected_state: str = "", reason: str = "",
                           predicted_secondary: str = "",
                           corrected_secondary: str = "",
                           predicted_primary_event_id: str = "unknown",
                           predicted_secondary_event_ids: str = "[]",
                           corrected_primary_event_id: str = "unknown",
                           corrected_secondary_event_ids: str = "[]"):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    existing = conn.execute(
        "SELECT id, times_repeated FROM reflection_memory "
        "WHERE phrase = ? AND predicted_event = ?",
        (phrase, predicted_event)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE reflection_memory SET times_repeated = times_repeated + 1, "
            "last_seen = ? WHERE id = ?",
            (now, existing[0])
        )
    else:
        conn.execute(
            "INSERT INTO reflection_memory "
            "(created_at, phrase, predicted_event, predicted_state, "
            "corrected_event, corrected_state, reason, times_repeated, last_seen, "
            "predicted_secondary, corrected_secondary, "
            "predicted_primary_event_id, predicted_secondary_event_ids, "
            "corrected_primary_event_id, corrected_secondary_event_ids) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
            (now, phrase, predicted_event, predicted_state,
             corrected_event, corrected_state, reason, now,
             predicted_secondary, corrected_secondary,
             predicted_primary_event_id, predicted_secondary_event_ids,
             corrected_primary_event_id, corrected_secondary_event_ids)
        )
    conn.commit()


def search_reflection(conn, phrase: str, limit: int = 3) -> list:
    rows = conn.execute(
        "SELECT phrase, predicted_event, predicted_state, corrected_event, "
        "corrected_state, reason, times_repeated, "
        "predicted_secondary, corrected_secondary "
        "FROM reflection_memory ORDER BY times_repeated DESC, last_seen DESC LIMIT 50"
    ).fetchall()
    words = set(re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', phrase))

    scored = []
    for mem_phrase, pred_ev, pred_st, corr_ev, corr_st, reason, repeated, pred_se, corr_se in rows:
        score = 0.0
        if mem_phrase == phrase:
            score += 10.0
        elif phrase in mem_phrase or mem_phrase in phrase:
            score += 5.0
        mem_words = set(re.findall(r'[\w\-\～~〜]+|[一-龥ァ-ヴー]+', mem_phrase))
        if mem_words and words:
            overlap = len(mem_words & words)
            if overlap > 0:
                score += overlap / max(len(mem_words), 1) * 3.0
        score += min(repeated, 10) * 0.5
        if score > 0:
            scored.append((score, {
                "phrase": mem_phrase, "predicted_event": pred_ev,
                "predicted_state": pred_st, "corrected_event": corr_ev,
                "corrected_state": corr_st, "reason": reason,
                "times_repeated": repeated,
                "predicted_secondary": pred_se or "",
                "corrected_secondary": corr_se or "",
            }))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [s[1] for s in scored[:limit]]


def get_correction_count(conn) -> int:
    row = conn.execute("SELECT COUNT(*) FROM corrections").fetchone()
    return row[0] if row else 0


def save_correction(conn, obs_id: int, text: str, original: str, corrected: str, score: int,
                    original_secondary: list = None, corrected_secondary: list = None,
                    corrected_state_change: list = None, trace: dict = None):
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    corr_se_json = json.dumps(corrected_secondary or [], ensure_ascii=False)
    conn.execute(
        "UPDATE observations SET corrected_event = ?, corrected_at = ?, "
        "secondary_events = ?, event_id = ? WHERE id = ?",
        (corrected, now, corr_se_json, get_event_id(conn, corrected), obs_id)
    )
    orig_eid = get_event_id(conn, original)
    corr_eid = get_event_id(conn, corrected)
    orig_se = original_secondary or []
    corr_se = corrected_secondary or []
    # state_change 現在値を取得
    sc_row = conn.execute(
        "SELECT final_result FROM observation_analysis "
        "WHERE observation_id = ? ORDER BY analysis_id DESC LIMIT 1",
        (obs_id,)
    ).fetchone()
    orig_sc = []
    if sc_row and sc_row[0]:
        orig_sc = json.loads(sc_row[0]).get("state_change", [])
    # corrected_state_change: 指定がなければAI値（変更なし）とみなす
    corr_sc = corrected_state_change if corrected_state_change is not None else orig_sc
    # analysis_id を取得
    aid_row = conn.execute(
        "SELECT analysis_id FROM observation_analysis "
        "WHERE observation_id = ? ORDER BY analysis_id DESC LIMIT 1",
        (obs_id,)
    ).fetchone()
    aid = aid_row[0] if aid_row else None
    # secondary_ids は順序正規化
    orig_se_sorted = json.dumps(sorted(convert_to_event_ids(conn, orig_se)), ensure_ascii=False)
    corr_se_sorted = json.dumps(sorted(convert_to_event_ids(conn, corr_se)), ensure_ascii=False)
    orig_sc_sorted = json.dumps(
        sorted(orig_sc, key=lambda c: (c.get("type", ""), c.get("delta", ""))),
        ensure_ascii=False)
    corr_sc_sorted = json.dumps(
        sorted(corr_sc, key=lambda c: (c.get("type", ""), c.get("delta", ""))),
        ensure_ascii=False)
    # --- フィードバック分析情報 ---
    feedback_at = now
    primary_changed = (original != corrected)
    sec_changed = (sorted(convert_to_event_ids(conn, orig_se))
                   != sorted(convert_to_event_ids(conn, corr_se)))
    if primary_changed and sec_changed:
        feedback_type = "BOTH_CHANGED"
    elif primary_changed:
        feedback_type = "PRIMARY_CHANGED"
    elif sec_changed:
        feedback_type = "SECONDARY_CHANGED"
    else:
        feedback_type = "NO_CHANGE"
    feedback_diff = json.dumps({
        "predicted_primary": original,
        "corrected_primary": corrected,
        "predicted_secondary": orig_se,
        "corrected_secondary": corr_se,
    }, ensure_ascii=False)
    # trace: observation_analysis.final_result から取得
    trace_json = "{}"
    if trace:
        trace_json = json.dumps(trace, ensure_ascii=False)
    else:
        tr_row = conn.execute(
            "SELECT final_result FROM observation_analysis "
            "WHERE observation_id = ? ORDER BY analysis_id DESC LIMIT 1",
            (obs_id,)
        ).fetchone()
        if tr_row and tr_row[0]:
            stored = json.loads(tr_row[0])
            if "trace" in stored:
                trace_json = json.dumps(stored["trace"], ensure_ascii=False)
    conn.execute(
        "INSERT INTO corrections "
        "(observation_id, timestamp, input_text, original_event, corrected_event, original_score, "
        "analysis_id, created_at, original_event_id, corrected_event_id, "
        "original_secondary_ids, corrected_secondary_ids, "
        "original_state_change, corrected_state_change, "
        "feedback_diff, feedback_type, feedback_trace, feedback_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (obs_id, now, text, original, corrected, score,
         aid, now, orig_eid, corr_eid,
         orig_se_sorted, corr_se_sorted,
         orig_sc_sorted, corr_sc_sorted,
         feedback_diff, feedback_type, trace_json, feedback_at)
    )
    conn.commit()
    save_memory(conn, text, corrected, "", score, memory_type="example",
                secondary_events=corr_se,
                primary_event_id=corr_eid,
                secondary_event_ids=convert_to_event_ids(conn, corr_se))
    obs = conn.execute(
        "SELECT estimated_state FROM observations WHERE id = ?",
        (obs_id,)
    ).fetchone()
    predicted_state = obs[0] if obs else ""
    orig_se_json = json.dumps(orig_se, ensure_ascii=False)
    corr_se_json = json.dumps(corr_se, ensure_ascii=False)
    save_reflection_memory(conn, text, original, predicted_state, corrected,
                           predicted_secondary=orig_se_json,
                           corrected_secondary=corr_se_json,
                           predicted_primary_event_id=orig_eid,
                           predicted_secondary_event_ids=json.dumps(convert_to_event_ids(conn, orig_se), ensure_ascii=False),
                           corrected_primary_event_id=corr_eid,
                           corrected_secondary_event_ids=json.dumps(convert_to_event_ids(conn, corr_se), ensure_ascii=False))
    log("  フィードバックを記録しました")


def parse_correction_input(text: str) -> tuple:
    """Parse correction input into (primary_event, secondary_events).
    Supports: '主分類,副分類1,副分類2' or just '主分類'"""
    parts = [p.strip() for p in text.split(",") if p.strip()]
    if not parts:
        return text.strip(), []
    primary = parts[0]
    secondary = [p for p in parts[1:] if p in ALLOWED_EVENTS]
    if primary not in ALLOWED_EVENTS:
        return text.strip(), []
    return primary, secondary


def _show_state_changes(state_changes: list):
    """現在の state_change 一覧を表示する。"""
    if not state_changes:
        log("    （なし）")
        return
    for i, sc in enumerate(state_changes, 1):
        t = sc.get("type", "?")
        d = sc.get("delta", "?")
        s = sc.get("strength", "")
        label = STATE_DELTA_LABELS.get(d, d)
        log(f"    [{i}] {t} {label}" + (f" ({s})" if s else ""))


def handle_correction_ui(conn, obs_id: int, text: str,
                         ai_primary: str, ai_secondary: list,
                         ai_state_changes: list, score: int,
                         debug_mode: bool = False) -> bool:
    """対話式訂正UI。訂正が発生したら True を返す。"""
    events = get_all_active_events(conn)
    event_index = {eid: i + 1 for i, (eid, _) in enumerate(events)}
    reverse_index = {i: eid for eid, i in event_index.items()}

    log("")
    log("  ── フィードバック ──")
    preview = text[:40] + ("..." if len(text) > 40 else "")
    log(f"  投稿: {preview}")
    log(f"  現在: {ai_primary}")
    if ai_secondary:
        log(f"  副分類: {', '.join(ai_secondary)}")
    log("")

    log("  イベント一覧:")
    for eid, ename in events:
        n = event_index[eid]
        marker = " <-- 現在" if ename == ai_primary else ""
        log(f"    [{n}] {ename}{marker}")
    log("")

    log("  主分類の番号を入力 (Enter=維持):")
    raw = input("  > ").strip()
    if raw.lower() == "exit":
        return False
    if raw == "":
        corrected_primary = ai_primary
    else:
        try:
            target_num = int(raw.split(",")[0].strip())
            corrected_primary = None
            for eid, ename in events:
                if event_index[eid] == target_num:
                    corrected_primary = ename
                    break
            if corrected_primary is None:
                log("  無効な番号。維持します。")
                corrected_primary = ai_primary
        except ValueError:
            log("  無効な入力。維持します。")
            corrected_primary = ai_primary

    log("")
    log("  副分類の番号を入力 (カンマ区切り、Enter=なし):")
    raw = input("  > ").strip()
    if raw.lower() == "exit":
        return False
    if raw == "":
        corrected_secondary = []
    else:
        try:
            nums = [int(x.strip()) for x in raw.split(",") if x.strip()]
            corrected_secondary = []
            for n in nums:
                for eid, ename in events:
                    if event_index[eid] == n and ename not in corrected_secondary:
                        corrected_secondary.append(ename)
                        break
        except ValueError:
            corrected_secondary = []

    no_change = (get_event_id(conn, corrected_primary) == get_event_id(conn, ai_primary)
                 and sorted(convert_to_event_ids(conn, corrected_secondary))
                 == sorted(convert_to_event_ids(conn, ai_secondary)))

    if no_change:
        log("  変更なし。")
        return False

    log("")
    log("  変更内容:")
    log(f"    主分類: {ai_primary} -> {corrected_primary}")
    sec_changed = sorted(convert_to_event_ids(conn, ai_secondary)) != sorted(convert_to_event_ids(conn, corrected_secondary))
    if sec_changed:
        orig_sec = ", ".join(ai_secondary) if ai_secondary else "なし"
        new_sec = ", ".join(corrected_secondary) if corrected_secondary else "なし"
        log(f"    副分類: {orig_sec} -> {new_sec}")
    log("  保存しますか？ (y/n)")
    raw = input("  > ").strip().lower()
    if raw != "y":
        log("  キャンセルしました。")
        return False

    save_correction(conn, obs_id, text, ai_primary, corrected_primary, score,
                    original_secondary=ai_secondary,
                    corrected_secondary=corrected_secondary)
    log("  保存しました。")
    if debug_mode:
        corr_row = conn.execute(
            "SELECT feedback_type, feedback_trace, feedback_diff "
            "FROM corrections WHERE observation_id = ? "
            "ORDER BY id DESC LIMIT 1", (obs_id,)
        ).fetchone()
        if corr_row:
            ft = corr_row[0] or ""
            trace_db = json.loads(corr_row[1]) if corr_row[1] else {}
            log(f"    [DEBUG] feedback_type: {ft}")
            fc = trace_db.get("failure_code", "")
            cp = trace_db.get("classification_path", [])
            if fc:
                log(f"    [DEBUG] failure_code: {fc}")
            if cp:
                log(f"    [DEBUG] classification_path: {' -> '.join(cp)}")
    return True


def show_observation_history(conn, limit: int = 20):
    """過去の観測履歴を一覧表示する。"""
    rows = conn.execute(
        "SELECT o.id, o.timestamp, o.input_text, "
        "oa.primary_event_id, o.corrected_event "
        "FROM observations o "
        "LEFT JOIN observation_analysis oa ON o.id = oa.observation_id "
        "ORDER BY o.id DESC LIMIT ?",
        (limit,)
    ).fetchall()
    if not rows:
        log("  観測履歴がありません。")
        return
    log("")
    log(f"  ── 観測履歴（最新{len(rows)}件）──")
    for obs_id, ts, text, primary_eid, corrected in rows:
        preview = text[:30] + ("..." if len(text) > 30 else "")
        primary_name = get_event_display_name(conn, primary_eid) if primary_eid else "不明"
        if corrected:
            log(f"    [{obs_id}] {ts} | {primary_name} → {corrected} | {preview}")
        else:
            log(f"    [{obs_id}] {ts} | {primary_name} | {preview}")
    log("")
    log("  訂正する場合: /fix <観測ID>")
    log("")


def handle_past_correction(conn, obs_id: int, debug_mode: bool = False) -> bool:
    """過去の観測を訂正する。"""
    obs = conn.execute(
        "SELECT input_text, ai_event_type, ai_confidence "
        "FROM observations WHERE id = ?", (obs_id,)
    ).fetchone()
    if not obs:
        log(f"  観測ID {obs_id} が見つかりません。")
        return False
    text = obs[0] or ""
    ai_primary = obs[1] or "不明"
    score = obs[2] or 0

    oa = conn.execute(
        "SELECT primary_event_id, secondary_event_ids, final_result "
        "FROM observation_analysis WHERE observation_id = ? "
        "ORDER BY analysis_id DESC LIMIT 1", (obs_id,)
    ).fetchone()
    if oa:
        ai_primary = get_event_display_name(conn, oa[0]) or ai_primary
        ai_secondary_raw = oa[1] or "[]"
        try:
            ai_secondary_ids = json.loads(ai_secondary_raw)
            ai_secondary = [get_event_display_name(conn, eid) for eid in ai_secondary_ids]
            ai_secondary = [s for s in ai_secondary if s]
        except (json.JSONDecodeError, TypeError):
            ai_secondary = []
        if oa[2]:
            try:
                final = json.loads(oa[2])
                ai_sc = final.get("state_change", [])
            except (json.JSONDecodeError, TypeError):
                ai_sc = []
        else:
            ai_sc = []
    else:
        ai_secondary = []
        ai_sc = []

    log(f"  観測ID: {obs_id}")
    return handle_correction_ui(
        conn, obs_id, text, ai_primary, ai_secondary, ai_sc, score,
        debug_mode=debug_mode)

RULE_GEN_INTERVAL = 10

def check_rule_generation(conn, model: str = "", host: str = "",
                          timeout: int = 30, force: bool = False):
    count = get_correction_count(conn)
    if (count > 0 and count % RULE_GEN_INTERVAL == 0) or force:
        if model:
            try:
                _generate_rules(conn, model, host, timeout)
            except Exception:
                pass


def _is_nonsensical(pattern: str) -> bool:
    text = pattern.strip()
    if not text:
        return True
    if len(text) < 2:
        return True
    nonsense_markers = ["例文", "サンプル", "ダミー", "例)", "（例）", "(例)", "例：", "例:"]
    for marker in nonsense_markers:
        if marker in text:
            return True
    useless_patterns = ["の子例", "あはち"]
    for up in useless_patterns:
        if up in text:
            return True
    if len(set(text)) == 1:
        return True
    return False


def _is_generic_pattern(pattern: str, event: str) -> bool:
    """一般名詞・イベント名そのものをpatternとして許可しない"""
    text = pattern.strip()
    if not text:
        return True
    if text == event:
        return True
    generic_nouns = {
        "仕事", "ゲーム", "疲労", "睡眠", "感情",
        "ポジティブ", "ネガティブ", "雑談",
        "作業", "食事", "遊び", "遊戯", "休憩",
        "嬉しい", "悲しい", "楽しい", "つらい",
        "元気", "眠い", "疲れた",
    }
    if text in generic_nouns:
        return True
    return False


def _extract_rules_from_response(raw: str) -> list | None:
    cleaned = re.sub(r'```(?:json)?', '', raw).strip()
    json_str = None

    brace_start = cleaned.find('{')
    brace_end = cleaned.rfind('}')
    bracket_start = cleaned.find('[')
    bracket_end = cleaned.rfind(']')

    if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
        candidate = cleaned[brace_start:brace_end + 1]
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                rules = parsed.get("rules", [])
                if isinstance(rules, list):
                    return rules
                return [parsed]
            return parsed if isinstance(parsed, list) else None
        except json.JSONDecodeError:
            json_str = candidate

    if bracket_start != -1 and bracket_end != -1 and bracket_end > bracket_start:
        candidate = cleaned[bracket_start:bracket_end + 1]
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            if json_str is None:
                json_str = candidate

    if json_str:
        stripped = json_str.strip()
        if stripped.startswith('['):
            try:
                wrapped = '{"rules": ' + stripped + '}'
                return json.loads(wrapped).get("rules", [])
            except json.JSONDecodeError:
                pass
        try:
            fixed = re.sub(r',\s*([}\]])', r'\1', stripped)
            parsed = json.loads(fixed)
            if isinstance(parsed, dict):
                return parsed.get("rules", [parsed])
            return parsed if isinstance(parsed, list) else None
        except json.JSONDecodeError:
            pass

    return None


def run_learn(conn, model: str, host: str, timeout: int):
    start = datetime.datetime.now()
    _generate_rules(conn, model, host, timeout)
    elapsed = (datetime.datetime.now() - start).total_seconds()
    log(f"  [学習完了] 処理時間: {elapsed:.1f}秒")


def _generate_rules(conn, model: str, host: str, timeout: int):
    log("  [学習開始] 自己学習処理を開始します")
    gen_start = datetime.datetime.now()
    step_start = gen_start
    log("  [1/4] フィードバック履歴を取得中...")

    corrections = conn.execute(
        "SELECT c.input_text, c.original_event, c.corrected_event, "
        "o.ai_event_type, o.ai_estimated_state "
        "FROM corrections c "
        "LEFT JOIN observations o ON c.observation_id = o.id "
        "ORDER BY c.id DESC LIMIT 30"
    ).fetchall()

    if not corrections:
        log("  [スキップ] フィードバック履歴がありません")
        return

    elapsed1 = (datetime.datetime.now() - step_start).total_seconds()
    log(f"  [1/4] 完了 ({len(corrections)}件, {elapsed1:.1f}秒)")

    step_start = datetime.datetime.now()
    log("  [2/4] AIプロンプトを準備中...")

    blocks = []
    for txt, orig, corr, ai_ev, ai_st in corrections:
        block = f"投稿本文:\n{txt}"
        if ai_ev:
            block += f"\n元のAI判定:\nイベント: {ai_ev}\n状態: {ai_st or ''}"
        block += f"\nフィードバック:\nイベント: {corr}"
        blocks.append(block)

    patterns_text = "\n---\n".join(blocks)

    rule_prompt = (
        "あなたはSHIO語の分析者です。\n"
        "以下のフィードバック履歴から、ユーザー固有の口癖・言い回し・表現傾向を読み取り、\n"
        "他の似た投稿にも再利用できる観測パターンを提案してください。\n"
        "\n"
        "【出力形式】必ず厳守してください。\n"
        "- JSONオブジェクトを1つだけ返してください\n"
        "- JSONを複数個出力してはいけません\n"
        "- 説明文・補足・Markdown・コードブロック・コメントは禁止\n"
        "- JSONのみ返してください\n"
        "\n"
        "返却形式（この構造以外は認められません）:\n"
        '{"rules":[{"pattern":"...","meaning":"...","event":"...","state":"...","reason":"...","confidence":60}]}\n'
        "\n"
        "【ルール数】最大3件まで。1件でも可。0件（該当なし）でも可。\n"
        "大量生成は禁止です。\n"
        "\n"
        "【event】以下の10個のみ使用可。それ以外の名前は絶対に使わない。\n"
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
        "- eventは必ず1つだけ。複数記述（例: ポジティブ感情表出/ネガティブ感情表出）は禁止\n"
        "- 存在しないイベント名（例: 負荷感情表出、メタ発言、第一候補棄却）は絶対に使わない\n"
        "\n"
        "【学習対象】ユーザー固有の口癖・言い回し・表現傾向のみ。\n"
        "以下は学習対象外です:\n"
        "- 一般常識・日本語の一般表現\n"
        "- 一度しか現れていない表現\n"
        "- 世界一般で成立するルール\n"
        "- 観測仕様を書き換えるようなルール\n"
        "\n"
        "【pattern】入力テキストをそのままpatternにしてはいけません。\n"
        "- 1単語だけの過度な一般化は禁止（例: 面談、疲労、寝る）\n"
        "- 他の似た投稿でも再利用できる程度に一般化すること\n"
        "- ただし一般化しすぎない\n"
        "NG: 面談\n"
        "NG: 疲労\n"
        "OK: 面談めんどくさい\n"
        "OK: 二度寝する\n"
        "OK: スプラしよう\n"
        "OK: お腹すいた\n"
        "\n"
        "【判断基準】\n"
        "- 新しいルールは慎重に作成してください\n"
        "- 既存ルールと意味が重複する場合は新規ルールを作らないでください\n"
        "- 辞書ではなく観測経験の要約を作るイメージで分析してください\n"
        "- 該当するルールがなければ空のrulesを返してください: {\"rules\":[]}\n"
        "\n"
        "以下が分析対象のフィードバック履歴です:\n"
        f"{patterns_text}"
    )

    payload = json.dumps({
        "model": model,
        "prompt": rule_prompt,
        "stream": False,
        "options": {"temperature": 0.2, "num_predict": 768}
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{host}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )

    elapsed2 = (datetime.datetime.now() - step_start).total_seconds()
    log(f"  [2/4] 完了 ({elapsed2:.1f}秒)")

    step_start = datetime.datetime.now()
    log(f"  [3/4] AIに送信中... (タイムアウト: {timeout}秒)")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            elapsed3 = (datetime.datetime.now() - step_start).total_seconds()
            log(f"  [3/4] AI応答受信 ({elapsed3:.1f}秒)")

            step_start = datetime.datetime.now()
            log("  [4/4] 応答を解析・保存中...")
            log("  [4/4] RAWレスポンス受信...")

            body = res.read().decode("utf-8")
            data = json.loads(body)
            raw = data.get("response", "").strip()

            log("  ================ RAW AI RESPONSE ================")
            for line in raw.splitlines():
                log(f"  | {line}")
            log("  =================================================")

            log("  [4/4] JSON抽出中...")
            parsed_rules = _extract_rules_from_response(raw)

            if parsed_rules is None:
                brace_start = raw.find('{')
                brace_end = raw.rfind('}')
                bracket_start = raw.find('[')
                bracket_end = raw.rfind(']')
                extracted = ""
                if brace_start != -1 and brace_end != -1 and brace_end > brace_start:
                    extracted = raw[brace_start:brace_end + 1]
                elif bracket_start != -1 and bracket_end != -1 and bracket_end > bracket_start:
                    extracted = raw[bracket_start:bracket_end + 1]
                log("  [エラー] JSON解析に失敗しました")
                log(f"  [デバッグ] 解析失敗理由: 有効なJSON構造が見つかりません")
                log(f"  [デバッグ] 抽出試行文字列: {extracted[:300]}")
                log("  [デバッグ] 生レスポンスは RAW AI RESPONSE を参照してください")
                elapsed4 = (datetime.datetime.now() - step_start).total_seconds()
                log(f"  [4/4] 解析失敗 ({elapsed4:.1f}秒)")
                return

            log(f"  [4/4] JSON解析成功 ({len(parsed_rules)}件のルール候補)")
            log("  [4/4] ルール検証・保存中...")

            # --- dict のみ抽出 ---
            valid_rules = [r for r in parsed_rules if isinstance(r, dict)]
            raw_count = len(valid_rules)

            # --- 重複除去 (pattern + event で同一視為) ---
            deduped = []
            seen_keys = set()
            for rule in valid_rules:
                p = (rule.get("pattern") or rule.get("phrase") or "").strip()
                e = (rule.get("event") or "").strip()
                key = (p, e)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                deduped.append(rule)
            dedup_count = raw_count - len(deduped)

            # --- バリデーション・保存 ---
            count = 0
            skip_count = 0
            for rule in deduped:
                pattern = (rule.get("pattern") or rule.get("phrase") or "").strip()
                meaning = (rule.get("meaning") or "").strip()
                event = (rule.get("event") or "").strip()
                state = (rule.get("state") or "").strip()
                reason = (rule.get("reason") or rule.get("reasoning") or "").strip()
                try:
                    conf = int(rule.get("confidence", 50))
                except (ValueError, TypeError):
                    conf = 50

                if not pattern:
                    skip_count += 1
                    continue
                if not event:
                    skip_count += 1
                    continue
                if event not in ALLOWED_EVENTS:
                    skip_count += 1
                    continue
                if _is_nonsensical(pattern):
                    skip_count += 1
                    continue
                if _is_generic_pattern(pattern, event):
                    skip_count += 1
                    continue
                if conf < 0 or conf > 100:
                    skip_count += 1
                    continue
                if not reason:
                    skip_count += 1
                    continue

                if not meaning:
                    meaning = pattern
                conf = max(0, min(conf, 100))

                save_memory(conn, pattern, event, state,
                            confidence=min(conf, 60),
                            source="ai_rule", memory_type="rule",
                            pattern=pattern, meaning=meaning,
                            reason_text=reason,
                            primary_event_id=get_event_id(conn, event),
                            rule_version=RULE_VERSION)
                count += 1

            elapsed4 = (datetime.datetime.now() - step_start).total_seconds()
            total_elapsed = (datetime.datetime.now() - gen_start).total_seconds()
            log(f"  [4/4] 保存完了 ({elapsed4:.1f}秒)")
            log(f"  [検証] AI生成: {raw_count}件 → 重複除去: {dedup_count}件 → 品質チェック除外: {skip_count}件 → 保存: {count}件")
            log(f"  [rule_version] {RULE_VERSION}")

            # --- learn_history 保存 ---
            raw_dump = raw[:10000] if raw else ""
            json_dump = json.dumps(parsed_rules, ensure_ascii=False)[:10000] if parsed_rules else ""
            conn.execute(
                "INSERT INTO learn_history "
                "(executed_at, rule_version, input_count, raw_response, json_data, "
                "ai_generated, dedup_removed, quality_removed, saved, elapsed_seconds) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (gen_start.strftime("%Y-%m-%d %H:%M:%S"), RULE_VERSION,
                 len(corrections), raw_dump, json_dump,
                 raw_count, dedup_count, skip_count, count, total_elapsed)
            )
            conn.commit()
    except urllib.error.URLError as e:
        elapsed3 = (datetime.datetime.now() - step_start).total_seconds()
        log(f"  [タイムアウト] AI応答が {timeout}秒 を超えました ({elapsed3:.1f}秒経過)")
        log(f"  [エラー] {e.reason}")
    except json.JSONDecodeError as e:
        log(f"  [エラー] AI応答のJSON解析に失敗しました: {e}")
    except Exception as e:
        log(f"  [エラー] {type(e).__name__}: {e}")


def show_learn_log(conn):
    rows = conn.execute(
        "SELECT executed_at, rule_version, input_count, ai_generated, "
        "dedup_removed, quality_removed, saved, elapsed_seconds "
        "FROM learn_history ORDER BY id DESC LIMIT 5"
    ).fetchall()
    if not rows:
        log("  学習履歴はありません")
        return
    log(f"  学習履歴 (最新{len(rows)}件):")
    for dt, ver, inp, ai, dedup, qual, sav, elapsed in rows:
        log(f"    [{dt}] {ver}")
        log(f"      入力:{inp}件 → AI生成:{ai}件 → 重複除外:{dedup}件 → 品質除外:{qual}件 → 保存:{sav}件 ({elapsed:.1f}秒)")


def run_learntest(conn):
    log("  ===== Learn Test =====")
    log("")

    # --- テストデータ定義 ---
    test_rules = [
        # 正常ルール
        {"pattern": "二度寝する", "meaning": "睡眠欲求", "event": "スリープ状態",
         "state": "睡眠欲求", "reason": "二度寝の表現は睡眠欲求", "confidence": 70},
        # 重複ルール（pattern+event 同一）
        {"pattern": "二度寝する", "meaning": "睡眠", "event": "スリープ状態",
         "state": "", "reason": "理由だけ異なる重複", "confidence": 70},
        # 存在しないevent
        {"pattern": "面談めんどくさい", "meaning": "負担感", "event": "負荷感情表出",
         "state": "", "reason": "面談は負担", "confidence": 80},
        # confidence範囲外
        {"pattern": "お腹すいた", "meaning": "空腹", "event": "燃料補給",
         "state": "", "reason": "お腹すいたは空腹", "confidence": 150},
        # reason空
        {"pattern": "配信見てる", "meaning": "視聴", "event": "雑談",
         "state": "", "reason": "", "confidence": 60},
        # pattern空
        {"pattern": "", "meaning": "test", "event": "雑談",
         "state": "", "reason": "空pattern", "confidence": 50},
        # 一般名詞pattern
        {"pattern": "仕事", "meaning": "労働", "event": "稼働状態（タスク処理中）",
         "state": "", "reason": "仕事は労働", "confidence": 60},
        # 正常ルール2
        {"pattern": "スプラしよう", "meaning": "プレイ意思", "event": "遊戯モード",
         "state": "", "reason": "スプラはゲーム", "confidence": 80},
    ]

    # --- JSON チェック ---
    json_ok = all(isinstance(r, dict) and "pattern" in r and "event" in r for r in test_rules)
    log(f"  JSONチェック {'PASS' if json_ok else 'FAIL'}")

    # --- 重複除去 ---
    deduped = []
    seen = set()
    for r in test_rules:
        key = (r["pattern"], r["event"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(r)
    dedup_ok = len(deduped) == len(test_rules) - 1
    log(f"  重複除去 {'PASS' if dedup_ok else 'FAIL'}")

    # --- イベントチェック ---
    event_invalid = [r for r in deduped if r["event"] not in ALLOWED_EVENTS]
    event_ok = len(event_invalid) > 0
    log(f"  イベントチェック {'PASS' if event_ok else 'FAIL'}")

    # --- confidence チェック ---
    event_valid = [r for r in deduped if r["event"] in ALLOWED_EVENTS]
    conf_invalid = [r for r in event_valid if not (0 <= r["confidence"] <= 100)]
    conf_ok = len(conf_invalid) > 0
    log(f"  confidenceチェック {'PASS' if conf_ok else 'FAIL'}")

    # --- reason チェック ---
    conf_valid = [r for r in event_valid if 0 <= r["confidence"] <= 100]
    reason_invalid = [r for r in conf_valid if not r.get("reason", "").strip()]
    reason_ok = len(reason_invalid) > 0
    log(f"  reasonチェック {'PASS' if reason_ok else 'FAIL'}")

    # --- pattern チェック ---
    reason_valid = [r for r in conf_valid if r.get("reason", "").strip()]
    pattern_bad = [r for r in reason_valid
                   if not r["pattern"].strip()
                   or _is_nonsensical(r["pattern"])
                   or _is_generic_pattern(r["pattern"], r["event"])]
    pattern_ok = len(pattern_bad) > 0
    log(f"  patternチェック {'PASS' if pattern_ok else 'FAIL'}")

    # --- 正常保存 ---
    saved = [r for r in reason_valid
             if r["pattern"].strip()
             and not _is_nonsensical(r["pattern"])
             and not _is_generic_pattern(r["pattern"], r["event"])]
    save_ok = len(saved) >= 1
    log(f"  正常保存 {'PASS' if save_ok else 'FAIL'}")

    log("")
    log("  ---")
    total = 7
    passed = sum([json_ok, dedup_ok, event_ok, conf_ok, reason_ok, pattern_ok, save_ok])
    log(f"  Result")
    log(f"  {passed} / {total} PASS")
    log("")


def generate_journal(conn, model: str = "", host: str = "",
                     timeout: int = 30, force: bool = False,
                     date_override: str = ""):
    today = date_override or datetime.datetime.now().strftime("%Y-%m-%d")
    existing = conn.execute(
        "SELECT id, ai_summary FROM observation_journal WHERE date = ?", (today,)
    ).fetchone()

    today_obs = conn.execute(
        "SELECT id, event_type, estimated_state, corrected_event, "
        "ai_event_type, secondary_events FROM observations "
        "WHERE post_date_jst = ?", (today,)
    ).fetchall()

    today_corrections = conn.execute(
        "SELECT COUNT(*) FROM corrections WHERE date(timestamp) = ?",
        (today,)
    ).fetchone()[0]
    if today_corrections is None:
        today_corrections = 0

    if not today_obs and not existing and not force:
        return
    if not today_obs:
        if existing:
            log(f"  本日の観測日誌は既に保存されています")
            return
        return

    total = len(today_obs)
    obs_ids = [row[0] for row in today_obs]
    first_obs_id = min(obs_ids) if obs_ids else 0
    last_obs_id = max(obs_ids) if obs_ids else 0
    event_count = {}
    for obs_id, ev_type, ev_state, corr, ai_ev, se_json in today_obs:
        final_ev = corr or ai_ev or ev_type
        event_count[final_ev] = event_count.get(final_ev, 0) + 1

    sorted_events = sorted(event_count.items(), key=lambda x: x[1], reverse=True)
    event_pct = {ev: round(cnt / total * 100, 1) for ev, cnt in sorted_events}
    breakdown_json = json.dumps(event_pct, ensure_ascii=False)

    new_exprs = conn.execute(
        "SELECT phrase FROM learning_memory WHERE date(created_at) = ? "
        "ORDER BY id DESC LIMIT 10", (today,)
    ).fetchall()
    new_expr_str = "、".join(r[0] for r in new_exprs)

    summary = ""
    if model and len(today_obs) >= 3:
        try:
            top_events = "\n".join(f"{ev}: {cnt}件" for ev, cnt in sorted_events[:5])
            prompt = (
                f"以下は本日({today})の観測記録です。\n\n"
                f"総投稿数: {total}\n"
                f"イベント内訳:\n{top_events}\n"
                f"フィードバック件数: {today_corrections}\n"
                f"新しい表現: {new_expr_str or 'なし'}\n\n"
                f"この観測日を2〜3行で要約してください。"
            )
            payload = json.dumps({
                "model": model, "prompt": prompt,
                "stream": False,
                "options": {"temperature": 0.3, "num_predict": 200}
            }).encode("utf-8")
            req = urllib.request.Request(
                f"{host}/api/generate", data=payload,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as res:
                body = res.read().decode("utf-8")
                data = json.loads(body)
                summary = data.get("response", "").strip()
        except Exception:
            summary = ""

    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    journal_model = model if summary else ""
    journal_prompt_version = JOURNAL_PROMPT_VERSION if summary else ""
    if existing:
        conn.execute(
            "UPDATE observation_journal SET post_count = ?, event_breakdown = ?, "
            "correction_count = ?, new_expressions = ?, ai_summary = ?, "
            "ai_model = ?, prompt_version = ?, updated_at = ?, "
            "first_obs_id = ?, last_obs_id = ?, "
            "generation_count = generation_count + 1 WHERE date = ?",
            (total, breakdown_json, today_corrections, new_expr_str, summary,
             journal_model, journal_prompt_version, now,
             first_obs_id, last_obs_id, today)
        )
    else:
        conn.execute(
            "INSERT INTO observation_journal "
            "(date, post_count, event_breakdown, correction_count, "
            "new_expressions, ai_summary, created_at, ai_model, prompt_version, "
            "updated_at, first_obs_id, last_obs_id, generation_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (today, total, breakdown_json, today_corrections,
             new_expr_str, summary, now, journal_model, journal_prompt_version,
             now, first_obs_id, last_obs_id, 1)
        )
    conn.commit()

    log("")
    log("  " + "-" * 48)
    log(f"  本日の観測を日誌へ保存しました")
    log(f"  日付: {today}")
    log(f"  投稿数: {total}")
    log(f"  フィードバック件数: {today_corrections}")
    for ev, cnt in sorted_events:
        pct = event_pct[ev]
        bar = "█" * int(pct / 5) + "░" * (20 - int(pct / 5))
        log(f"  {ev:<20s} {pct:5.1f}% ({cnt}件) {bar}")
    if new_expr_str:
        log(f"  新しい表現: {new_expr_str}")
    if summary:
        log(f"  AI要約: {summary}")
    log("  " + "-" * 48)


def clear_nostr_data(conn):
    deleted = conn.execute(
        "DELETE FROM observations WHERE source_type = 'nostr'"
    ).rowcount
    conn.commit()
    log("=" * 56)
    log("  Nostr観測データ削除")
    log("=" * 56)
    log(f"  Nostr由来の観測データ {deleted} 件を削除しました。")
    log("  手動観測ログは維持されています。")
    log("=" * 56)
    if NOSTR_STATE_PATH.exists():
        NOSTR_STATE_PATH.unlink()
        log("  観測状態ファイル(nostr_state.json)も初期化しました。")
    log("")


def show_history(conn, limit: int = 10):
    rows = conn.execute(
        "SELECT timestamp, input_text, event_type, confidence_score "
        "FROM observations ORDER BY id DESC LIMIT ?",
        (limit,)
    ).fetchall()
    if not rows:
        log("  （観測履歴はまだありません）")
        return
    for ts, txt, evt, sc in reversed(rows):
        corr_mark = ""
        log(f"  [{ts}] {txt[:30]:<30s} -> {evt} [{sc}]{corr_mark}")


def select_mode() -> str:
    log("=" * 56)
    log("  SHIO.exe 観測モード選択")
    log("=" * 56)
    log("  1. 手動観測モード")
    log("    手動でテキストを入力して観測・分類します。")
    log("  2. Nostr観測モード")
    log("    config.jsonの設定に従いNostr投稿を自動監視します。")
    log("  3. Nostr観測データ削除")
    log("    Nostr由来の観測データを全て削除します（手動ログは維持）。")
    log("=" * 56)
    while True:
        choice = input("\n  モード番号を選択 (1-3): ").strip()
        if choice == "1":
            return "manual"
        elif choice == "2":
            return "nostr"
        elif choice == "3":
            return "clear_nostr"
        else:
            log("  1-3 を入力してください。")


def manual_main(conn):
    last_input_time = None
    config = load_config()
    ai_cfg = config.get("ai", {}) if config else {}
    ai_enabled = ai_cfg.get("enabled", False)
    ai_model = ai_cfg.get("model", "llama3.2:1b")
    ai_host = ai_cfg.get("ollama_host", "http://localhost:11434")
    ai_timeout = ai_cfg.get("timeout", 30)
    ai_use_memory = ai_cfg.get("use_memory", False)
    debug_mode = config.get("debug", False) if config else False

    # ドメインキーワード辞書の読み込み（configで上書き・追加可能）
    domain_keywords = dict(DEFAULT_DOMAIN_KEYWORDS)
    config_kw = config.get("domain_keywords", {}) if config else {}
    for cat, words in config_kw.items():
        if cat in domain_keywords:
            existing = set(w.lower() for w in domain_keywords[cat])
            for w in words:
                if w.lower() not in existing:
                    domain_keywords[cat].append(w)
        else:
            domain_keywords[cat] = list(words)

    # 直前の観測情報（フィードバック用）
    last_obs_id = None
    last_content = ""
    last_result = None
    last_score = 0
    last_secondary_events = []

    log("=" * 56)
    log("  SHIO.exe 観測モード - 手動観測")
    log("  終了: exit / quit / Ctrl+C")
    log("")
    log("  フィードバック")
    log("    /feedback          観測後にインタラクティブUIで選択")
    log("")
    log("  観測記録")
    log("    /history           過去の観測履歴を表示")
    log("    /fix <ID>          過去の観測を訂正")
    log("    /journal           今日の観測日誌を保存")
    log("    /memory            過去の観測記憶を確認")
    log("")
    log("  振り返り")
    log("    /accuracy          観測一致率を確認")
    log("    /reflections       過去の観測補足履歴を確認")
    log("")
    log("  管理")
    log("    /rules             蓄積ルールを確認")
    log("    /learn             観測経験からルールを更新")
    log("    /learnlog          学習実行履歴を確認")
    log("    /learntest         学習ロジックの自己診断")
    log("=" * 56)

    while True:
        try:
            raw = input("\n>>> ")
        except (EOFError, KeyboardInterrupt):
            log("")
            break

        text = raw.strip()
        if not text:
            continue
        if text.lower() in ("exit", "quit"):
            break

        if text.startswith("/history"):
            try:
                n = int(text.split()[1]) if len(text.split()) > 1 else 10
            except ValueError:
                n = 10
            show_history(conn, n)
            continue

        if text in ("/memory", "/m"):
            rows = conn.execute(
                "SELECT phrase, event, state, confidence, count, source, memory_type "
                "FROM learning_memory ORDER BY count DESC LIMIT 30"
            ).fetchall()
            log(f"  学習記憶 ({len(rows)}件):")
            for p, e, s, c, cnt, src, mtype in rows:
                tag = "[RULE]" if mtype == "rule" else "[MEMO]"
                log(f"    {tag} {p} → {e} (確信度:{c}, 観測:{cnt}回, {src})")
            continue

        if text.startswith("/rules"):
            rules = conn.execute(
                "SELECT phrase, event, state, confidence, count "
                "FROM learning_memory WHERE memory_type = 'rule' "
                "ORDER BY count DESC"
            ).fetchall()
            log(f"  AI生成ルール ({len(rules)}件):")
            for p, e, s, c, cnt in rules[:20]:
                log(f"    [{e}] {p} (確信度:{c}, 観測:{cnt}回)")
            continue

        if text in ("/learn", "/l"):
            log("  自己学習を実行中...")
            run_learn(conn, ai_model, ai_host, ai_timeout)
            continue

        if text in ("/learnlog", "/ll"):
            show_learn_log(conn)
            continue

        if text in ("/learntest", "/lt"):
            run_learntest(conn)
            continue

        if text in ("/feedback", "/fb") and last_obs_id:
            handle_correction_ui(
                conn, last_obs_id, last_content,
                last_result.get("primary_event") or last_result.get("event"),
                last_secondary_events or [], [], last_score,
                debug_mode=debug_mode)
            continue

        if text in ("/history", "/hist"):
            show_observation_history(conn)
            continue

        if text.startswith("/fix "):
            try:
                fix_id = int(text.split()[1])
                handle_past_correction(conn, fix_id, debug_mode=debug_mode)
            except (ValueError, IndexError):
                log("  用法: /fix <観測ID>")
            continue

        if text == "/journal":
            log("  観測日誌を生成中...")
            generate_journal(conn, ai_model, ai_host, ai_timeout, force=True)
            continue

        if text == "/reflections":
            rows = conn.execute(
                "SELECT phrase, predicted_event, corrected_event, "
                "reason, times_repeated, predicted_secondary, corrected_secondary "
                "FROM reflection_memory "
                "ORDER BY times_repeated DESC, last_seen DESC LIMIT 20"
            ).fetchall()
            log(f"  過去の観測補足 ({len(rows)}件):")
            for p, pe, ce, r, tr, pse, cse in rows:
                log(f"    [{tr}回] {p}")
                log(f"      AI観測: {pe}" + (f" (+{pse})" if pse else ""))
                log(f"      フィードバック: {ce}" + (f" (+{cse})" if cse else ""))
            continue

        if text in ("/accuracy", "/acc"):
            total = conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0]
            log(f"  === 観測一致率サマリー (全{total}件) ===")
            if total == 0:
                log("  フィードバック履歴なし")
            else:
                # イベント別フィードバック回数
                rows = conn.execute(
                    "SELECT original_event_id, corrected_event_id, COUNT(*) as cnt "
                    "FROM corrections WHERE original_event_id != corrected_event_id "
                    "GROUP BY original_event_id, corrected_event_id "
                    "ORDER BY cnt DESC LIMIT 10"
                ).fetchall()
                if rows:
                    log("  [フィードバック トップ10]")
                    for orig, corr, cnt in rows:
                        orig_name = get_event_display_name(conn, orig)
                        corr_name = get_event_display_name(conn, corr)
                        log(f"    {orig_name} -> {corr_name}: {cnt}回")
                # よくフィードバックされるAI観測
                rows2 = conn.execute(
                    "SELECT original_event_id, COUNT(*) as cnt "
                    "FROM corrections WHERE original_event_id != corrected_event_id "
                    "GROUP BY original_event_id ORDER BY cnt DESC LIMIT 5"
                ).fetchall()
                if rows2:
                    log("  [よくフィードバックされるAI観測]")
                    for orig, cnt in rows2:
                        orig_name = get_event_display_name(conn, orig)
                        log(f"    {orig_name}: {cnt}回")
                # state_change 訂正件数
                sc_corr = conn.execute(
                    "SELECT COUNT(*) FROM corrections "
                    "WHERE original_state_change != corrected_state_change"
                ).fetchone()[0]
                if sc_corr:
                    log(f"  [state_change補足]: {sc_corr}件")
                # 直近のフィードバック5件
                recent = conn.execute(
                    "SELECT observation_id, original_event_id, corrected_event_id, created_at "
                    "FROM corrections ORDER BY id DESC LIMIT 5"
                ).fetchall()
                if recent:
                    log("  [直近のフィードバック]")
                    for oid, orig, corr, ts in recent:
                        orig_name = get_event_display_name(conn, orig)
                        corr_name = get_event_display_name(conn, corr)
                        log(f"    obs#{oid}: {orig_name} -> {corr_name} ({ts})")
            log("  " + "-" * 48)
            continue

        now = datetime.datetime.now()
        elapsed = 0.0
        elapsed_str = "（初回観測）"
        sleep_note = ""
        if last_input_time is not None:
            elapsed = (now - last_input_time).total_seconds()
            elapsed_str = format_elapsed(elapsed)
            if elapsed > SLEEP_THRESHOLD_SEC:
                sleep_note = f"  ※ 前回から{elapsed_str}経過。スリープ候補。"

        last_input_time = now

        result = analyze(text)
        score = CONFIDENCE_MAP.get(result["event"], 0)
        clabel = confidence_label(score)

        ai_result = None
        reflection_hits = []
        memory_hits = []
        ai_time_ms = 0
        if ai_enabled:
            try:
                if ai_use_memory:
                    memory_hits = search_memory(conn, text)
                    reflection_hits = search_reflection(conn, text)
                t_start = datetime.datetime.now()
                ai_result = ai_analyze(text, model=ai_model,
                                       host=ai_host, timeout=ai_timeout,
                                       memory_examples=memory_hits,
                                       reflection_memory=reflection_hits,
                                       keyword_result=result,
                                       use_memory=ai_use_memory,
                                       domain_keywords=domain_keywords)
                ai_time_ms = int((datetime.datetime.now() - t_start).total_seconds() * 1000)
            except Exception:
                ai_result = None

        # Determine primary event and secondary events
        if ai_result:
            primary_event = ai_result.get("primary_event") or ai_result.get("event")
            secondary_events = ai_result.get("secondary_events", [])
        else:
            primary_event = result["event"]
            secondary_events = []

        fc = _determine_failure_code(ai_result, ai_enabled)
        obs_id = save_observation(conn, text, result, elapsed, ai_result=ai_result,
                                  primary_event=primary_event,
                                  secondary_events=secondary_events,
                                  failure_code=fc)

        # 直前の観測情報を保存（フィードバック用）
        last_obs_id = obs_id
        last_content = text
        last_result = ai_result or result
        last_score = score
        last_secondary_events = secondary_events

        if ai_result:
            trace = _build_classification_trace(
                text, result, ai_result, ai_enabled,
                bool(memory_hits), domain_keywords)
            save_ai_analysis(conn, obs_id, ai_result,
                             keyword_result=result,
                             memory_hits=memory_hits,
                             reflection_hits=reflection_hits,
                             ai_time_ms=ai_time_ms,
                             raw_response=ai_result.get("raw_response", ""),
                             trace=trace)
            save_state_changes(conn, obs_id, ai_result.get("state_change", []))

        log("")
        log("  [SHIO.exe OBSERVATION LOG]")
        log(f"  日時: {now.strftime('%Y-%m-%d %H:%M:%S')}")
        log(f"  入力: {text}")
        if ai_result:
            ai_clabel = confidence_label(ai_result["confidence"])
            primary = ai_result.get('primary_event') or ai_result.get('event')
            log(f"  AI観測")
            log(f"    主分類: {primary} (自信:{ai_clabel})")
            se = ai_result.get("secondary_events", [])
            if se:
                log(f"    副分類: {', '.join(se)}")
            sc = ai_result.get("state_change", [])
            if sc:
                sc_desc = [f"{s['type']}:{s['delta']}" for s in sc]
                log(f"    状態変化: {', '.join(sc_desc)}")
            log(f"    理由: {ai_result['reason']}")
            log(f"    モデル: {ai_result['model']}")
            if debug_mode:
                raw_resp = ai_result.get("raw_response", "")
                if raw_resp:
                    preview = raw_resp[:200] + ("..." if len(raw_resp) > 200 else "")
                    log(f"    [DEBUG] 生応答: {preview}")
                if reflection_hits:
                    log(f"    [DEBUG] 過去失敗参照: {len(reflection_hits)}件")
                if trace:
                    log(f"    [DEBUG] ── 分類根拠 ──")
                    # バージョン
                    ver = trace.get("versions", {})
                    log(f"      バージョン: prompt={ver.get('prompt')} analysis={ver.get('analysis')} "
                        f"rule={ver.get('rule')} keyword={ver.get('keyword')}")
                    # confidence根拠
                    cs = trace.get("confidence_sources", [])
                    log(f"      confidence根拠: {', '.join(cs)}")
                    # ドメインカテゴリ
                    dom = trace.get("domain", {})
                    for cat, hits in dom.items():
                        if hits:
                            log(f"      ドメイン({cat}): {', '.join(hits)}")
                    # failure_code
                    fc = trace.get("failure_code", "NONE")
                    if fc != "NONE":
                        log(f"      failure_code: {fc}")
                    # 分類経路
                    cp = trace.get("classification_path", [])
                    log(f"      分類経路: {' → '.join(cp)}")
        else:
            log(f"  キーワード分類のみ: {result['event']} / {result['state']} (信頼度:{score})")
        log(f"  前回からの間隔: {elapsed_str}{sleep_note}")
        log("  " + "-" * 48)

        ai_sc = ai_result.get("state_change", []) if ai_result else []
        corrected = handle_correction_ui(
            conn, obs_id, text,
            primary_event, secondary_events, ai_sc, score,
            debug_mode=debug_mode)
        if corrected:
            check_rule_generation(conn, ai_model, ai_host, ai_timeout)
            log("  " + "-" * 48)

    conn.close()
    log("\n  SHIO.exe Debugger 観測終了。")


def nostr_main(conn):
    log("=" * 56)
    log("  SHIO.exe 観測モード - Nostr観測")
    log("  終了: Ctrl+C または exit と入力")
    log("=" * 56)
    log("")

    config = load_config()
    if config is None:
        log("  [エラー] config.json が見つからないか読み込めません。")
        log("  config.json を設置してから再実行してください。")
        return

    nostr_cfg = config.get("nostr", {})
    ai_cfg = config.get("ai", {})
    raw_pubkey = nostr_cfg.get("target_pubkey", "").strip()
    relay_url = nostr_cfg.get("relay", "wss://yabu.me")
    ai_enabled = ai_cfg.get("enabled", False)
    ai_model = ai_cfg.get("model", "llama3.2:1b")
    ai_host = ai_cfg.get("ollama_host", "http://localhost:11434")
    ai_timeout = ai_cfg.get("timeout", 30)
    ai_use_memory = ai_cfg.get("use_memory", False)
    debug_mode = config.get("debug", False)

    # ドメインキーワード辞書の読み込み（configで上書き・追加可能）
    domain_keywords = dict(DEFAULT_DOMAIN_KEYWORDS)
    config_kw = config.get("domain_keywords", {}) if config else {}
    for cat, words in config_kw.items():
        if cat in domain_keywords:
            existing = set(w.lower() for w in domain_keywords[cat])
            for w in words:
                if w.lower() not in existing:
                    domain_keywords[cat].append(w)
        else:
            domain_keywords[cat] = list(words)

    if not raw_pubkey:
        log("  [エラー] config.json に pubkey が設定されていません。")
        log("  config.json を編集して監視対象のpubkeyを設定してください。")
        return

    pubkey = pubkey_to_hex(raw_pubkey)
    if pubkey is None:
        log(f"  [エラー] 無効なpubkey形式です: {raw_pubkey[:20]}...")
        log("  hex (64文字) または npub 形式で指定してください。")
        return

    last_since = read_last_since()
    if last_since is None:
        today = datetime.datetime.now(datetime.timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        last_since = int(today.timestamp())
        since_label = "本日0時(UTC)"
    else:
        since_label = datetime.datetime.fromtimestamp(
            last_since, tz=datetime.timezone.utc
        ).strftime("%Y-%m-%d %H:%M:%S")

    log(f"  リレー: {relay_url}")
    log(f"  対象pubkey: {pubkey[:16]}...")
    log(f"  取得対象: {since_label} 以降")
    log(f"  リレー接続中...")
    sys.stdout.flush()

    observer = NostrObserver(pubkey, relay_url, since=last_since)
    observer.start()

    stop_event = threading.Event()

    def stdin_listener():
        nonlocal last_obs_id, last_content, last_result, last_score, last_secondary_events
        local_conn = get_db_conn()
        try:
            while not stop_event.is_set():
                try:
                    if msvcrt:
                        if msvcrt.kbhit():
                            cmd = sys.stdin.readline().strip()
                            if cmd.lower() in ("exit", "quit"):
                                stop_event.set()
                                break
                            if cmd == "!feedback" and last_obs_id:
                                corrected = handle_correction_ui(
                                    local_conn, last_obs_id, last_content,
                                    last_result.get("primary_event") or last_result.get("event"),
                                    last_secondary_events or [], [], last_score,
                                    debug_mode=debug_mode)
                                if corrected:
                                    check_rule_generation(local_conn, ai_model, ai_host, ai_timeout)
                            elif cmd.startswith("!feedbacksc ") and last_obs_id:
                                sc_str = cmd[len("!feedbacksc "):].strip()
                                parts = sc_str.split(":")
                                if len(parts) >= 2:
                                    sc_type, sc_delta = parts[0].strip(), parts[1].strip()
                                    sc_strength = parts[2].strip() if len(parts) > 2 else "medium"
                                    valid_types = [c[0] for c in STATE_CHANGE_CANDIDATES]
                                    if sc_type in valid_types and sc_delta in STATE_DELTA_CANDIDATES:
                                        current_sc = get_corrected_state_change(local_conn, last_obs_id)
                                        current_sc.append({
                                            "type": sc_type, "delta": sc_delta,
                                            "strength": sc_strength,
                                            "time_context": "present",
                                            "relative_time": None, "evidence": ""
                                        })
                                        save_correction(local_conn, last_obs_id, last_content,
                                                        last_result["event"], last_result["event"],
                                                        last_score,
                                                        original_secondary=last_secondary_events or [],
                                                        corrected_secondary=last_secondary_events or [],
                                                        corrected_state_change=current_sc)
                                        check_rule_generation(local_conn, ai_model, ai_host, ai_timeout)
                                        log(f"  state_change追加: {sc_type} {STATE_DELTA_LABELS.get(sc_delta, sc_delta)}")
                                    else:
                                        log(f"  無効: type={sc_type}, delta={sc_delta}")
                                        log(f"  type: {', '.join(valid_types)}")
                                        log(f"  delta: {', '.join(STATE_DELTA_CANDIDATES)}")
                                else:
                                    log("  形式: !feedbacksc type:delta[:strength]")
                            elif cmd in ("!history", "!hist"):
                                show_observation_history(local_conn)
                            elif cmd.startswith("!fix "):
                                try:
                                    fix_id = int(cmd.split()[1])
                                    handle_past_correction(local_conn, fix_id,
                                                          debug_mode=debug_mode)
                                except (ValueError, IndexError):
                                    log("  用法: !fix <観測ID>")
                            elif cmd == "!memory":
                                rows = local_conn.execute(
                                    "SELECT phrase, event, state, confidence, count, source, memory_type "
                                    "FROM learning_memory ORDER BY count DESC LIMIT 30"
                                ).fetchall()
                                log(f"  学習記憶 ({len(rows)}件):")
                                for p, e, s, c, cnt, src, mtype in rows:
                                    tag = "[RULE]" if mtype == "rule" else "[MEMO]"
                                    log(f"    {tag} {p} → {e} (確信度:{c}, 観測:{cnt}回, {src})")
                            elif cmd == "!rules":
                                rules = local_conn.execute(
                                    "SELECT phrase, event, state, confidence, count "
                                    "FROM learning_memory WHERE memory_type = 'rule' "
                                    "ORDER BY count DESC"
                                ).fetchall()
                                log(f"  AI生成ルール ({len(rules)}件):")
                                for p, e, s, c, cnt in rules[:20]:
                                    log(f"    [{e}] {p} (確信度:{c}, 観測:{cnt}回)")
                            elif cmd == "!learn":
                                log("  自己学習を実行中...")
                                run_learn(local_conn, ai_model, ai_host, ai_timeout)
                            elif cmd == "!learnlog":
                                show_learn_log(local_conn)
                            elif cmd == "!learntest":
                                run_learntest(local_conn)
                            elif cmd == "!journal":
                                log("  観測日誌を生成中...")
                                generate_journal(local_conn, ai_model, ai_host, ai_timeout, force=True)
                            elif cmd == "!reflections":
                                rows = local_conn.execute(
                                    "SELECT phrase, predicted_event, corrected_event, "
                                    "reason, times_repeated, predicted_secondary, corrected_secondary "
                                    "FROM reflection_memory "
                                    "ORDER BY times_repeated DESC, last_seen DESC LIMIT 20"
                                ).fetchall()
                                log(f"  過去の観測補足 ({len(rows)}件):")
                                for p, pe, ce, r, tr, pse, cse in rows:
                                    log(f"    [{tr}回] {p}")
                                    log(f"      AI観測: {pe}" + (f" (+{pse})" if pse else ""))
                                    log(f"      フィードバック: {ce}" + (f" (+{cse})" if cse else ""))
                            elif cmd == "!accuracy":
                                total = local_conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0]
                                log(f"  観測一致率サマリー (全{total}件)")
                                if total > 0:
                                    rows = local_conn.execute(
                                        "SELECT original_event_id, corrected_event_id, COUNT(*) "
                                        "FROM corrections WHERE original_event_id != corrected_event_id "
                                        "GROUP BY original_event_id, corrected_event_id ORDER BY COUNT(*) DESC LIMIT 5"
                                    ).fetchall()
                                    for orig, corr, cnt in rows:
                                        log(f"    {get_event_display_name(local_conn, orig)} -> {get_event_display_name(local_conn, corr)}: {cnt}回")
                    else:
                        cmd = input().strip()
                        if cmd.lower() in ("exit", "quit"):
                            stop_event.set()
                            break
                        if cmd == "!feedback" and last_obs_id:
                            corrected = handle_correction_ui(
                                local_conn, last_obs_id, last_content,
                                last_result.get("primary_event") or last_result.get("event"),
                                last_secondary_events or [], [], last_score,
                                debug_mode=debug_mode)
                            if corrected:
                                check_rule_generation(local_conn, ai_model, ai_host, ai_timeout)
                        elif cmd.startswith("!correctsc ") and last_obs_id:
                            sc_str = cmd[len("!correctsc "):].strip()
                            parts = sc_str.split(":")
                            if len(parts) >= 2:
                                sc_type, sc_delta = parts[0].strip(), parts[1].strip()
                                sc_strength = parts[2].strip() if len(parts) > 2 else "medium"
                                valid_types = [c[0] for c in STATE_CHANGE_CANDIDATES]
                                if sc_type in valid_types and sc_delta in STATE_DELTA_CANDIDATES:
                                    current_sc = get_corrected_state_change(local_conn, last_obs_id)
                                    current_sc.append({
                                        "type": sc_type, "delta": sc_delta,
                                        "strength": sc_strength,
                                        "time_context": "present",
                                        "relative_time": None, "evidence": ""
                                    })
                                    save_correction(local_conn, last_obs_id, last_content,
                                                    last_result["event"], last_result["event"],
                                                    last_score,
                                                    original_secondary=last_secondary_events or [],
                                                    corrected_secondary=last_secondary_events or [],
                                                    corrected_state_change=current_sc)
                                    check_rule_generation(local_conn, ai_model, ai_host, ai_timeout)
                                    log(f"  state_change追加: {sc_type} {STATE_DELTA_LABELS.get(sc_delta, sc_delta)}")
                                else:
                                    log(f"  無効: type={sc_type}, delta={sc_delta}")
                                    log(f"  type: {', '.join(valid_types)}")
                                    log(f"  delta: {', '.join(STATE_DELTA_CANDIDATES)}")
                            else:
                                log("  形式: !feedbacksc type:delta[:strength]")
                        elif cmd in ("!history", "!hist"):
                            show_observation_history(local_conn)
                        elif cmd.startswith("!fix "):
                            try:
                                fix_id = int(cmd.split()[1])
                                handle_past_correction(local_conn, fix_id,
                                                      debug_mode=debug_mode)
                            except (ValueError, IndexError):
                                log("  用法: !fix <観測ID>")
                        elif cmd == "!memory":
                            rows = local_conn.execute(
                                "SELECT phrase, event, state, confidence, count, source, memory_type "
                                "FROM learning_memory ORDER BY count DESC LIMIT 30"
                            ).fetchall()
                            log(f"  学習記憶 ({len(rows)}件):")
                            for p, e, s, c, cnt, src, mtype in rows:
                                tag = "[RULE]" if mtype == "rule" else "[MEMO]"
                                log(f"    {tag} {p} → {e} (確信度:{c}, 観測:{cnt}回, {src})")
                        elif cmd == "!rules":
                            rules = local_conn.execute(
                                "SELECT phrase, event, state, confidence, count "
                                "FROM learning_memory WHERE memory_type = 'rule' "
                                "ORDER BY count DESC"
                            ).fetchall()
                            log(f"  AI生成ルール ({len(rules)}件):")
                            for p, e, s, c, cnt in rules[:20]:
                                log(f"    [{e}] {p} (確信度:{c}, 観測:{cnt}回)")
                        elif cmd == "!learn":
                            log("  自己学習を実行中...")
                            run_learn(local_conn, ai_model, ai_host, ai_timeout)
                        elif cmd == "!learnlog":
                            show_learn_log(local_conn)
                        elif cmd == "!learntest":
                            run_learntest(local_conn)
                        elif cmd == "!journal":
                            log("  観測日誌を生成中...")
                            generate_journal(local_conn, ai_model, ai_host, ai_timeout, force=True)
                        elif cmd == "!reflections":
                            rows = local_conn.execute(
                                "SELECT phrase, predicted_event, corrected_event, "
                                "reason, times_repeated, predicted_secondary, corrected_secondary "
                                "FROM reflection_memory "
                                "ORDER BY times_repeated DESC, last_seen DESC LIMIT 20"
                            ).fetchall()
                            log(f"  過去の観測補足 ({len(rows)}件):")
                            for p, pe, ce, r, tr, pse, cse in rows:
                                log(f"    [{tr}回] {p}")
                                log(f"      AI観測: {pe}" + (f" (+{pse})" if pse else ""))
                                log(f"      フィードバック: {ce}" + (f" (+{cse})" if cse else ""))
                        elif cmd == "!accuracy":
                            total = local_conn.execute("SELECT COUNT(*) FROM corrections").fetchone()[0]
                            log(f"  観測一致率サマリー (全{total}件)")
                            if total > 0:
                                rows = local_conn.execute(
                                    "SELECT original_event_id, corrected_event_id, COUNT(*) "
                                    "FROM corrections WHERE original_event_id != corrected_event_id "
                                    "GROUP BY original_event_id, corrected_event_id ORDER BY COUNT(*) DESC LIMIT 5"
                                ).fetchall()
                                for orig, corr, cnt in rows:
                                    log(f"    {get_event_display_name(local_conn, orig)} -> {get_event_display_name(local_conn, corr)}: {cnt}回")
                except (EOFError, KeyboardInterrupt):
                    stop_event.set()
                    break
        finally:
            local_conn.close()

    listener = threading.Thread(target=stdin_listener, daemon=True)
    listener.start()

    log("  Nostr観測を開始しました。投稿を待機中...")
    log("")
    log("  フィードバック")
    log("    !feedback          AI観測メモにフィードバックを追加")
    log("")
    log("  観測記録")
    log("    !history           過去の観測履歴を表示")
    log("    !fix <ID>          過去の観測を訂正")
    log("    !journal           今日の観測日誌を保存")
    log("    !memory            過去の観測記憶を確認")
    log("")
    log("  振り返り")
    log("    !accuracy          観測一致率を確認")
    log("    !reflections       過去の観測補足履歴を確認")
    log("")
    log("  管理")
    log("    !rules             観測ルールを確認")
    log("    !learn             観測経験からルールを更新")
    log("    !learnlog          学習実行履歴を確認")
    log("    !learntest         学習ロジックの自己診断")
    log("  " + "-" * 48)

    last_event_time = None
    last_obs_id = None
    last_content = None
    last_result = None
    last_score = None
    last_secondary_events = []
    last_journal_date = ""

    try:
        while not stop_event.is_set():
            now = datetime.datetime.now()
            today_str = now.strftime("%Y-%m-%d")
            current_minutes = now.hour * 60 + now.minute

            if current_minutes >= 23 * 60 + 59 and today_str != last_journal_date:
                generate_journal(conn, ai_model, ai_host, ai_timeout, date_override=today_str)
                last_journal_date = today_str

            event = observer.get_event(timeout=1)
            if event is None:
                continue

            content = event.get("content", "")
            eid = event.get("id", "")
            created_at_ts = event.get("created_at", 0)

            nostr_time = datetime.datetime.fromtimestamp(
                created_at_ts, tz=datetime.timezone.utc
            ).strftime("%Y-%m-%d %H:%M:%S")

            existing = conn.execute(
                "SELECT id FROM observations WHERE nostr_event_id = ?",
                (eid,)
            ).fetchone()
            if existing:
                continue

            elapsed = 0.0
            elapsed_str = "（初回観測）"
            sleep_note = ""
            if last_event_time is not None:
                elapsed = (now - last_event_time).total_seconds()
                elapsed_str = format_elapsed(elapsed)
                if elapsed > SLEEP_THRESHOLD_SEC:
                    sleep_note = f"  ※ 前回から{elapsed_str}経過。スリープ候補。"

            last_event_time = now

            result = analyze(content)
            score = CONFIDENCE_MAP.get(result["event"], 0)
            clabel = confidence_label(score)

            ai_result = None
            reflection_hits = []
            memory_hits = []
            ai_time_ms = 0
            if ai_enabled:
                try:
                    if ai_use_memory:
                        memory_hits = search_memory(conn, content)
                        reflection_hits = search_reflection(conn, content)
                    t_start = datetime.datetime.now()
                    ai_result = ai_analyze(content, model=ai_model,
                                           host=ai_host, timeout=ai_timeout,
                                           memory_examples=memory_hits,
                                           reflection_memory=reflection_hits,
                                           keyword_result=result,
                                           use_memory=ai_use_memory,
                                           domain_keywords=domain_keywords)
                    ai_time_ms = int((datetime.datetime.now() - t_start).total_seconds() * 1000)
                except Exception:
                    ai_result = None

            # Determine primary event and secondary events
            if ai_result:
                primary_event = ai_result.get("primary_event") or ai_result.get("event")
                secondary_events = ai_result.get("secondary_events", [])
            else:
                primary_event = result["event"]
                secondary_events = []

            fc = _determine_failure_code(ai_result, ai_enabled)
            obs_id = save_observation(
                conn, content, result, elapsed,
                source_type="nostr",
                nostr_event_id=eid,
                nostr_created_at=nostr_time,
                ai_result=ai_result,
                primary_event=primary_event,
                secondary_events=secondary_events,
                failure_code=fc,
            )
            if ai_result:
                trace = _build_classification_trace(
                    content, result, ai_result, ai_enabled,
                    bool(memory_hits), domain_keywords)
                save_ai_analysis(conn, obs_id, ai_result,
                                 keyword_result=result,
                                 memory_hits=memory_hits,
                                 reflection_hits=reflection_hits,
                                 ai_time_ms=ai_time_ms,
                                 raw_response=ai_result.get("raw_response", ""),
                                 trace=trace)
                save_state_changes(conn, obs_id, ai_result.get("state_change", []))
            else:
                trace = {}
            last_obs_id = obs_id
            last_content = content
            last_result = result
            last_score = score
            last_secondary_events = secondary_events

            if created_at_ts > last_since:
                last_since = created_at_ts
                write_last_since(last_since)

            log(f"  [{now.strftime('%H:%M:%S')}] Nostr投稿検出")
            log(f"  内容: {content}")
            if ai_result:
                ai_clabel = confidence_label(ai_result["confidence"])
                primary = ai_result.get('primary_event') or ai_result.get('event')
                log(f"  AI観測")
                log(f"    主分類: {primary} (自信:{ai_clabel})")
                se = ai_result.get("secondary_events", [])
                if se:
                    log(f"    副分類: {', '.join(se)}")
                sc = ai_result.get("state_change", [])
                if sc:
                    sc_desc = [f"{s['type']}:{s['delta']}" for s in sc]
                    log(f"    状態変化: {', '.join(sc_desc)}")
                log(f"    理由: {ai_result['reason']}")
                log(f"    モデル: {ai_result['model']}")
                if debug_mode:
                    raw_resp = ai_result.get("raw_response", "")
                    if raw_resp:
                        preview = raw_resp[:200] + ("..." if len(raw_resp) > 200 else "")
                        log(f"    [DEBUG] 生応答: {preview}")
                    if reflection_hits:
                        log(f"    [DEBUG] 過去失敗参照: {len(reflection_hits)}件")
                    if trace:
                        log(f"    [DEBUG] ── 分類根拠 ──")
                        ver = trace.get("versions", {})
                        log(f"      バージョン: prompt={ver.get('prompt')} analysis={ver.get('analysis')} "
                            f"rule={ver.get('rule')} keyword={ver.get('keyword')}")
                        cs = trace.get("confidence_sources", [])
                        log(f"      confidence根拠: {', '.join(cs)}")
                        dom = trace.get("domain", {})
                        for cat, hits in dom.items():
                            if hits:
                                log(f"      ドメイン({cat}): {', '.join(hits)}")
                        fc = trace.get("failure_code", "NONE")
                        if fc != "NONE":
                            log(f"      failure_code: {fc}")
                        cp = trace.get("classification_path", [])
                        log(f"      分類経路: {' → '.join(cp)}")
            else:
                log(f"  キーワード分類のみ: {result['event']} / {result['state']} (信頼度:{score})")
            log("  " + "-" * 48)
    except KeyboardInterrupt:
        log("")
        log("  ----------------------------------------")
        log("  Ctrl+C を検知しました。")
        log("  観測を終了しています...")
        stop_event.set()
    finally:
        log("  Nostr接続を切断...")
        observer.stop()
        log("  DBを保存...")
        conn.close()
        log("  終了しました。")
        log("  ----------------------------------------")


def main():
    _init_log()
    log(f"  SHIO.exe v1.0 起動 ({datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')})")
    conn = init_db()
    _init_event_master(conn)
    mode = select_mode()
    try:
        if mode == "manual":
            manual_main(conn)
        elif mode == "nostr":
            nostr_main(conn)
        elif mode == "clear_nostr":
            clear_nostr_data(conn)
            conn.close()
    except KeyboardInterrupt:
        pass
    finally:
        if _log_file:
            _log_file.close()


if __name__ == "__main__":
    main()
