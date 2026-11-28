"""Immutable decision-attempt persistence and canonical JSON hashing."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def sha256_json(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def record_decision_attempt(conn: sqlite3.Connection, values: dict) -> int:
    """Append one attempt; existing rows are never updated or deleted."""
    required = ("run_date", "rule_version", "screen", "input", "status")
    missing = [key for key in required if key not in values]
    if missing:
        raise ValueError(f"决策尝试缺少字段：{', '.join(missing)}")
    status = str(values["status"])
    if status not in {"ok", "failed"}:
        raise ValueError("决策尝试 status 必须为 ok 或 failed")

    screen_json = canonical_json(values["screen"])
    input_json = canonical_json(values["input"])
    raw = values.get("raw_output", "")
    raw_output = raw if isinstance(raw, str) else canonical_json(raw)
    input_hash = hashlib.sha256(input_json.encode("utf-8")).hexdigest()
    output_hash = hashlib.sha256(raw_output.encode("utf-8")).hexdigest()
    run_date = str(values["run_date"])
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt_no),0)+1 n FROM decision_attempts WHERE run_date=?",
        (run_date,)).fetchone()
    cur = conn.execute(
        "INSERT INTO decision_attempts(run_date,attempt_no,rule_version,model,"
        "prompt_version,schema_version,ai_temperature,screen_json,input_json,"
        "input_sha256,raw_output,output_sha256,status,error,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (run_date, row["n"], str(values["rule_version"]),
         str(values.get("model", "")), str(values.get("prompt_version", "")),
         str(values.get("schema_version", "")), values.get("ai_temperature"),
         screen_json, input_json, input_hash, raw_output, output_hash, status,
         str(values.get("error", ""))[:2000], datetime.now(timezone.utc).isoformat()))
    conn.commit()
    return cur.lastrowid


def record_review_attempt(conn: sqlite3.Connection, values: dict,
                          commit: bool = True) -> int:
    """Append one immutable review attempt inside the caller's transaction."""
    required = ("review_date", "target_date", "input", "status")
    missing = [key for key in required if key not in values]
    if missing:
        raise ValueError(f"复盘尝试缺少字段：{', '.join(missing)}")
    status = str(values["status"])
    if status not in {"ok", "failed"}:
        raise ValueError("复盘尝试 status 必须为 ok 或 failed")
    input_json = canonical_json(values["input"])
    raw = values.get("raw_output", "")
    raw_output = raw if isinstance(raw, str) else canonical_json(raw)
    input_hash = hashlib.sha256(input_json.encode("utf-8")).hexdigest()
    output_hash = hashlib.sha256(raw_output.encode("utf-8")).hexdigest()
    review_date = str(values["review_date"])
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt_no),0)+1 n FROM review_attempts "
        "WHERE review_date=?", (review_date,)).fetchone()
    cur = conn.execute(
        "INSERT INTO review_attempts(review_date,target_date,attempt_no,model,"
        "prompt_version,schema_version,ai_temperature,input_json,input_sha256,"
        "raw_output,output_sha256,status,error,side_effects_status,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (review_date, str(values["target_date"]), row["n"],
         str(values.get("model", "")), str(values.get("prompt_version", "")),
         str(values.get("schema_version", "")), values.get("ai_temperature"),
         input_json, input_hash, raw_output, output_hash, status,
         str(values.get("error", ""))[:2000],
         str(values.get("side_effects_status", "pending")),
         datetime.now(timezone.utc).isoformat()))
    if commit:
        conn.commit()
    return cur.lastrowid
