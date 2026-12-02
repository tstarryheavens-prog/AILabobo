"""test_roadmap_updater — roadmap_updater の TDD スイート。"""
import json
import copy
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import roadmap_updater as ru  # noqa: E402

REAL_DATA = ru.load_data()


def make_data():
    return copy.deepcopy(REAL_DATA)


def test_evidence_structure():
    ev = ru.collect_evidence(REAL_DATA)
    assert set(ev.keys()) == {d["id"] for d in REAL_DATA["divisions"]}
    nanbyo = ev["nanbyo"]
    assert nanbyo["total"] == 6
    assert 0 <= nanbyo["done"] <= 6
    # AILabobo リポジトリは必ず git 証拠に含まれる
    assert any(g["repo"] == "AILabobo" for g in nanbyo["git"])
    a = [g for g in nanbyo["git"] if g["repo"] == "AILabobo"][0]
    assert "commits_14d" in a and isinstance(a["commits_14d"], int)


def test_prompt_contains_rules_and_divisions():
    ev = ru.collect_evidence(REAL_DATA)
    p = ru.build_prompt(REAL_DATA, ev)
    assert "Phase 1" in p and "done=true" in p
    assert "updates" in p and "nanbyo" in p and "smartailife" in p


def test_validate_rejects_bad_updates():
    data = make_data()
    obj = {"updates": [
        {"division": "ghost", "phase": "Phase 1", "reason": "x"},            # 未知部門
        {"division": "nanbyo", "phase": "Phase 99", "reason": "x"},         # 存在しないフェーズ
        {"division": "nanbyo", "phase": "Phase1", "reason": "x"},           # 不正形式
    ]}
    valid, rejected = ru.validate_updates(data, obj)
    assert valid == []
    assert len(rejected) == 3


def test_validate_rejects_already_done():
    data = make_data()
    # 最初の done=True フェーズを特定して意図的に再送
    d = next(x for x in data["divisions"] if x["id"] == "nanbyo")
    done_phase = next(p["phase"] for p in d["roadmap"] if p["done"])
    obj = {"updates": [{"division": "nanbyo", "phase": done_phase, "reason": "again"}]}
    valid, rejected = ru.validate_updates(data, obj)
    assert valid == []
    assert rejected and "already done" in rejected[0]


def test_apply_is_monotonic(tmp_path, monkeypatch):
    data = make_data()
    data_file = tmp_path / "roadmap_data.json"
    data_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(ru, "DATA_FILE", data_file)

    # done=False のフェーズを1つ拾う
    d = data["divisions"][0]
    target = next(p for p in d["roadmap"] if not p["done"])
    updates = [{"division": d["id"], "phase": target["phase"], "reason": "test", "evidence": "test"}]

    res = ru.apply_updates(data, updates, dry_run=False)
    assert res["applied"] == 1
    written = json.loads(data_file.read_text(encoding="utf-8"))
    w = next(x for x in written["divisions"] if x["id"] == d["id"])
    assert next(p for p in w["roadmap"] if p["phase"] == target["phase"])["done"] is True
    assert written["history"][-1]["by"] == "roadmap_updater"

    # 再実行: 同じフェーズは2度目には applied=0（monotonic）
    res2 = ru.apply_updates(written, updates, dry_run=False)
    assert res2["applied"] == 0


def test_apply_dry_run_writes_nothing(tmp_path, monkeypatch):
    data = make_data()
    data_file = tmp_path / "roadmap_data.json"
    orig = data_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    before = data_file.read_bytes()
    monkeypatch.setattr(ru, "DATA_FILE", data_file)

    d = data["divisions"][0]
    target = next(p for p in d["roadmap"] if not p["done"])
    updates = [{"division": d["id"], "phase": target["phase"], "reason": "t", "evidence": "t"}]
    res = ru.apply_updates(data, updates, dry_run=True)
    assert res["applied"] == 1
    assert data_file.read_bytes() == before  # ファイル不変


def test_llm_offline_yields_no_updates(tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "LLM_ENDPOINTS", [("http://127.0.0.1:59999/v1/chat/completions", "dead")])
    log = tmp_path / "log.jsonl"
    monkeypatch.setattr(ru, "LOG_FILE", log)
    # DATA_FILE は実ファイルのまま（applied=0 なので書き込み・commit は起きない）
    rec = ru.run(dry_run=False)
    assert rec["applied"] == 0
    assert rec["llm_notes"] in ("llm offline", "llm output not JSON")
    assert json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["applied"] == 0


def test_parse_llm_json_tolerant():
    assert ru.parse_llm_json(None)["notes"] == "llm offline"
    assert ru.parse_llm_json("garbage no json")["notes"] == "llm output not JSON"
    out = ru.parse_llm_json('blah {"updates": [{"division": "nanbyo", "phase": "Phase 2", "reason": "r", "evidence": "e"}]} blah')
    assert out["updates"][0]["phase"] == "Phase 2"
