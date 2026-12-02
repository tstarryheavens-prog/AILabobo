"""roadmap_updater — 8ラボロードマップの定期アップデート機構（cron 04:00、Strata 判定）。

唯一のデータ源は roadmap_data.json。本スクリプトは:
  1. 決定論的に証拠を集める（git commit / pipeline 状態 / 現行 done 数）
  2. Strata（ローカルLLM）に「証拠から完了と判定できるフェーズだけ」を選ばせる
  3. 検証済み更新のみを roadmap_data.json に反映し git commit する

不変条件（monotonic）: done は false→true のみ。true は絶対に false に戻さない。
ユーザーが先に手動で true にしたフラグも上書きしない（skip して記録するだけ）。
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Optional

REPO = Path(__file__).resolve().parent
DATA_FILE = REPO / "roadmap_data.json"
LOG_FILE = REPO / "roadmap_update_log.jsonl"
JST = timezone(timedelta(hours=9))
GIT_SINCE = "14.days.ago"
GIT_TIMEOUT = 15

# 部門 → 証拠をよむリポジトリ（存在しなければ skip）。AILabobo は実装リポとして全部門に共通追加。
APPS = Path("/home/miner/apps")
DIVISION_REPOS: dict[str, list[str]] = {
    "smartailife": ["SmartAILife"],
    "aichi-high": ["nanbyo", "AichiHighschoolRoom"],
    "toyotahome": ["nanbyo", "ToyotahomeMyhome"],
    "wakwak-money": ["nanbyo"],
    "nanbyo": ["nanbyo"],
    "ai-hems": [],
    "motor-paper": ["SmartAILife"],
    "hobby-labs": ["nanbyo"],
}

# Strata 接続（server.py /api/local_chat と同一パターン）
LLM_ENDPOINTS = [
    ("http://127.0.0.1:47832/v1/chat/completions", "qwen3.8-27b"),
    ("http://127.0.0.1:18500/v1/chat/completions", "inkling-2-mini-custom-inkling-2-mini-sqv2-20-chips"),
]


def load_data(path: Path = DATA_FILE) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def git_evidence(repo_path: Path) -> dict:
    """最近14日の commit 数と最新 subject（リポジトリ不在なら skip を返す）。"""
    if not repo_path.is_dir():
        return {"repo": repo_path.name, "skip": "missing"}
    try:
        out = subprocess.run(
            ["git", "-C", str(repo_path), "log", f"--since={GIT_SINCE}", "--oneline"],
            capture_output=True, text=True, timeout=GIT_TIMEOUT,
        )
        lines = [l for l in out.stdout.splitlines() if l.strip()]
        return {
            "repo": repo_path.name,
            "commits_14d": len(lines),
            "latest": lines[:3],
        }
    except Exception as e:
        return {"repo": repo_path.name, "skip": f"error: {e}"}


def collect_evidence(data: dict) -> dict:
    """決定論的証拠集計。各部門に AILabobo（実装リポ）＋ mapped repos を付与する。"""
    divisions = data.get("divisions", [])
    evidence: dict[str, Any] = {}
    for d in divisions:
        did = str(d.get("id", ""))
        repos = [APPS / "AILabobo"] + [APPS / r for r in DIVISION_REPOS.get(did, [])]
        git = [git_evidence(p) for p in repos]
        roadmap = d.get("roadmap", [])
        evidence[did] = {
            "name": d.get("name", ""),
            "done": sum(1 for p in roadmap if p.get("done")),
            "total": len(roadmap),
            "next_phase": next((f'{p.get("phase")} {p.get("title")}' for p in roadmap if not p.get("done")), None),
            "git": git,
        }
    return evidence


def build_prompt(data: dict, evidence: dict) -> str:
    lines = ["以下のロードマップと証拠を照らし合わせ、完了と断定できるフェーズだけを JSON で返せ。"]
    lines.append("規則:")
    lines.append("1. 出力は厳密な JSON のみ: {\"updates\": [{\"division\": id, \"phase\": \"Phase N\", \"reason\": 根拠, \"evidence\": 証拠要約}], \"notes\": 補足}")
    lines.append("2. 証拠に明示的な完了根拠がないフェーズは絶対に含めない。判断に迷ったら updates は空配列。")
    lines.append("3. すでに done=true のフェーズを繰り返さない（再送禁止）。")
    lines.append("4. phase は \"Phase 1\"〜\"Phase 6\" の形式のみに限定。")
    lines.append("")
    lines.append("【ロードマップ（done=true は既に完了扱い）】")
    for d in data.get("divisions", []):
        lines.append(f'- {d["id"]} ({d.get("name", "")}):')
        for p in d.get("roadmap", []):
            mark = "✓" if p.get("done") else "・"
            lines.append(f'  {mark} {p.get("phase")}: {p.get("title", "")}')
    lines.append("")
    lines.append("【証拠（直近14日の git 活動・進捗）】")
    for did, ev in evidence.items():
        git_summary = "; ".join(
            f'{g["repo"]}: {g["commits_14d"]} commits (latest: {g["latest"][0] if g.get("latest") else "-"})'
            if "commits_14d" in g else f'{g["repo"]}: skip({g.get("skip")})'
            for g in ev.get("git", [])
        )
        lines.append(f'- {did} [{ev["done"]}/{ev["total"]}]: {git_summary}')
    return "\n".join(lines)


def ask_llm(prompt: str, timeout: int = 180) -> Optional[str]:
    for url_ep, mdl in LLM_ENDPOINTS:
        try:
            req = urllib.request.Request(
                url_ep,
                data=json.dumps({"model": mdl, "messages": [{"role": "user", "content": prompt}],
                                 "temperature": 0.0, "max_tokens": 1600}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                return res["choices"][0]["message"]["content"]
        except Exception:
            continue
    return None


def parse_llm_json(text: Optional[str]) -> dict:
    if not text:
        return {"updates": [], "notes": "llm offline"}
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {"updates": [], "notes": "llm output not JSON"}
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return {"updates": [], "notes": "llm JSON parse error"}
    if not isinstance(obj, dict) or not isinstance(obj.get("updates"), list):
        return {"updates": [], "notes": "llm JSON schema mismatch"}
    return obj


def validate_updates(data: dict, obj: dict) -> tuple[list[dict], list[str]]:
    """検証: 既知部門・既存フェーズ・done=false 限定。不正は破棄して記録。"""
    divisions = {d["id"]: d for d in data.get("divisions", [])}
    valid, rejected = [], []
    for u in obj.get("updates", []):
        did = str(u.get("division", ""))
        phase = str(u.get("phase", ""))
        reason = str(u.get("reason", "")).strip()
        ev = str(u.get("evidence", "")).strip()
        if did not in divisions:
            rejected.append(f"unknown division: {did}")
            continue
        if not re.fullmatch(r"Phase \d+", phase):
            rejected.append(f"{did}: bad phase '{phase}'")
            continue
        targets = [p for p in divisions[did].get("roadmap", []) if p.get("phase") == phase]
        if not targets:
            rejected.append(f"{did}: no such phase '{phase}'")
            continue
        if any(p.get("done") for p in targets):
            rejected.append(f"{did}/{phase}: already done (skip)")
            continue
        if not reason:
            rejected.append(f"{did}/{phase}: empty reason")
            continue
        valid.append({"division": did, "phase": phase, "reason": reason, "evidence": ev or reason})
    return valid, rejected


def apply_updates(data: dict, updates: list[dict], dry_run: bool = False) -> dict:
    """done を true に設定（monotonic）。rev 更新＋history 追記。dry_run は書き込みしない。"""
    changes = []
    for u in updates:
        for d in data.get("divisions", []):
            if d.get("id") != u["division"]:
                continue
            for p in d.get("roadmap", []):
                if p.get("phase") == u["phase"] and not p.get("done"):
                    p["done"] = True
                    changes.append(u)
    if not changes:
        return {"applied": 0, "committed": False, "changes": changes}
    today = date.today().strftime("%Y%m%d")
    data["rev"] = f"{today}-auto"
    data.setdefault("history", []).append({
        "ts": datetime.now(JST).isoformat(timespec="seconds"),
        "by": "roadmap_updater",
        "updates": [{"division": c["division"], "phase": c["phase"], "reason": c["reason"]} for c in changes],
    })
    if not dry_run:
        tmp = DATA_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(DATA_FILE)
    return {"applied": len(changes), "committed": False, "changes": changes}


def git_commit(data_file: Path, changes: list[dict]) -> bool:
    if not changes:
        return False
    label = ", ".join(f'{c["division"]}/{c["phase"]}' for c in changes)
    subprocess.run(["git", "-C", str(data_file.parent), "add", str(data_file.name)],
                   capture_output=True, text=True, timeout=30)
    res = subprocess.run(
        ["git", "-C", str(data_file.parent), "commit",
         "-m", f"roadmap auto-update: {label}"],
        capture_output=True, text=True, timeout=30,
    )
    return res.returncode == 0


def log_line(record: dict) -> None:
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run(dry_run: bool = False) -> dict:
    data = load_data()
    evidence = collect_evidence(data)
    prompt = build_prompt(data, evidence)
    raw = ask_llm(prompt)
    obj = parse_llm_json(raw)
    valid, rejected = validate_updates(data, obj)
    result = apply_updates(data, valid, dry_run=dry_run)
    committed = False
    if result["applied"] and not dry_run:
        committed = git_commit(DATA_FILE, result["changes"])
    record = {
        "ts": datetime.now(JST).isoformat(timespec="seconds"),
        "mode": "dry-run" if dry_run else "apply",
        "llm_notes": obj.get("notes", ""),
        "proposed": len(valid),
        "rejected": rejected,
        "applied": result["applied"],
        "committed": committed,
        "changes": result["changes"],
    }
    log_line(record)
    return record


if __name__ == "__main__":
    mode = "--dry-run" in sys.argv
    rec = run(dry_run=mode)
    print(json.dumps(rec, ensure_ascii=False, indent=2))
