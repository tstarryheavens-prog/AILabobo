"""AILabobo — ロードマップ進捗リーダー。

唯一のデータ源: 同ディレクトリの roadmap_data.json（server.py と共有）。
フェーズ完了は done フラグをこの JSON だけに変更し git に commit する。
"""
from __future__ import annotations

import datetime
import json
import os
import re
from pathlib import Path
from typing import Optional

ROADMAP_DATA_FILE = Path(
    os.environ.get("ROADMAP_DATA_PATH")
    or Path(__file__).resolve().parent / "roadmap_data.json"
)


def load_divisions() -> list[dict]:
    """roadmap_data.json の divisions を返す（生データ）。失敗時は RuntimeError。"""
    try:
        data = json.loads(ROADMAP_DATA_FILE.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"roadmap_data.json の読み込みに失敗: {exc}") from exc
    divisions = data.get("divisions")
    if not isinstance(divisions, list) or not divisions:
        raise RuntimeError("roadmap_data.json: divisions 配列が見つからない")
    return divisions


def _division_summary(division: dict) -> dict:
    phases = division.get("roadmap", [])
    done = sum(1 for p in phases if p.get("done"))
    total = len(phases)
    next_phase = next((p for p in phases if not p.get("done")), None)
    if total == 0 or done == 0:
        status = "not_started"
    elif done == total:
        status = "completed"
    else:
        status = "in_progress"
    return {
        "id": division.get("id"),
        "name": division.get("name"),
        "done": done,
        "total": total,
        "progress": round(done * 100 / total) if total else 0,
        "status": status,
        "next_phase": (
            {"phase": next_phase.get("phase"), "title": next_phase.get("title")}
            if next_phase
            else None
        ),
    }


def _phase_number(label: str) -> str | None:
    m = re.search(r"\d+", label)
    return m.group(0) if m else None


def get_roadmap_progress(phase_id: Optional[str] = None) -> dict:
    """ロードマップ進捗を roadmap_data.json から計算して返す。

    phase_id:
      None          -> 全体サマリー（8ラボ・フェーズ 22/48 相当）
      "<division>"  -> その部門の詳細（フェーズリスト付き）
      "<division>:N"-> 単一フェーズ（N は番号、または 'phase4' 等のラベル）
    不明な ID は {} を返す（例外は投げない）。
    """
    divisions = load_divisions()

    if phase_id is None:
        divs = [_division_summary(d) for d in divisions]
        total = sum(v["total"] for v in divs)
        done = sum(v["done"] for v in divs)
        return {
            "status": "ok",
            "generated_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "overall": {
                "done": done,
                "total": total,
                "progress": round(done * 100 / total) if total else 0,
            },
            "divisions": divs,
        }

    pid = str(phase_id).strip().lower()
    if ":" in pid:
        div_part, phase_part = pid.split(":", 1)
        div = next((d for d in divisions if str(d.get("id", "")).lower() == div_part), None)
        if div is None:
            return {}
        target = _phase_number(phase_part)
        phase = None
        if target:
            phase = next(
                (p for p in div.get("roadmap", []) if _phase_number(p.get("phase", "")) == target),
                None,
            )
        if phase is None:
            phase = next(
                (p for p in div.get("roadmap", []) if p.get("phase", "").lower() == phase_part),
                None,
            )
        if phase is None:
            return {}
        return {
            "status": "ok",
            "division": div.get("id"),
            "name": div.get("name"),
            "phase": phase.get("phase"),
            "title": phase.get("title"),
            "desc": phase.get("desc"),
            "done": bool(phase.get("done")),
            "phase_status": "completed" if phase.get("done") else "not_started",
        }

    div = next((d for d in divisions if str(d.get("id", "")).lower() == pid), None)
    if div is None:
        return {}
    summary = _division_summary(div)
    summary["division_status"] = summary.pop("status")
    summary["phases"] = [
        {"phase": p.get("phase"), "title": p.get("title"), "done": bool(p.get("done"))}
        for p in div.get("roadmap", [])
    ]
    summary["status"] = "ok"
    return summary
