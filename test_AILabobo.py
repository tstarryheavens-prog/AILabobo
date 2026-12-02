"""TDD: AILabobo.get_roadmap_progress（実データ roadmap_data.json を読む）。"""
from AILabobo import get_roadmap_progress, load_divisions


def test_load_divisions_structure():
    divisions = load_divisions()
    assert len(divisions) == 8
    ids = {d["id"] for d in divisions}
    assert "smartailife" in ids
    for d in divisions:
        assert d["name"]
        assert len(d["roadmap"]) == 6
        assert all(isinstance(p["done"], bool) for p in d["roadmap"])


def test_progress_all_overall_consistency():
    res = get_roadmap_progress()
    assert res["status"] == "ok"
    assert len(res["divisions"]) == 8
    total = sum(v["total"] for v in res["divisions"])
    done = sum(v["done"] for v in res["divisions"])
    assert res["overall"]["total"] == total
    assert res["overall"]["done"] == done
    assert res["overall"]["progress"] == round(done * 100 / total)
    for v in res["divisions"]:
        assert v["progress"] == round(v["done"] * 100 / v["total"])
        if v["done"] == v["total"]:
            assert v["status"] == "completed"
        elif v["done"] == 0:
            assert v["status"] == "not_started"
        else:
            assert v["status"] == "in_progress"
        if v["next_phase"] is not None:
            assert v["done"] < v["total"]


def test_progress_division():
    res = get_roadmap_progress("smartailife")
    assert res["status"] == "ok"
    assert res["id"] == "smartailife"
    assert len(res["phases"]) == 6
    assert res["done"] == sum(1 for p in res["phases"] if p["done"])
    # 現データでは全部門の Phase 1 は完了している
    assert res["phases"][0]["done"] is True


def test_progress_single_phase():
    divisions = load_divisions()
    smartailife = next(d for d in divisions if d["id"] == "smartailife")
    first_open = next(p for p in smartailife["roadmap"] if not p["done"])
    open_num = first_open["phase"].split()[-1]
    res = get_roadmap_progress(f"smartailife:{open_num}")
    assert res["status"] == "ok"
    assert res["phase"] == first_open["phase"]
    assert res["done"] is False
    assert res["phase_status"] == "not_started"
    first_done = next(p for p in smartailife["roadmap"] if p["done"])
    done_num = first_done["phase"].split()[-1]
    res2 = get_roadmap_progress(f"smartailife:{done_num}")
    assert res2["done"] is True
    assert res2["phase_status"] == "completed"


def test_progress_invalid():
    assert get_roadmap_progress("invalid") == {}
    assert get_roadmap_progress("smartailife:phase99") == {}
    assert get_roadmap_progress("smartailife:xyz") == {}
