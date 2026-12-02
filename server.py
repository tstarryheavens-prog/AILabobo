#!/usr/bin/env python3
"""
dashboard / server.py
AIカンパニー 統合管理ダッシュボード ＆ 承認実行サーバー
- ポート: 8899
- 機能: ネタ一覧、リアルタイム発掘、承認実行、成果物プレビュー、カンバン同期
"""

import os
import sys
import json
import re
import time
import difflib
import datetime
import subprocess
import hashlib
import hmac
import shutil
import urllib.request
import urllib.parse
import ssl
import sqlite3
import threading
from pathlib import Path
from http.server import HTTPServer, ThreadingHTTPServer, SimpleHTTPRequestHandler

import sys as _sla_sys, pathlib as _sla_pathlib  # noqa: E402
_sla_sys.path.insert(0, str(_sla_pathlib.Path(__file__).resolve().parent.parent / "scripts"))  # noqa: E402
_sla_sys.path.insert(0, str(_sla_pathlib.Path(__file__).resolve().parent.parent / "shared_scripts"))  # noqa: E402
import emdash_auth  # noqa: E402  # pages.dev 宛リクエストへ運営トークンを自動付与
import workload_policy  # noqa: E402
import llm_usage_tracker  # noqa: E402
import comfyui_client  # noqa: E402
PORT = int(os.environ.get("HUD_PORT", "8899"))

# Load .env into os.environ at startup
_env_file = Path(__file__).resolve().parent / ".env"
if _env_file.exists():
    for _line in _env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
        _line = _line.strip()
        if not _line or _line.startswith("#") or "=" not in _line:
            continue
        _k, _v = _line.split("=", 1)
        os.environ[_k.strip()] = _v.strip().strip('"').strip("'")

BASE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BASE_DIR.parent
PIPELINE_IDEAS = BASE_DIR / "pipeline" / "01_ideas"
PIPELINE_PENDING = BASE_DIR / "pipeline" / "02_pending_approval"
PIPELINE_WORKING = BASE_DIR / "pipeline" / "03_working"
PIPELINE_OUTBOX = BASE_DIR / "pipeline" / "04_outbox"
PIPELINE_REJECTED = BASE_DIR / "pipeline" / "05_rejected"
PIPELINE_ARCHIVE = BASE_DIR / "pipeline" / "05_archive"
PIPELINE_TRASH = BASE_DIR / "pipeline" / "06_trash"
SEEN_REGISTRY_FILE = BASE_DIR / "pipeline" / "seen_history_registry.json"
RESTORE_ALLOW_FILE = BASE_DIR / "pipeline" / "restore_allow.json"
APPROVALS_STATE_FILE = BASE_DIR / "dashboard" / "approvals_state.json"
AUDIT_LOG_FILE = BASE_DIR / "dashboard" / "hud_audit.json"
# 運営資格情報の置き場所（読むのはこのファイル経由。/api/file では読み取り禁止）
CREDENTIALS_FILE = BASE_DIR / "config" / "credentials" / "ops.credentials.json"
HUD_REV = "2026-11-25-ds"

# /api/restart が起動する補助スクリプト（NAS/コンテナ側でHUD自身を再起動する）。
# 依存は標準ライブラリのみ。docker が無い環境（nohup 起動）でも Python を再起動する。
RESTART_HELPER_LINES = [
    "# -*- coding: utf-8 -*-",
    "# HUD自己再起動ヘルパー（server.py が /tmp に書き出して detached で実行する）",
    "import subprocess, sys, time, shutil, pathlib, os",
    "",
    "def run(cmd, timeout=180):",
    "    try:",
    "        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)",
    "        return r.returncode, (r.stdout or '').strip(), (r.stderr or '').strip()",
    "    except Exception as exc:",
    "        return 900, '', repr(exc)",
    "",
    "def main():",
    "    repo, parent = sys.argv[1], int(sys.argv[2])",
    "    log, steps = [], []",
    "    time.sleep(1.6)  # 応答送信を待つ",
    "    # ① repo の同期状態を確認だけする（git の書込操作はしない — 権限/lock を荒らさないため）",
    "    if shutil.which('git'):",
    "        rc, out, err = run(['git', '-C', repo, 'log', '--oneline', '-1'])",
    "        if rc == 0 and out:",
    "            steps.append('git HEAD: ' + out.splitlines()[0][:60])",
    "        else:",
    "            log.append('git log -> ' + (err or out or '')[:200])",
    "            steps.append('git: 現在コミットを取得できず（HUD が読むコードは bind mount 上の実体）')",
    "    else:",
    "        steps.append('git: 未インストール（HUD が読むコードは bind mount 上の実体）')",
    "    # ② docker が使えるなら compose で再起動（bind mount なので再ビルド不要でコードだけ更新）",
    "    in_container = pathlib.Path('/.dockerenv').exists()",
    "    if not in_container and pathlib.Path('/proc/1/cgroup').exists():",
    "        try:",
    "            blob = pathlib.Path('/proc/1/cgroup').read_bytes()",
    "            in_container = b'docker' in blob or b'/kubepods' in blob",
    "        except Exception:",
    "            pass",
    "    # 名前指定の docker 操作はこの HUD の compose プロジェクトに対してだけ行う（他の環境を触らない）",
    "    target_ok = in_container or os.path.isdir('/volume1/Docker/SmartAILife')",
    "    if shutil.which('docker') and target_ok:",
    "        for cand in (['docker', 'compose', 'restart', 'ai-company-dashboard'],",
    "                     ['docker-compose', 'restart', 'ai-company-dashboard'],",
    "                     ['docker', 'compose', 'up', '-d'],",
    "                     ['docker-compose', 'up', '-d']):",
    "            rc, out, err = run(cand, timeout=240)",
    "            if rc == 0:",
    "                steps.append('ok: ' + ' '.join(cand))",
    "                break",
    "            log.append(' '.join(cand) + ' -> ' + (err or out or '')[:200])",
    "        else:",
    "            steps.append('docker: 再起動コマンド失敗')",
    "    elif shutil.which('docker'):",
    "        steps.append('docker: この HUD の compose プロジェクト以外への操作は避けました')",
    "    else:",
    "        steps.append('docker: 未インストール')",
    "    # ③ docker で再起動できたなら旧プロセスを停止、できなければプロセス自体を再起動する",
    "    docker_ok = any(s.startswith('ok: ') for s in steps)",
    "    if docker_ok:",
    "        import signal",
    "        for sig in (signal.SIGTERM, signal.SIGKILL):",
    "            try:",
    "                os.kill(parent, sig)",
    "            except Exception:",
    "                pass",
    "            time.sleep(2.5)",
    "    else:",
    "        if in_container:",
    "            # コンテナ内側に docker CLI は無くコンテナ再起動コマンドは打てないが、HUD は PID 1 なので",
    "            # SIGTERM で止まれば compose の restart: unless-stopped でコンテナが丸ごと再起動し、",
    "            # bind mount 済みの最新コード（ラボ呼称など）が反映される。",
    "            steps.append('HUD はコンテナ内で稼働中: 自身に SIGTERM を送り Docker の restart ポリシーでコンテナ再起動を図ります（host 側で docker compose restart ai-company-dashboard でも可）')",
    "            import signal",
    "            for sig in (signal.SIGTERM, signal.SIGKILL):",
    "                try:",
    "                    os.kill(parent, sig)",
    "                except Exception:",
    "                    pass",
    "                time.sleep(2.5)",
    "        else:",
    "            py, script = sys.argv[3], sys.argv[4]",
    "            try:",
    "                subprocess.Popen(['nohup', py, script], stdout=open('/tmp/hud_reexec.log', 'ab'),",
    "                                 stderr=subprocess.STDOUT, start_new_session=True)",
    "                steps.append('nohup でHUDを再起動')",
    "            except Exception as exc:",
    "                steps.append('nohup 再起動失敗: ' + repr(exc))",
    "            try:",
    "                import signal",
    "                os.kill(parent, signal.SIGTERM)",
    "                time.sleep(3)",
    "                os.kill(parent, signal.SIGKILL)",
    "            except Exception:",
    "                pass",
    "    try:",
    "        with open('/tmp/hud_restart.log', 'a', encoding='utf-8') as fh:",
    "            fh.write(' '.join(steps) + '\\n')",
    "    except Exception:",
    "        pass",
    "    print(' '.join(steps) + (' | ' + ' ;; '.join(log) if log else ''))",
    "",
    "main()",
]
RESTART_HELPER = "\n".join(RESTART_HELPER_LINES) + "\n"



def now_iso() -> str:
    return datetime.datetime.now().isoformat()


def clean_title(title: str) -> str:
    """比較用正規化（scout_engine と同一ルール）"""
    t = re.sub(r"【.*?】", "", title or "")
    t = re.sub(r"\[.*?\]", "", t)
    t = re.sub(r"[\s\-_　]+", "", t)
    return t.strip().lower()


def load_seen_registry() -> dict:
    """却下・削除・公開済みの永続履歴（id / タイトル / URL）。無ければ空。"""
    data = {"ids": [], "raw_titles": [], "urls": [], "updated_at": ""}
    try:
        if SEEN_REGISTRY_FILE.exists():
            loaded = json.loads(SEEN_REGISTRY_FILE.read_text("utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
    except Exception as exc:  # noqa: BLE001
        print(f"[Registry Load Warning] {exc}", file=sys.stderr)
    return data


def load_restore_allow() -> dict:
    """オーナーがゴミ箱から「意図的に復元」した物。起動時整合で再退避しないための許可リスト。"""
    data = {"titles": [], "urls": [], "updated_at": ""}
    try:
        if RESTORE_ALLOW_FILE.exists():
            loaded = json.loads(RESTORE_ALLOW_FILE.read_text("utf-8"))
            if isinstance(loaded, dict):
                data.update(loaded)
    except Exception as exc:  # noqa: BLE001
        print(f"[Restore-Allow Load Warning] {exc}", file=sys.stderr)
    return data


def record_restore_allow(title: str, url: str = "") -> None:
    try:
        data = load_restore_allow()
        titles = set(data.get("titles", []))
        urls = set(data.get("urls", []))
        if title:
            titles.add(clean_title(title))
        if url:
            urls.add(str(url).strip().rstrip("/"))
        payload = {"titles": sorted(t for t in titles if t), "urls": sorted(u for u in urls if u),
                   "updated_at": now_iso()}
        RESTORE_ALLOW_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[Restore-Allow Write Warning] {exc}", file=sys.stderr)


def exact_title_hit(title: str, known_titles) -> str:
    """正規化タイトルが完全一致した既存タイトルを返す（無ければ空文字）。"""
    c = clean_title(title)
    if not c:
        return ""
    return title if c in known_titles else ""


def approx_title_hit(title: str, known_titles, threshold: float = 0.97) -> str:
    """見出しが日ごとに変わるニュースネタ用の近似一致判定（高めの閾値）。
    一致した既存タイトルを返す（無ければ空文字）。"""
    c = clean_title(title)
    if not c:
        return ""
    best, best_ratio = "", 0.0
    for t in known_titles:
        if len(t) < 12 or abs(len(t) - len(c)) > max(24, len(t) * 0.35):
            continue
        ratio = difflib.SequenceMatcher(None, t, c).ratio()
        if ratio > best_ratio:
            best, best_ratio = t, ratio
    return best if best_ratio >= threshold else ""


def audit(action: str, target: str, detail: str = "") -> None:
    """HUD 上で起きた操作（特に削除系）を追跡ログへ残す。"""
    try:
        log = []
        if AUDIT_LOG_FILE.exists():
            loaded = json.loads(AUDIT_LOG_FILE.read_text("utf-8"))
            if isinstance(loaded, list):
                log = loaded
        log.append({"at": now_iso(), "action": action, "target": target, "detail": detail[:400]})
        AUDIT_LOG_FILE.write_text(json.dumps(log[-400:], ensure_ascii=False, indent=2), "utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[Audit Warning] {exc}", file=sys.stderr)


def move_to_trash(src: Path, *, reason: str, keep_name: str | None = None) -> str:
    """ファイルを消さずにゴミ箱へ移動（復元可能にする）。名前を返す。"""
    PIPELINE_TRASH.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
    name = f"{stamp}__{keep_name or src.name}"
    dst = PIPELINE_TRASH / name
    try:
        import shutil
        shutil.move(str(src), str(dst))
    except Exception as exc:  # noqa: BLE001
        print(f"[Trash Move Error] {exc}", file=sys.stderr)
        return ""
    meta = dst.with_suffix(dst.suffix + ".reason.json")
    meta.write_text(json.dumps({
        "trash_name": name,
        "original": src.name,
        "original_dir": str(src.parent),
        "reason": reason,
        "trashed_at": now_iso(),
    }, ensure_ascii=False, indent=2), "utf-8")
    return name


_BLOCKED_HISTORY_LOCK = threading.Lock()
_BLOCKED_HISTORY_CACHE: dict = {"ts": 0.0, "sig": None, "data": None, "refreshing": False}


def _copy_blocked_history(data: dict) -> dict:
    return {
        "ids": set(data["ids"]),
        "titles": set(data["titles"]),
        "urls": set(data["urls"]),
        "url_titles": {k: list(v) for k, v in data.get("url_titles", {}).items()},
    }


def blocked_history(fast_if_cold: bool = False) -> dict:
    """「一度消した/公開した」履歴 = 再出現させてはいけないもの。
    評価対象のステージ自身は含めない（自己一致で全部消す事故を防ぐ）。"""
    dirs = (SEEN_REGISTRY_FILE, PIPELINE_REJECTED, PIPELINE_ARCHIVE, PIPELINE_TRASH, PIPELINE_OUTBOX)
    sig = tuple(p.stat().st_mtime_ns if p.exists() else 0 for p in dirs)
    now_ts = time.time()

    with _BLOCKED_HISTORY_LOCK:
        cached = _BLOCKED_HISTORY_CACHE["data"]
        if cached is not None and (_BLOCKED_HISTORY_CACHE["sig"] == sig or (now_ts - _BLOCKED_HISTORY_CACHE["ts"]) < 60.0):
            return _copy_blocked_history(cached)
        if fast_if_cold and cached is None:
            if not _BLOCKED_HISTORY_CACHE["refreshing"]:
                _BLOCKED_HISTORY_CACHE["refreshing"] = True

                def _warm():
                    try:
                        blocked_history(fast_if_cold=False)
                    finally:
                        with _BLOCKED_HISTORY_LOCK:
                            _BLOCKED_HISTORY_CACHE["refreshing"] = False

                threading.Thread(target=_warm, daemon=True, name="WarmBlockedHistory").start()
            reg = load_seen_registry()
            ids = set(reg.get("ids", []))
            titles = {clean_title(t) for t in reg.get("raw_titles", [])}
            urls = {u.strip().rstrip("/") for u in reg.get("urls", []) if u}
            titles.discard("")
            urls.discard("")
            return {"ids": ids, "titles": titles, "urls": urls, "url_titles": {}}

    ids, titles, urls = set(), set(), set()
    url_titles: dict[str, list] = {}
    reg = load_seen_registry()
    ids.update(reg.get("ids", []))
    titles.update(clean_title(t) for t in reg.get("raw_titles", []))
    urls.update(u.strip().rstrip("/") for u in reg.get("urls", []) if u)
    for d in (PIPELINE_REJECTED, PIPELINE_ARCHIVE, PIPELINE_TRASH, PIPELINE_OUTBOX):
        if not d.exists():
            continue
        for f in list(d.glob("*.json")) + list(d.glob("*.md")):
            ids.add(f.stem)
            if f.suffix == ".md":
                head = f.read_text("utf-8", errors="replace")[:600]
                m = re.search(r"^title:\s*\"?([^\"\n]+)", head, re.M)
                if m:
                    titles.add(clean_title(m.group(1)))
                continue
            try:
                data = json.loads(f.read_text("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if isinstance(data, dict):
                if data.get("title"):
                    titles.add(clean_title(data["title"]))
                u = str(data.get("source_url", "")).strip().rstrip("/")
                if u:
                    urls.add(u)
                    # 同一URLで別記事を作っている場合があるので、URL単独では消さない
                    url_titles.setdefault(u, []).append(clean_title(data.get("title", "")))
        titles.discard("")
    urls.discard("")
    titles.discard("")
    result = {"ids": ids, "titles": titles, "urls": urls, "url_titles": url_titles}
    with _BLOCKED_HISTORY_LOCK:
        _BLOCKED_HISTORY_CACHE["data"] = result
        _BLOCKED_HISTORY_CACHE["ts"] = time.time()
        _BLOCKED_HISTORY_CACHE["sig"] = sig
    return _copy_blocked_history(result)


def _item_meta(f: Path) -> dict:
    try:
        data = json.loads(f.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        "id": data.get("id") or f.stem,
        "title": data.get("title", ""),
        "url": str(data.get("source_url", "")).strip().rstrip("/"),
        "site_id": data.get("site_id") or data.get("division") or "",
        "created_at": data.get("created_at") or data.get("timestamp") or "",
    }


def reconcile_pipeline(dry_run: bool = False, fast_if_cold: bool = False) -> dict:
    """却下・削除・公開済み・アーカイブ済みと重複する 承認待ち/制作中 をゴミ箱へ退避させる。
    判定は ①完全一致(id/正規化タイトル/URL) ②タイトルの近似一致(0.97以上) のみ。
    古い順に処理するので、同一内容が複数ある場合は後のものだけを退避する。
    dry_run=True なら移動せず検出だけ返す（CLI 検証用）。"""
    hist = blocked_history(fast_if_cold=(dry_run and fast_if_cold))
    seen_ids = set(hist["ids"])
    seen_titles = set(hist["titles"])
    seen_urls = set(hist["urls"])
    allow = load_restore_allow()
    allow_titles = {t for t in allow.get("titles", []) if t}
    allow_urls = {u for u in allow.get("urls", []) if u}
    purged, kept = [], []

    for stage, d in (("pending", PIPELINE_PENDING), ("working", PIPELINE_WORKING)):
        if not d.exists():
            continue
        files = [f for f in d.glob("*.json")]
        if stage == "working":
            files = [f for f in files if f.stem.startswith("idea_")]
        for f in sorted(files, key=lambda p: p.stat().st_mtime):  # 古い順 = 最初に出たものを残す
            meta = _item_meta(f)
            if not meta:
                continue
            why = []
            id_hit = bool(meta["id"]) and meta["id"] in seen_ids and not (stage == "working" and meta["id"] == f.stem)
            hit = exact_title_hit(meta["title"], seen_titles)
            near = "" if hit else approx_title_hit(meta["title"], seen_titles)
            c_clean = clean_title(meta["title"])
            url_hit = bool(meta["url"]) and meta["url"] in seen_urls
            url_title_sim = 0.0
            if url_hit and not hit and not near:
                # 同一URLでも別記事があり得るため、URL一致だけでは消さない（タイトルの似ているnessを要求）
                for t in hist["url_titles"].get(meta["url"], []):
                    if not t:
                        continue
                    r = difflib.SequenceMatcher(None, t, c_clean).ratio()
                    url_title_sim = max(url_title_sim, r)
            if id_hit:
                why.append("id")
            if hit:
                why.append("title")
            elif near:
                why.append(f"title~{near[:38]}")
            if url_hit and (hit or near or url_title_sim >= 0.55):
                why.append(f"url(sim {url_title_sim:.2f})" if url_title_sim else "url")
            # 制作中の id 一致は「承認で自分が移動させた」結果なので単独では退避しない
            if stage == "working" and why == ["id"]:
                why = []
            # オーナーが意図的に復元した物は自動退避しない（手でゴミ箱へ入れるまで保持）
            if why and (c_clean in allow_titles or (meta.get("url") and meta["url"] in allow_urls)):
                why = []
                kept.append({"stage": stage, "id": meta["id"], "title": meta["title"][:60], "note": "復元許可"})
                continue
            if why:
                purged.append({"stage": stage, "id": meta["id"], "title": meta["title"][:70], "why": why})
                if not dry_run:
                    # ゴミ箱を空にした後も再出現を止めるため、永続レジストリへも記録する
                    record_to_history(meta["id"], meta["title"], meta.get("url", ""))
                    name = move_to_trash(f, reason="reconcile:" + ",".join(why), keep_name=f.name)
                    audit("reconcile_purge", meta["id"], f"{stage} -> trash/{name}" if name else stage)
            else:
                kept.append({"stage": stage, "id": meta["id"], "title": meta["title"][:60]})
                seen_ids.add(meta["id"])
                if meta["title"]:
                    seen_titles.add(clean_title(meta["title"]))
                if meta["url"]:
                    seen_urls.add(meta["url"])
    return {"purged": purged, "kept": kept, "dry_run": dry_run, "checked_at": now_iso()}


def persist_approvals() -> None:
    try:
        APPROVALS_STATE_FILE.write_text(json.dumps(ACTIVE_APPROVALS, ensure_ascii=False, indent=2), "utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"[Approvals Persist Warning] {exc}", file=sys.stderr)


def load_approvals() -> None:
    """再起動後も 制作中/完了/失敗 の状態を復元する（メモリだけだと履歴が消える）。"""
    try:
        if APPROVALS_STATE_FILE.exists():
            loaded = json.loads(APPROVALS_STATE_FILE.read_text("utf-8"))
            if isinstance(loaded, dict):
                ACTIVE_APPROVALS.update(loaded)
                print(f"[+] 承認状態を復元: {len(loaded)} 件 ({APPROVALS_STATE_FILE.name})")
    except Exception as exc:  # noqa: BLE001
        print(f"[Approvals Load Warning] {exc}", file=sys.stderr)

def record_to_history(idea_id: str, title: str, url: str = ""):
    """却下・承認・削除されたアイテムをレジストリへ即時永続保存（再起案・再出現を防止）"""
    try:
        data = {"ids": [], "raw_titles": [], "urls": [], "updated_at": datetime.datetime.now().isoformat()}
        if SEEN_REGISTRY_FILE.exists():
            with open(SEEN_REGISTRY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        
        ids_set = set(data.get("ids", []))
        titles_set = set(data.get("raw_titles", []))
        urls_set = set(data.get("urls", []))

        if idea_id:
            ids_set.add(idea_id)
        if title:
            titles_set.add(title)
        if url:
            urls_set.add(url.strip().rstrip("/"))

        data["ids"] = sorted(list(ids_set))
        data["raw_titles"] = sorted(list(titles_set))
        data["urls"] = sorted(list(urls_set))
        data["updated_at"] = datetime.datetime.now().isoformat()

        with open(SEEN_REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Record History Warning] {e}", file=sys.stderr)
SCOUT_SCRIPT = BASE_DIR / "01_content_scout" / "scout_engine.py"
PROD_SCRIPT = BASE_DIR / "02_production" / "article_generator.py"
AUTO_PUBLISHER_SCRIPT = BASE_DIR / "scripts" / "auto_division_publisher.py"
AUTO_PUBLISHER_LOG = BASE_DIR / "pipeline" / "auto_publisher.log"
EMDASH_API = "https://ai-living-lab.pages.dev/_emdash/api/content/posts"

PUBLISHER_LOCK = threading.Lock()
IS_PUBLISHING = False
PIPELINE_LOCK = threading.Lock()
IS_PIPELINE_TICKING = False
IS_EVOLVER_RUNNING = False
APPROVALS_LOCK = threading.Lock()
ACTIVE_APPROVALS = {}
LLM_PROBE_CACHE = {"ts": 0.0, "nodes": [], "mac_cluster": {}, "comfyui": {}, "cloud_compute": {}}
COMFYUI_STATUS_CACHE = {"ts": 0.0, "data": None}
LLM_HISTORY_CACHE = {}

class AICompanyHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        if url.path == "/api/emdash_divisions":
            cache_file = BASE_DIR / "dashboard" / "emdash_status_cache.json"
            data = json.loads(cache_file.read_text("utf-8")) if cache_file.exists() else {}
            self.send_json_response({"status": "ok", "emdash": data})
            return
        elif url.path == "/api/divisions_schedule":
            gantt_file = BASE_DIR / "dashboard" / "divisions_schedule_gantt.json"
            if not gantt_file.exists():
                subprocess.run([sys.executable, str(BASE_DIR / "scripts" / "generate_schedule_gantt.py")], check=False)
            data = json.loads(gantt_file.read_text("utf-8")) if gantt_file.exists() else []
            self.send_json_response({"status": "ok", "divisions_schedule": data})
            return
        elif url.path == "/api/track_record":
            tr_file = BASE_DIR / "dashboard" / "track_record.json"
            if not tr_file.exists():
                subprocess.run([sys.executable, str(BASE_DIR / "scripts" / "generate_track_record.py")], check=False)
            data = json.loads(tr_file.read_text("utf-8")) if tr_file.exists() else {}
            self.send_json_response(data)
            return
        elif url.path == "/api/cluster_telemetry_live":
            self.send_json_response(self.get_live_cluster_telemetry())
            return
        elif url.path == "/api/telemetry_economics":
            self.send_json_response(self.get_live_economics())
            return
        elif url.path == "/api/kanban":
            q_params = urllib.parse.parse_qs(url.query)
            include_all_done = q_params.get("include_all_done", ["0"])[0] == "1"
            self.send_json_response(self.get_kanban_data(include_all_done=include_all_done))
            return
        elif url.path == "/api/ga4_strategy":
            strat_file = BASE_DIR / "dashboard" / "ga4_weekly_strategy.json"
            if not strat_file.exists():
                strat_script = BASE_DIR / "00_strategy_ops" / "run_weekly_strategy.sh"
                if strat_script.exists():
                    subprocess.run(["bash", str(strat_script)], check=False)
            data = json.loads(strat_file.read_text("utf-8")) if strat_file.exists() else {}
            self.send_json_response({"status": "ok", "strategy": data})
            return
        elif url.path == "/api/status":
            self.send_json_response(self.get_system_status())
        elif url.path == "/api/comfyui_status":
            now_ts = time.time()
            if COMFYUI_STATUS_CACHE["data"] is None or (now_ts - COMFYUI_STATUS_CACHE["ts"]) > 30.0:
                COMFYUI_STATUS_CACHE["data"] = comfyui_client.get_status(auto_tunnel=True)
                COMFYUI_STATUS_CACHE["ts"] = now_ts
            self.send_json_response(COMFYUI_STATUS_CACHE["data"])
            return
        elif url.path == "/api/mac_cluster_status":
            import mlx_quiet_cluster  # noqa: E402
            self.send_json_response(mlx_quiet_cluster.get_cluster_status(include_comfyui=True, timeout=0.5))
            return
        elif url.path == "/api/cloud_compute_status":
            import colab_omni_orchestrator  # noqa: E402
            self.send_json_response(colab_omni_orchestrator.get_monthly_plan(probe_colab_live=True))
            return
        elif url.path == "/api/article_styles":
            import article_style_helper  # noqa: E402
            self.send_json_response({"status": "ok", "presets": article_style_helper.load_style_presets()})
            return
        elif url.path == "/api/division_ai_tools":
            tools_file = BASE_DIR / "dashboard" / "division_ai_tools.json"
            if not tools_file.exists():
                scout_script = BASE_DIR / "scripts" / "scout_division_tools.py"
                if scout_script.exists():
                    subprocess.run([sys.executable, str(scout_script)], check=False)
            data = json.loads(tools_file.read_text("utf-8")) if tools_file.exists() else {"status": "ok", "items": []}
            self.send_json_response(data)
            return
        elif url.path == "/api/active_approvals":
            with APPROVALS_LOCK:
                self.send_json_response({"status": "ok", "approvals": ACTIVE_APPROVALS})
            return
        elif url.path == "/api/publisher_status":
            recent_logs = []
            if AUTO_PUBLISHER_LOG.exists():
                lines = AUTO_PUBLISHER_LOG.read_text("utf-8").splitlines()
                recent_logs = lines[-15:] if len(lines) > 15 else lines
            self.send_json_response({
                "status": "ok",
                "is_publishing": IS_PUBLISHING,
                "recent_logs": recent_logs
            })
        elif url.path == "/api/ideas":
            self.send_json_response(self.get_all_ideas())
        elif url.path == "/api/outbox":
            self.send_json_response(self.get_outbox_files())
        elif url.path == "/api/file":
            query = urllib.parse.parse_qs(url.query)
            filepath = query.get("path", [""])[0]
            self.serve_file_content(filepath)
        elif url.path == "/api/svg":
            query = urllib.parse.parse_qs(url.query)
            filepath = query.get("path", [""])[0]
            p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".svg"})
            if p and p.exists():
                self.send_response(200)
                self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
                self.end_headers()
                with open(p, "rb") as f:
                    self.wfile.write(f.read())
            else:
                self.send_json_response({"error": "SVG not found or forbidden"}, status=403 if filepath and p is None else 404)
        elif url.path in ("/", "/index.html", "/office", "/office/"):
            office_path = BASE_DIR / "dashboard" / "office.html"
            if not office_path.exists():
                self.send_json_response({"error": "office.html not found"}, status=404)
                return
            self._serve_html_with_tokens(office_path)
        elif url.path in ("/pipeline", "/pipeline/"):
            p_html = Path.home() / ".hermes/scripts/ai_company_bot/pipeline_dashboard.html"
            if not p_html.exists():
                self.send_json_response({"error": "pipeline_dashboard.html not found"}, status=404)
                return
            self._serve_html_with_tokens(p_html)
        elif url.path in ("/kanban", "/kanban/", "/kanban_board.html"):
            k_html = BASE_DIR / "dashboard" / "kanban.html"
            if not k_html.exists():
                k_html = Path.home() / ".hermes/kanban/kanban_board.html"
            if not k_html.exists():
                self.send_json_response({"error": "kanban.html not found"}, status=404)
                return
            self._serve_html_with_tokens(k_html)
        elif url.path in ("/drive", "/drive/"):
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
        elif url.path == "/divisions" or url.path == "/divisions/":
            self.send_response(302)
            self.send_header("Location", "/?panel=divisions")
            self.end_headers()
        elif url.path == "/divisions/legacy":
            divisions_html = BASE_DIR / "dashboard" / "divisions.html"
            if not divisions_html.exists():
                self.send_json_response({"error": "divisions.html not found"}, status=404)
                return
            self._serve_html_with_tokens(divisions_html)
        elif url.path in ("/ops", "/legacy"):
            legacy_html = BASE_DIR / "dashboard" / "index.html"
            if not legacy_html.exists():
                self.send_json_response({"error": "index.html not found"}, status=404)
                return
            self._serve_html_with_tokens(legacy_html)
        elif url.path in ("/reports", "/reports/", "/daily_report"):
            rep_html = BASE_DIR / "dashboard" / "reports.html"
            if not rep_html.exists():
                self.send_json_response({"error": "reports.html not found"}, status=404)
                return
            self._serve_html_with_tokens(rep_html)
        elif url.path == "/api/daily_reports":
            self.send_json_response(self.get_daily_reports())
        elif url.path in ("/archive", "/archive/", "/published", "/published/"):
            arch_html = BASE_DIR / "dashboard" / "archive.html"
            if not arch_html.exists():
                self.send_json_response({"error": "archive.html not found"}, status=404)
                return
            self._serve_html_with_tokens(arch_html)
        elif url.path == "/api/proxy_preview":
            qs = urllib.parse.parse_qs(url.query)
            target = (qs.get("url") or [""])[0].strip()
            parsed_t = urllib.parse.urlparse(target)
            allowed_hosts = {
                "ai-living-lab.pages.dev",
                "mytoyotahomebottle.pages.dev",
                "ikomainagoyaaichihighschool.pages.dev",
            }
            if parsed_t.scheme != "https" or parsed_t.netloc not in allowed_hosts:
                self.send_json_response({"error": "forbidden preview target"}, status=403)
                return
            try:
                req = urllib.request.Request(target, headers={"User-Agent": "SmartAILife-PreviewProxy/1.0"})
                with urllib.request.urlopen(req, timeout=12) as r:
                    html = r.read().decode("utf-8", errors="ignore")
                base_tag = f'<base href="https://{parsed_t.netloc}/" target="_blank">'
                if "<head>" in html:
                    html = html.replace("<head>", "<head>" + base_tag, 1)
                elif "<HEAD>" in html:
                    html = html.replace("<HEAD>", "<HEAD>" + base_tag, 1)
                else:
                    html = base_tag + html
                b = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            except Exception as exc:
                self.send_json_response({"error": str(exc)}, status=502)
            return
        elif url.path == "/api/published_archive":
            qs = urllib.parse.parse_qs(url.query)
            force_ref = "1" in qs.get("refresh", []) or "true" in qs.get("refresh", [])
            self.send_json_response(self.get_published_archive(force_refresh=force_ref))
        elif url.path.startswith("/article/"):
            slug = urllib.parse.unquote(url.path.split("/article/", 1)[1]).strip("/")
            html_body = self.render_local_article(slug)
            if html_body is None:
                self.send_json_response({"error": f"Article not found: {slug}"}, status=404)
                return
            b = html_body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif url.path.startswith("/api/media/remotion/"):
            fname = Path(urllib.parse.unquote(url.path.split("/api/media/remotion/", 1)[1])).name
            mpath = (REPO_ROOT / "output" / "remotion" / fname).resolve()
            rem_root = (REPO_ROOT / "output" / "remotion").resolve()
            if not str(mpath).startswith(str(rem_root)) or not mpath.is_file() or mpath.suffix.lower() != ".mp4":
                self.send_json_response({"error": "media not found"}, status=404)
                return
            data = mpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "none")
            self.end_headers()
            self.wfile.write(data)
        elif url.path == "/api/youtube_pipeline":
            self.send_json_response(self.get_youtube_pipeline())
        elif url.path == "/api/live_tasks":
            self.send_json_response(self.get_live_tasks())
        elif url.path.startswith("/assets/"):
            rel_path = urllib.parse.unquote(url.path[len("/assets/"):]).lstrip("/")
            assets_root = (BASE_DIR / "dashboard" / "assets").resolve()
            target = (assets_root / rel_path).resolve()
            if not target.is_relative_to(assets_root) or not target.is_file():
                self.send_json_response({"error": "asset not found"}, status=404)
                return
            ext = target.suffix.lower()
            ctype = {
                ".woff2": "font/woff2",
                ".woff": "font/woff",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".svg": "image/svg+xml; charset=utf-8",
                ".png": "image/png",
                ".json": "application/json; charset=utf-8",
            }.get(ext, "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if ext in (".woff2", ".woff", ".png"):
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
            else:
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(target.read_bytes())
            return
        elif url.path == "/api/llm_history":
            qs = urllib.parse.parse_qs(url.query)
            eng = (qs.get("engine") or ["yasakani"])[0].strip() or "yasakani"
            try:
                lim = min(200, max(5, int((qs.get("limit") or ["50"])[0])))
            except Exception:
                lim = 50
            self.send_json_response(self.get_llm_history(eng, limit=lim))
        elif url.path == "/api/env_config":
            env_path = Path(__file__).resolve().parent / ".env"
            content = env_path.read_text(encoding="utf-8", errors="ignore") if env_path.exists() else "GEMINI_API_KEY=\n"
            self.send_json_response({"content": content, "path": str(env_path)})
        elif url.path == "/api/browse_files":
            qs = urllib.parse.parse_qs(url.query)
            req_dir = (qs.get("dir", [""])[0] or "/home/miner/apps/AILabobo").strip()
            target_dir = Path(req_dir).expanduser().resolve()
            if not target_dir.exists() or not target_dir.is_dir():
                target_dir = Path("/home/miner/apps/AILabobo")
            items = []
            try:
                for entry in sorted(target_dir.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
                    if entry.name.startswith(".") or entry.name == "__pycache__":
                        continue
                    items.append({
                        "name": entry.name,
                        "path": str(entry),
                        "is_dir": entry.is_dir(),
                    })
            except Exception as e:
                self.send_json_response({"dir": str(target_dir), "parent": str(target_dir.parent), "items": [], "error": str(e)})
                return
            self.send_json_response({
                "dir": str(target_dir),
                "parent": str(target_dir.parent),
                "items": items[:300],
            })
        elif url.path == "/api/antigravity_sessions":
            import sqlite3
            qs = urllib.parse.parse_qs(url.query)
            q = (qs.get("q", [""])[0] or "").strip()
            limit = min(int(qs.get("limit", ["300"])[0] or 300), 1000)
            db_path = BASE_DIR / "dashboard" / "antigravity_prompts.db"
            if not db_path.exists():
                self.send_json_response({"sessions": [], "total_sessions": 0, "total_prompts": 0})
                return
            conn = sqlite3.connect(db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            tot_s = conn.execute("SELECT COUNT(*) FROM antigravity_sessions").fetchone()[0]
            tot_p = conn.execute("SELECT COUNT(*) FROM antigravity_prompts").fetchone()[0]
            if q:
                like = f"%{q}%"
                rows = conn.execute(
                    """SELECT session_id, updated_at, prompt_count, first_prompt, last_prompt
                       FROM antigravity_sessions
                       WHERE session_id LIKE ? OR first_prompt LIKE ? OR last_prompt LIKE ?
                       ORDER BY updated_at DESC LIMIT ?""",
                    (like, like, like, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT session_id, updated_at, prompt_count, first_prompt, last_prompt
                       FROM antigravity_sessions ORDER BY updated_at DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            conn.close()
            self.send_json_response({
                "total_sessions": tot_s,
                "total_prompts": tot_p,
                "sessions": [dict(r) for r in rows],
            })
        elif url.path == "/api/antigravity_prompts":
            import sqlite3
            qs = urllib.parse.parse_qs(url.query)
            sid = (qs.get("session_id", [""])[0] or "").strip()
            db_path = BASE_DIR / "dashboard" / "antigravity_prompts.db"
            if not db_path.exists() or not sid:
                self.send_json_response({"session_id": sid, "prompts": []})
                return
            conn = sqlite3.connect(db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT seq, role, ts, prompt_text FROM antigravity_prompts WHERE session_id = ? ORDER BY seq ASC",
                (sid,),
            ).fetchall()
            conn.close()
            self.send_json_response({"session_id": sid, "prompts": [dict(r) for r in rows]})
        elif url.path == "/api/llm_node_logs":
            import sqlite3
            qs = urllib.parse.parse_qs(url.query)
            engine_q = (qs.get("engine", [""])[0] or "").strip().lower()
            limit = min(int(qs.get("limit", ["500"])[0] or 500), 5000)
            days = min(int(qs.get("days", ["3"])[0] or 3), 30)
            db_path = BASE_DIR / "dashboard" / "llm_usage.db"
            hist_path = BASE_DIR / "dashboard" / "llm_usage_history.jsonl"
            conn = sqlite3.connect(db_path, timeout=5.0)
            conn.row_factory = sqlite3.Row
            # 差分同期: 直近100行のみ軽量チェックしてDBへ反映
            if hist_path.exists():
                try:
                    lines = hist_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-100:]
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            r = json.loads(line)
                        except Exception:
                            continue
                        tok = int(r.get("total_tokens") or r.get("completion_tokens") or r.get("est_tokens") or 0)
                        conn.execute(
                            """INSERT OR IGNORE INTO llm_usage_logs
                            (ts, engine, ok, wall_sec, output_chars, prompt_tokens, completion_tokens, total_tokens, tps, model, caller, source, error)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                str(r.get("ts") or ""),
                                str(r.get("engine") or "").lower(),
                                1 if bool(r.get("ok", True)) else 0,
                                float(r.get("wall_sec") or 0.0),
                                int(r.get("output_chars") or 0),
                                int(r.get("prompt_tokens") or 0),
                                int(r.get("completion_tokens") or r.get("est_tokens") or 0),
                                tok,
                                float(r.get("tps") or 0.0),
                                str(r.get("model") or ""),
                                str(r.get("caller") or r.get("source") or "-"),
                                str(r.get("source") or ""),
                                str(r.get("error") or ""),
                            ),
                        )
                    conn.commit()
                except Exception:
                    pass
            cutoff = (datetime.datetime.now() - datetime.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
            like_pat = f"%{engine_q}%" if engine_q else "%"
            agg = conn.execute(
                """SELECT COUNT(*) AS cnt, COALESCE(SUM(ok),0) AS ok_cnt,
                   COALESCE(SUM(wall_sec),0) AS wall_sum, COALESCE(SUM(total_tokens),0) AS tok_sum,
                   COALESCE(AVG(CASE WHEN tps > 0 THEN tps END), 0) AS avg_tps,
                   MIN(ts) AS min_ts
                   FROM llm_usage_logs WHERE engine LIKE ? AND ts >= ?""",
                (like_pat, cutoff),
            ).fetchone()
            total_calls = int(agg["cnt"] or 0)
            ok_count = int(agg["ok_cnt"] or 0)
            fail_count = total_calls - ok_count
            success_rate_pct = round((ok_count / total_calls) * 100.0, 1) if total_calls else 0.0
            total_wall = float(agg["wall_sum"] or 0.0)
            total_tokens = int(agg["tok_sum"] or 0)
            avg_tps = round(float(agg["avg_tps"] or 0.0), 1)
            real_uptime_pct = 0.0
            span_hours = 0.0
            if agg["min_ts"]:
                try:
                    t0 = datetime.datetime.fromisoformat(agg["min_ts"])
                    t_now = datetime.datetime.now(t0.tzinfo) if t0.tzinfo else datetime.datetime.now()
                    span_sec = max((t_now - t0).total_seconds(), 1.0)
                    span_hours = round(span_sec / 3600.0, 2)
                    real_uptime_pct = round(min(100.0, (total_wall / span_sec) * 100.0), 2)
                except Exception:
                    pass
            cur_rows = conn.execute(
                """SELECT ts, caller, source, prompt_tokens, completion_tokens, total_tokens, output_chars, tps, wall_sec, ok, model, error
                   FROM llm_usage_logs WHERE engine LIKE ? AND ts >= ?
                   ORDER BY ts DESC LIMIT ?""",
                (like_pat, cutoff, limit),
            ).fetchall()
            logs = [{
                "ts": r["ts"],
                "caller": r["caller"],
                "source": r["source"],
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "tokens": r["total_tokens"],
                "output_chars": r["output_chars"],
                "tps": round(float(r["tps"] or 0), 1),
                "wall_sec": round(float(r["wall_sec"] or 0), 2),
                "ok": bool(r["ok"]),
                "model": r["model"],
                "error": r["error"],
            } for r in cur_rows]
            conn.close()
            self.send_json_response({
                "engine": engine_q,
                "days": days,
                "total_calls": total_calls,
                "ok_count": ok_count,
                "fail_count": fail_count,
                "success_rate_pct": success_rate_pct,
                "avg_tps": avg_tps,
                "total_wall_sec": round(total_wall, 1),
                "total_tokens": total_tokens,
                "span_hours": span_hours,
                "real_uptime_pct": real_uptime_pct,
                "logs": logs,
            })
        elif url.path == "/api/office_live":
            self.send_json_response(self.get_office_live())
        elif url.path == "/api/public_boundary":
            self.send_json_response(self._public_boundary_report())
        elif url.path == "/api/divisions_data":
            self.send_json_response(self.get_divisions_data())
        elif url.path == "/api/device_power_stats":
            self.send_json_response(self.get_device_power_stats())
        elif url.path == "/api/state":
            self.send_json_response(self.get_hud_state())
        elif url.path == "/api/trash":
            self.send_json_response({"status": "ok", "items": self.get_trash_items()})
        elif url.path == "/api/audit":
            items = []
            if AUDIT_LOG_FILE.exists():
                try:
                    items = json.loads(AUDIT_LOG_FILE.read_text("utf-8"))
                except Exception:  # noqa: BLE001
                    items = []
            self.send_json_response({"status": "ok", "items": items[-120:][::-1]})
        elif url.path == "/api/duplicates":
            self.send_json_response(reconcile_pipeline(dry_run=True))
        elif url.path == "/api/restart_plan":
            # 再起動要求の前に稼働環境を報告する（トークンは不要・値は返さない）
            try:
                root = Path.cwd().resolve()
            except Exception:
                root = BASE_DIR
            in_container = Path("/.dockerenv").exists()
            if not in_container and Path("/proc/1/cgroup").exists():
                try:
                    blob = Path("/proc/1/cgroup").read_bytes()
                    in_container = b"docker" in blob or b"/kubepods" in blob
                except Exception:
                    pass
            git_rc, git_head = "", ""
            if shutil.which("git"):
                try:
                    r = subprocess.run(["git", "-C", str(REPO_ROOT), "log", "--oneline", "-1"],
                                       capture_output=True, text=True, timeout=20)
                    git_rc = "available"
                    git_head = (r.stdout or r.stderr or "").strip().splitlines()[0][:80] if (r.stdout or r.stderr) else ""
                except Exception as exc:
                    git_rc = f"error: {type(exc).__name__}"
            actions = []
            if in_container and not shutil.which("docker"):
                actions.append("このHUDはコンテナ内で稼働中のため、コンテナ内からは自己再起動できません。host 側で再起動してください:")
                actions.append("(a) ASUSTOR の Docker アプリ → Container List → ai-company-dashboard を再起動（コンテナの再起動だけで良く、イメージ再ビルドは不要）")
                actions.append("(b) NAS の SSH/Terminal で: cd /volume1/Docker/SmartAILife/ai_company && docker compose restart ai-company-dashboard")
                actions.append("(c) 上記が使えない場合: cd /volume1/Docker/SmartAILife && sh ai_company/run_docker_nas.sh")
            elif shutil.which("docker"):
                actions.append("HUD 再起動ボタンで docker compose restart ai-company-dashboard を自動実行できます")
            else:
                actions.append("HUD 再起動ボタンで HUD プロセスを起動し直します")
            self.send_json_response({
                "status": "ok",
                "hud_rev": HUD_REV,
                "code_root": str(root),
                "repo_root": str(REPO_ROOT),
                "in_container": in_container,
                "docker_available": bool(shutil.which("docker")),
                "git_available": bool(shutil.which("git")),
                "git_status": git_rc,
                "git_head": git_head,
                "recommended_actions": actions,
            })
        elif url.path == "/api/ops_link":
            # 運営トークンは初期HTMLに埋め込まず、押した時にローカルHUDから渡す
            tok = self._ops_token()
            self.send_json_response({
                "status": "ok" if tok else "no_token",
                "url": f"https://ai-living-lab.pages.dev/ops-login?ops_token={tok}" if tok else "",
                "token_available": bool(tok),
            })
        elif url.path in ("/adk-bridge", "/bridge", "/adk_bridge.html"):
            html_path = Path(__file__).resolve().parent / "adk_bridge.html"
            if not html_path.exists():
                self.send_error(404, "adk_bridge.html not found")
                return
            data = html_path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        elif url.path == "/api/bridge/files":
            if not self._bridge_authorized(url.query):
                self.send_json_response({"error": "認証エラー: 有効な BRIDGE_AUTH_TOKEN が必要です。"}, status=401)
                return
            q = urllib.parse.parse_qs(url.query)
            output_dir = q.get("output_dir", ["./generated"])[0]
            module_name = q.get("module_name", ["solution"])[0]
            target_file = q.get("target_file", [""])[0].strip()
            test_file = q.get("test_file", [""])[0].strip()
            repo_dir = q.get("repo_dir", [""])[0].strip()
            repo_base = Path(repo_dir) if repo_dir else None

            if target_file:
                t_path = Path(target_file)
                code_file = (repo_base / t_path) if (repo_base and not t_path.is_absolute()) else t_path
                if test_file:
                    tst_p = Path(test_file)
                    tst_file = (repo_base / tst_p) if (repo_base and not tst_p.is_absolute()) else tst_p
                else:
                    tst_file = code_file.parent / f"test_{code_file.name}"
                diff_file = code_file.with_suffix(code_file.suffix + ".diff")
            else:
                o_path = Path(output_dir)
                base = (repo_base / o_path) if (repo_base and not o_path.is_absolute()) else o_path
                code_file = base / f"{module_name}.py"
                tst_file = base / f"test_{module_name}.py"
                diff_file = base / f"{module_name}.py.diff"

            self.send_json_response({
                "code": code_file.read_text(encoding="utf-8") if code_file.exists() else "",
                "test": tst_file.read_text(encoding="utf-8") if tst_file.exists() else "",
                "diff": diff_file.read_text(encoding="utf-8") if diff_file.exists() else "",
            })
            return
        else:
            super().do_GET()

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        content_length = int(self.headers.get("Content-Length", 0))
        post_data = self.rfile.read(content_length) if content_length > 0 else b"{}"
        try:
            body = json.loads(post_data.decode("utf-8"))
        except Exception:
            body = {}

        if url.path == "/api/env_config":
            content = str(body.get("content") or "")
            env_path = Path(__file__).resolve().parent / ".env"
            env_path.write_text(content, encoding="utf-8")
            for _line in content.splitlines():
                _line = _line.strip()
                if not _line or _line.startswith("#") or "=" not in _line:
                    continue
                _k, _v = _line.split("=", 1)
                os.environ[_k.strip()] = _v.strip().strip('"').strip("'")
            self.send_json_response({"ok": True, "path": str(env_path)})
            return
        if url.path == "/api/restart_server":
            self.send_json_response({"ok": True, "message": "Restarting server.py..."})
            def _do_restart():
                import time
                time.sleep(0.5)
                os.execv(sys.executable, [sys.executable] + sys.argv)
            threading.Thread(target=_do_restart, daemon=True).start()
            return
        if url.path == "/api/local_chat":
            prompt = str(body.get("prompt") or "").strip()
            history = body.get("history") or []
            if not prompt:
                self.send_json_response({"error": "プロンプトが空です"}, status=400)
                return
            msgs = [{"role": "system", "content": "あなたはAntigravityのバックアップとして動作する2Dカンパニー開発アシスタントです。日本語で簡潔かつ正確に回答してください。"}]
            for h in history[-6:]:
                r = "assistant" if h.get("role") == "assistant" else "user"
                msgs.append({"role": r, "content": str(h.get("prompt_text") or "")[:1500]})
            msgs.append({"role": "user", "content": prompt})
            reply = None
            used_model = ""
            last_err = ""
            for url_ep, mdl in [
                ("http://127.0.0.1:47832/v1/chat/completions", "qwen3.8-27b"),
                ("http://127.0.0.1:18500/v1/chat/completions", "inkling-2-mini-custom-inkling-2-mini-sqv2-20-chips"),
            ]:
                try:
                    req = urllib.request.Request(
                        url_ep,
                        data=json.dumps({"model": mdl, "messages": msgs, "temperature": 0.3, "max_tokens": 1500}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        res_data = json.loads(resp.read().decode("utf-8"))
                        reply = res_data["choices"][0]["message"]["content"]
                        used_model = mdl
                        break
                except Exception as e:
                    last_err = str(e)
            if reply is None:
                self.send_json_response({"error": f"ローカルLLM接続失敗: {last_err}"}, status=500)
                return
            self.send_json_response({"ok": True, "reply": reply, "model": used_model})
            return
        if url.path == "/api/bridge/run":
            if not self._bridge_authorized(url.query):
                self.send_json_response({"error": "認証エラー: 有効な BRIDGE_AUTH_TOKEN が必要です。"}, status=401)
                return
            self._handle_bridge_run(body)
            return
        elif url.path.startswith("/api/bridge/cancel/"):
            if not self._bridge_authorized(url.query):
                self.send_json_response({"error": "認証エラー: 有効な BRIDGE_AUTH_TOKEN が必要です。"}, status=401)
                return
            task_id = url.path.split("/api/bridge/cancel/", 1)[1].strip()
            self._handle_bridge_cancel(task_id)
            return
        elif url.path == "/api/webhook/github":
            self._handle_github_webhook(post_data)
            return
        if url.path == "/api/restart":
            gate = self._ops_authorized()
            if not gate.get("ok"):
                self.send_json_response(
                    {"status": "error", "message": "HUD の再起動には運営者トークンが必要です。" + gate.get("reason", "")},
                    status=403,
                )
                return
            audit("hud_restart", "HUDサーバー再起動を要求（docker / nohup のいずれかで実行）")
            self.send_json_response({
                "status": "restarting",
                "message": "再起動を開始します。10〜60秒後に http://192.168.2.100:8899 が応答を再開します。",
                "method": "docker compose restart → 不可なら HUD プロセスを起動し直し（コンテナ内稼働中は host 側手順を案内）",
            })
            threading.Thread(target=self._spawn_restart, daemon=True).start()
            return
        if url.path == "/api/run_ga4_strategy":
            def run_strat_worker():
                strat_script = BASE_DIR / "00_strategy_ops" / "run_weekly_strategy.sh"
                if strat_script.exists():
                    subprocess.run(["bash", str(strat_script)], capture_output=True, text=True)

            threading.Thread(target=run_strat_worker, daemon=True).start()
            self.send_json_response({"status": "started", "message": "事業戦略部（GA4週次戦略バッチ）の実行を開始しました。"})
            return
        elif url.path == "/api/run_youtube_autopilot":
            try:
                import subprocess as _sp
                _runner = REPO_ROOT / "ai_company" / "02_production" / "youtube_slide_autopilot_runner.py"
                _py = "/home/miner/apps/venv/bin/python3"
                _cmd = [_py, str(_runner), "--count", "1"]
                if (body or {}).get("force"):
                    _cmd.append("--force")
                _proc = _sp.Popen(_cmd, cwd=str(REPO_ROOT), start_new_session=True)
                self.send_json_response({"status": "started", "pid": _proc.pid})
            except Exception as _e:
                self.send_json_response({"status": "error", "error": str(_e)}, status=500)
            return
        elif url.path == "/api/recover_working":
            try:
                import sys as _sys
                _prod_dir = str(BASE_DIR / "02_production")
                if _prod_dir not in _sys.path:
                    _sys.path.insert(0, _prod_dir)
                import working_watchdog
                stale_min = int((body or {}).get("stale_minutes", 30))
                lim = int((body or {}).get("limit", 2))
                res = working_watchdog.recover_stale(stale_minutes=stale_min, limit=lim, async_mode=True)
                self.send_json_response(res)
            except Exception as _e:
                self.send_json_response({"status": "error", "error": str(_e)}, status=500)
            return
        elif url.path == "/api/run_pipeline_tick":
            global IS_PIPELINE_TICKING
            with PIPELINE_LOCK:
                if IS_PIPELINE_TICKING:
                    self.send_json_response({"status": "busy", "message": "パイプラインTickは既に実行中です。"}, status=409)
                    return
                IS_PIPELINE_TICKING = True
            promote_limit = int(body.get("promote_limit", 2))

            def run_tick_worker():
                global IS_PIPELINE_TICKING
                try:
                    tick_script = BASE_DIR / "scripts" / "autonomous_pipeline_tick.py"
                    if tick_script.exists():
                        subprocess.run(
                            [sys.executable, str(tick_script), "--promote-limit", str(promote_limit)],
                            capture_output=True,
                            text=True,
                            timeout=600,
                        )
                finally:
                    with PIPELINE_LOCK:
                        IS_PIPELINE_TICKING = False

            threading.Thread(target=run_tick_worker, daemon=True).start()
            audit("pipeline_tick_manual", f"2Dオフィスからパイプライン一斉稼働を実行 (promote_limit={promote_limit})")
            self.send_json_response({"status": "started", "message": "全ラボのパイプラインTick（滞留解消＆自動執筆・公開）を開始しました。"})
            return
        elif url.path == "/api/run_evolver":
            global IS_EVOLVER_RUNNING
            with PIPELINE_LOCK:
                if IS_EVOLVER_RUNNING:
                    self.send_json_response({"status": "busy", "message": "Harness Evolverは既に実行中です。"}, status=409)
                    return
                IS_EVOLVER_RUNNING = True
            division = str(body.get("division", "smartailife"))

            def run_evolver_worker():
                global IS_EVOLVER_RUNNING
                try:
                    ev_script = BASE_DIR / "harness_evolver" / "evolver.py"
                    if ev_script.exists():
                        subprocess.run(
                            [sys.executable, str(ev_script), "run", "--division", division, "--baseline-only"],
                            capture_output=True,
                            text=True,
                            timeout=300,
                        )
                finally:
                    with PIPELINE_LOCK:
                        IS_EVOLVER_RUNNING = False

            threading.Thread(target=run_evolver_worker, daemon=True).start()
            audit("evolver_manual", f"2DオフィスからHarness Evolverを実行 ({division})")
            self.send_json_response({"status": "started", "message": f"🧬 Harness Evolver ({division}) の評価・進化チェックを開始しました。"})
            return
        elif url.path == "/api/publish_emdash":
            site_id = body.get("site_id", "aichi-high")
            title = body.get("title", "AIカンパニー特集記事")
            slug = body.get("slug", "auto-post")
            topic = body.get("topic", title)
            prefer = body.get("prefer", "auto")
            style_preset = str(body.get("style_preset") or "default").strip()
            style_url = str(body.get("style_url") or "").strip()
            cmd = [
                sys.executable, str(PROD_SCRIPT),
                "--topic", topic, "--title", title,
                "--site-id", site_id, "--slug", slug, "--prefer", prefer,
                "--style", style_preset,
            ]
            if style_url:
                cmd.extend(["--style-url", style_url])
            res = subprocess.run(cmd, capture_output=True, text=True)
            pkg_out = ""
            if res.returncode == 0:
                pkg_script = BASE_DIR / "scripts" / "article_package_builder.py"
                if pkg_script.exists():
                    pkg_res = subprocess.run(
                        [sys.executable, str(pkg_script), "--title", title, "--slug", slug, "--division", site_id],
                        capture_output=True,
                        text=True,
                        timeout=360,
                    )
                    pkg_out = pkg_res.stdout or pkg_res.stderr
            self.send_json_response({"status": "success" if res.returncode == 0 else "error", "output": res.stdout, "stderr": res.stderr, "package_output": pkg_out})
            return
        elif url.path == "/api/analyze_style_url":
            import article_style_helper  # noqa: E402
            target_url = str(body.get("url") or "").strip()
            res = article_style_helper.analyze_style_url(target_url, timeout=8.0)
            self.send_json_response(res, status=200 if res.get("ok") else 400)
            return
        elif url.path == "/api/auto_publish_all":
            # 全8ラボの自律記事執筆＆公開をバックグラウンドスレッドで起動（統合ハブ article_generator 経由）
            global IS_PUBLISHING
            with PUBLISHER_LOCK:
                if IS_PUBLISHING:
                    self.send_json_response({"status": "busy", "message": "全ラボの記事生成バッチが既に実行中です。"}, status=409)
                    return
                IS_PUBLISHING = True

            prefer = body.get("prefer", "auto")
            division = body.get("division", "all")

            def run_worker():
                global IS_PUBLISHING
                try:
                    cmd = [sys.executable, str(PROD_SCRIPT), "--batch-divisions", division, "--prefer", prefer]
                    subprocess.run(cmd, capture_output=True, text=True)
                finally:
                    with PUBLISHER_LOCK:
                        IS_PUBLISHING = False

            worker_thread = threading.Thread(target=run_worker, daemon=True)
            worker_thread.start()

            self.send_json_response({
                "status": "started",
                "message": f"全8ラボの自律記事執筆＆公開を開始しました（優先モデル: {prefer}）。バックグラウンドで各ラボ1記事ずつ生成・公開されます。"
            })
            return
        elif url.path == "/api/scout":
            # 新規コンテンツ発掘の実行（全8ラボまたは指定ラボ）
            division = body.get("division", "all")
            count = body.get("count", 1)
            cmd = [sys.executable, str(SCOUT_SCRIPT), "--division", str(division), "--count", str(count)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success",
                "message": "全8ラボコンテンツ発掘完了",
                "output": res.stdout,
                "ideas": self.get_all_ideas()
            })
        elif url.path == "/api/refresh_division_tools":
            # LAB AI TOOLS の動的探索・入れ替え更新
            trigger = body.get("trigger", "manual_refresh")
            scout_script = BASE_DIR / "scripts" / "scout_division_tools.py"
            res = subprocess.run([sys.executable, str(scout_script), "--trigger", trigger], capture_output=True, text=True)
            tools_file = BASE_DIR / "dashboard" / "division_ai_tools.json"
            data = json.loads(tools_file.read_text("utf-8")) if tools_file.exists() else {"status": "ok", "items": []}
            self.send_json_response({
                "status": "success",
                "message": "LAB AI TOOLS を最新のツールプールから入れ替え更新しました",
                "data": data,
                "output": res.stdout
            })
            return
        elif url.path == "/api/dismiss_division_tool":
            # 特定のLAB AI TOOLを非表示（削除）にして次回以降除外
            tool_id = body.get("tool_id", "").strip()
            if not tool_id:
                self.send_json_response({"status": "error", "message": "tool_id required"}, status=400)
                return
            dismissed_file = BASE_DIR / "dashboard" / "dismissed_tools.json"
            dismissed_set = set()
            if dismissed_file.exists():
                try:
                    d_data = json.loads(dismissed_file.read_text("utf-8"))
                    if isinstance(d_data, list):
                        dismissed_set = set(d_data)
                    elif isinstance(d_data, dict):
                        dismissed_set = set(d_data.get("dismissed_ids", []))
                except Exception:
                    pass
            dismissed_set.add(tool_id)
            dismissed_file.write_text(json.dumps({"dismissed_ids": sorted(list(dismissed_set))}, ensure_ascii=False, indent=2), "utf-8")

            # 即座に再探索して最新リストを返す
            scout_script = BASE_DIR / "scripts" / "scout_division_tools.py"
            subprocess.run([sys.executable, str(scout_script), "--trigger", "dismiss_reload"], capture_output=True, text=True)
            tools_file = BASE_DIR / "dashboard" / "division_ai_tools.json"
            data = json.loads(tools_file.read_text("utf-8")) if tools_file.exists() else {"status": "ok", "items": []}
            self.send_json_response({
                "status": "success",
                "message": f"ツール [{tool_id}] を非表示にし、新しいツールを自動補充しました",
                "data": data
            })
            return
        elif url.path == "/api/trash_item":
            # 企画・成果物を「完全削除」せずゴミ箱へ。復元できるのが前提。
            kind = body.get("kind", "idea")
            idea_id = (body.get("idea_id") or "").strip()
            filepath = (body.get("path") or "").strip()
            reason = (body.get("reason") or "owner_trash").strip()
            target = None
            if filepath:
                p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR,))
                if not p or not p.exists():
                    self.send_json_response({"status": "error", "message": "対象ファイルが見つからないかアクセス拒否されました"}, status=403 if p is None else 404)
                    return
                target = p
            elif idea_id:
                for d in (PIPELINE_PENDING, PIPELINE_WORKING, PIPELINE_IDEAS, PIPELINE_OUTBOX):
                    cand = d / f"{idea_id}.json"
                    if cand.exists():
                        target = cand
                        break
                    cand_md = d / f"{idea_id}.md"
                    if cand_md.exists():
                        target = cand_md
                        break
            if target is None:
                self.send_json_response({"status": "error", "message": "ゴミ箱へ移動する対象が見つかりません"}, status=404)
                return
            title = ""
            try:
                txt = target.read_text("utf-8", errors="replace")
                if target.suffix == ".json":
                    title = json.loads(txt).get("title", "")
                    url_ = str(json.loads(txt).get("source_url", ""))
                else:
                    m = re.search(r'^title:\s*"?([^"\n]+)', txt, re.M)
                    title = m.group(1) if m else ""
                    url_ = ""
                record_to_history(idea_id or target.stem, title, url_)
            except Exception:  # noqa: BLE001
                pass
            name = move_to_trash(target, reason=reason, keep_name=target.name)
            audit("trash", idea_id or target.name, f"{kind} -> {name} ({title[:60]})")
            self.send_json_response({
                "status": "success",
                "message": f"[{title or idea_id or target.name}] をゴミ箱へ移動しました（復元可能）",
                "trash_name": name,
                "ideas": self.get_all_ideas(),
                "outbox": self.get_outbox_files(),
            })
            return
        elif url.path == "/api/restore":
            trash_name = (body.get("trash_name") or "").strip()
            meta = None
            for mf in PIPELINE_TRASH.glob("*.reason.json"):
                try:
                    m = json.loads(mf.read_text("utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if m.get("trash_name") == trash_name:
                    meta, src = m, PIPELINE_TRASH / trash_name
                    mf.unlink(missing_ok=True)
                    break
            if not meta:
                self.send_json_response({"status": "error", "message": "ゴミ箱に見つかりません"}, status=404)
                return
            src = PIPELINE_TRASH / meta["trash_name"]
            if not src.exists():
                self.send_json_response({"status": "error", "message": "ゴミ箱の実体が見つかりません"}, status=404)
                return
            dst_raw = meta.get("original_dir") or str(PIPELINE_PENDING)
            dst_dir = self._resolve_safe_path(dst_raw, allowed_roots=(BASE_DIR,))
            if not dst_dir or not meta.get("original") or Path(meta["original"]).name != meta["original"]:
                self.send_json_response({"status": "error", "message": "復元先パスが許可されていません"}, status=403)
                return
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / meta["original"]
            import shutil
            shutil.move(str(src), str(dst))
            # 復元した物が次回起動時の自動整合で消えないよう許可リストへ登録（タイトル/URL）
            r_title, r_url = "", ""
            try:
                txt = dst.read_text("utf-8", errors="replace")
                if dst.suffix == ".json":
                    rd = json.loads(txt)
                    r_title = rd.get("title", "")
                    r_url = str(rd.get("source_url", "")).strip().rstrip("/")
                else:
                    m = re.search(r'^title:\s*"?([^"\n]+)', txt, re.M)
                    r_title = m.group(1) if m else dst.stem
            except Exception:  # noqa: BLE001
                pass
            if r_title or r_url:
                record_restore_allow(r_title, r_url)
            # ゴミ箱に戻した物が「却下済み履歴」で消えないよう、対応する再起案防止レコードを除去する
            stem = Path(meta.get("original") or "").stem
            cleared = 0
            for rf in list(PIPELINE_REJECTED.glob("*.json")):
                try:
                    rec = json.loads(rf.read_text("utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                if stem and (str(rec.get("id")) == stem or str(rec.get("slug")) == stem or rf.stem == stem):
                    rf.unlink(missing_ok=True)
                    cleared += 1
            audit("restore", meta["original"],
                  f"trash/{meta['trash_name']} -> {dst_dir.name}" + (f" (再起案防止レコード {cleared} 件解除)" if cleared else ""))
            self.send_json_response({
                "status": "success",
                "message": f"{meta['original']} を {dst_dir.name}/ へ復元しました",
                "restored_to": str(dst),
                "ideas": self.get_all_ideas(),
                "outbox": self.get_outbox_files(),
            })
            return
        elif url.path == "/api/empty_trash":
            removed = 0
            for f in list(PIPELINE_TRASH.glob("*")):
                if f.is_file():
                    f.unlink(missing_ok=True)
                    removed += 1
            audit("empty_trash", "all", f"{removed} files")
            self.send_json_response({"status": "success", "message": f"ゴミ箱を空にしました（{removed} 件）", "removed": removed})
            return
        elif url.path == "/api/reconcile":
            dry = bool(body.get("dry_run"))
            res = reconcile_pipeline(dry_run=dry)
            audit("reconcile", "pipeline", f"purged={len(res['purged'])} dry={dry}")
            self.send_json_response({
                "status": "success",
                "message": f"重複 {len(res['purged'])} 件{'（検出のみ）' if dry else 'をゴミ箱へ退避しました'}",
                "result": res,
                "ideas": self.get_all_ideas(),
            })
            return
        elif url.path == "/api/approve":
            # 企画の承認＆制作実行（オーナー指示コメントを反映・バックグラウンド非同期処理）
            idea_id = body.get("idea_id", "")
            user_comment = body.get("user_comment", "").strip()
            prefer = body.get("prefer", "auto")
            style_preset = str(body.get("style_preset") or "default").strip()
            style_url = str(body.get("style_url") or "").strip()
            if not idea_id:
                self.send_json_response({"status": "error", "message": "idea_id required"}, status=400)
                return

            target_file = PIPELINE_PENDING / f"{idea_id}.json"
            working_file = PIPELINE_WORKING / f"{idea_id}.json"
            if not target_file.exists() and not working_file.exists():
                self.send_json_response({"status": "error", "message": f"企画ファイルが見つかりません: {idea_id}"}, status=404)
                return

            # 承認ボタン押下直後に pending から working へ即座に物理移動して再出現を100%防止
            PIPELINE_WORKING.mkdir(parents=True, exist_ok=True)
            if target_file.exists():
                try:
                    with open(target_file, "r", encoding="utf-8") as f:
                        idea_tmp = json.load(f)
                    idea_tmp["status"] = "working"
                    idea_tmp["writing_status"] = "running"
                    idea_tmp["user_comment"] = user_comment
                    with open(working_file, "w", encoding="utf-8") as f:
                        json.dump(idea_tmp, f, ensure_ascii=False, indent=2)
                    target_file.unlink(missing_ok=True)
                except Exception as e:
                    print(f"[Immediate move to working error] {e}", file=sys.stderr)

            with APPROVALS_LOCK:
                ACTIVE_APPROVALS[idea_id] = {
                    "status": "running",
                    "started_at": datetime.datetime.now().isoformat(),
                    "user_comment": user_comment,
                    "prefer": prefer
                }

            # Hermes カンバンのステータスを進行中(in_progress)に即時同期
            kanban_mgr = Path.home() / ".hermes" / "kanban" / "kanban_manager.py"
            if kanban_mgr.exists():
                try:
                    subprocess.run([sys.executable, str(kanban_mgr), "update", "--id", idea_id, "--status", "in_progress"], capture_output=True, check=False)
                except Exception:
                    pass

            def run_approve_worker(iid, comment, pref, s_preset, s_url):
                try:
                    cmd = [sys.executable, str(PROD_SCRIPT), iid, "--comment", comment, "--prefer", pref, "--style", s_preset]
                    if s_url:
                        cmd.extend(["--style-url", s_url])
                    res = subprocess.run(cmd, capture_output=True, text=True)
                    with APPROVALS_LOCK:
                        if res.returncode == 0:
                            ACTIVE_APPROVALS[iid] = {
                                "status": "completed",
                                "finished_at": now_iso()
                            }
                        else:
                            ACTIVE_APPROVALS[iid] = {
                                "status": "error",
                                "error": (res.stderr or res.stdout or "")[-1200:],
                                "finished_at": now_iso()
                            }
                except Exception as ex:
                    with APPROVALS_LOCK:
                        ACTIVE_APPROVALS[iid] = {
                            "status": "error",
                            "error": str(ex),
                            "finished_at": now_iso()
                        }
                persist_approvals()
                audit("approve_worker", iid, ACTIVE_APPROVALS.get(iid, {}).get("status", "?"))

            th = threading.Thread(target=run_approve_worker, args=(idea_id, user_comment, prefer, style_preset, style_url), daemon=True)
            th.start()

            self.send_json_response({
                "status": "accepted",
                "message": f"企画 [{idea_id}] を承認しました。指示コメントを反映し、バックグラウンドで記事生成＆EmDash入稿を開始しました。",
                "idea_id": idea_id,
                "ideas": self.get_all_ideas()
            })
        elif url.path == "/api/reject":
            idea_id = body.get("idea_id", "")
            target_file = PIPELINE_PENDING / f"{idea_id}.json"
            PIPELINE_REJECTED.mkdir(parents=True, exist_ok=True)
            if target_file.exists():
                try:
                    with open(target_file, "r", encoding="utf-8") as f:
                        idea_data = json.load(f)
                    idea_data["status"] = "rejected"
                    idea_data["rejected_at"] = datetime.datetime.now().isoformat()
                    # 却下フォルダへ移動（再発掘防止）
                    rejected_file = PIPELINE_REJECTED / f"{idea_id}.json"
                    with open(rejected_file, "w", encoding="utf-8") as f:
                        json.dump(idea_data, f, ensure_ascii=False, indent=2)
                    target_file.unlink()

                    # 永続レジストリにも即時記録（再起案・再出現を恒久遮断）
                    record_to_history(idea_id, idea_data.get("title", ""), idea_data.get("source_url", ""))
                except Exception as e:
                    print(f"[Reject Error] {e}", file=sys.stderr)
                    target_file.unlink(missing_ok=True)
                
                # カンバンも更新
                kanban_mgr = Path.home() / ".hermes" / "kanban" / "kanban_manager.py"
                if kanban_mgr.exists():
                    subprocess.run([sys.executable, str(kanban_mgr), "update", "--id", idea_id, "--status", "done"], capture_output=True, check=False)

                self.send_json_response({"status": "success", "message": f"企画 [{idea_id}] を却下しアーカイブしました（二度と再出現しません）"})
            else:
                self.send_json_response({"status": "error", "message": "File not found"}, status=404)
        elif url.path == "/api/unpublish":
            slug = body.get("slug", "")
            filepath = body.get("path", "")
            res = self.unpublish_post(slug=slug, filepath=filepath)
            self.send_json_response(res)
        elif url.path == "/api/delete_post":
            slug = body.get("slug", "")
            filepath = body.get("path", "")
            title = body.get("title", "")
            res = self.delete_post_completely(slug=slug, filepath=filepath, title=title)
            self.send_json_response(res)
        elif url.path == "/api/save_file":
            filepath = body.get("path", "")
            content = body.get("content", "")
            p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR,), allowed_exts=self.ALLOWED_EDIT_EXTS)
            if not p:
                self.send_json_response({"status": "error", "message": "アクセス権限がありません"}, status=403)
                return
            try:
                with open(p, "w", encoding="utf-8") as f:
                    f.write(content)
                self.send_json_response({"status": "success", "message": "ファイルを保存しました", "size": p.stat().st_size})
            except Exception as e:
                self.send_json_response({"status": "error", "message": str(e)}, status=500)
        elif url.path == "/api/repurpose":
            filepath = body.get("path", "")
            p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".html", ".json"})
            if not p:
                self.send_json_response({"status": "error", "message": "対象パスが許可されていません"}, status=403)
                return
            repurpose_script = BASE_DIR / "02_production" / "repurpose_engine.py"
            if not repurpose_script.exists():
                self.send_json_response({"status": "error", "message": "repurpose_engine.py が見つかりません"}, status=500)
                return
            cmd = [sys.executable, str(repurpose_script), str(p)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success",
                "message": "ショート台本・Xポストへの展開が完了しました",
                "output": res.stdout,
                "outbox": self.get_outbox_files()
            })
        elif url.path == "/api/youtube_autopilot/run":
            runner = BASE_DIR / "02_production" / "youtube_slide_autopilot_runner.py"
            if not runner.exists():
                self.send_json_response({"status": "error", "error": "runner not found"}, status=404)
                return
            log_p = BASE_DIR / "logs" / "youtube_autopilot_manual.log"
            py_bin = "/home/miner/apps/venv/bin/python3"
            if not Path(py_bin).exists():
                py_bin = sys.executable
            subprocess.Popen(
                [py_bin, str(runner), "--count", "1"],
                stdout=open(log_p, "a", encoding="utf-8"),
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.send_json_response({"status": "ok", "message": "YouTube解説動画の生成を開始しました"})
            return
        elif url.path == "/api/publish_blog":
            filepath = body.get("path", "")
            p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".html", ".json"})
            if not p:
                self.send_json_response({"status": "error", "message": "対象パスが許可されていません"}, status=403)
                return
            cmd = [sys.executable, str(PROD_SCRIPT), "--publish-file", str(p)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success" if res.returncode == 0 else "error",
                "message": "ブログの自動更新・配備（およびはてなブログ自動送信）を完了しました",
                "output": res.stdout or res.stderr
            })
        elif url.path == "/api/generate_shorts":
            filepath = body.get("path", "")
            p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".html", ".json"})
            if not p:
                self.send_json_response({"status": "error", "message": "対象パスが許可されていません"}, status=403)
                return
            voice = body.get("voice", "pottle")
            script = BASE_DIR / "02_production" / "youtube_shorts_generator.py"
            cmd = [sys.executable, str(script), str(p), voice]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success",
                "message": f"YouTubeショート動画の自動レンダリングが完了しました (ボイス: {voice})",
                "output": res.stdout,
                "outbox": self.get_outbox_files()
            })
        elif url.path == "/api/generate_infographic":
            filepath = body.get("path", "")
            p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".html", ".json"})
            if not p:
                self.send_json_response({"status": "error", "message": "対象パスが許可されていません"}, status=403)
                return
            script = BASE_DIR / "02_production" / "infographic_generator.py"
            cmd = [sys.executable, str(script), str(p)]
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success",
                "message": "インフォグラフィック図解（1枚まとめSVG）の生成が完了しました",
                "output": res.stdout,
                "outbox": self.get_outbox_files()
            })
        elif url.path == "/api/upload_youtube":
            video_path = body.get("video_path", "")
            script_path = body.get("script_path", "")
            p_vid = self._resolve_safe_path(video_path, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".mp4", ".mov", ".webm"})
            if not p_vid:
                self.send_json_response({"status": "error", "message": "動画パスが許可されていません"}, status=403)
                return
            p_scr = None
            if script_path:
                p_scr = self._resolve_safe_path(script_path, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".txt", ".json"})
                if not p_scr:
                    self.send_json_response({"status": "error", "message": "台本パスが許可されていません"}, status=403)
                    return
            title = body.get("title", "")
            privacy = body.get("privacy", "public")

            bridge_script = BASE_DIR / "tools_bridge" / "bridge.py"
            # tools/upload_to_youtube.py を直接呼び出し
            cmd = [sys.executable, str(REPO_ROOT / "tools" / "upload_to_youtube.py"), str(p_vid), "--privacy", privacy]
            if p_scr:
                cmd.extend(["--script", str(p_scr)])
            if title:
                cmd.extend(["--title", title])
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success" if res.returncode == 0 else "error",
                "message": "YouTubeアップロード完了" if res.returncode == 0 else "アップロード失敗または要認証",
                "output": res.stdout or res.stderr
            })
        elif url.path == "/api/post_x_chrome":
            text = body.get("text", "")
            auto_submit = body.get("auto_submit", False)
            cmd = [sys.executable, str(REPO_ROOT / "tools" / "post_to_x.py"), "--text", text]
            if auto_submit:
                cmd.append("--auto-submit")
            res = subprocess.run(cmd, capture_output=True, text=True)
            self.send_json_response({
                "status": "success" if res.returncode == 0 else "error",
                "message": "X投稿を実行しました（Chrome操縦）",
                "output": res.stdout or res.stderr
            })
        elif url.path == "/api/kanban/update":
            res = self.update_kanban_status(body)
            self.send_json_response(res, status=200 if res.get("status") == "ok" else 400)
            return
        else:
            self.send_json_response({"status": "not_found"}, status=404)

    def get_system_status(self, dup: dict | None = None):
        pending_files = [f for f in PIPELINE_PENDING.glob("*.json")]
        # 03_working は 企画jsonだけでなく draft.md や swarm_latest_output.json も混在するため、
        # 「企画として制作中」だけを数える（従来は glob("*") で水増ししていた）
        working_ideas = [f for f in PIPELINE_WORKING.glob("*.json") if f.stem.startswith("idea_")]
        working_other = [f for f in PIPELINE_WORKING.glob("*") if f not in working_ideas]
        outbox_files = list(PIPELINE_OUTBOX.glob("*.md")) + list(PIPELINE_OUTBOX.glob("*.json"))
        published = 0
        draft = 0
        for f in outbox_files:
            try:
                head = f.read_text("utf-8", errors="replace")[:800]
            except Exception:  # noqa: BLE001
                continue
            if re.search(r"^status:\s*\"?(published|published_ready)", head, re.M):
                published += 1
            elif re.search(r"^status:\s*\"?draft", head, re.M):
                draft += 1
        stale = []
        now_ts = time.time()
        for f in working_ideas:
            age = (now_ts - f.stat().st_mtime) / 86400
            if age > 2:
                stale.append({"id": f.stem, "age_days": round(age, 1)})
        if dup is None:
            dup = reconcile_pipeline(dry_run=True, fast_if_cold=True)
        return {
            "pending_approval": len(pending_files),
            "working": len(working_ideas),
            "working_non_idea_files": len(working_other),
            "working_stale": stale,
            "outbox_ready": len(outbox_files),
            "outbox_published": published,
            "outbox_draft": draft,
            "rejected": len(list(PIPELINE_REJECTED.glob("*.json"))),
            "archived": len(list(PIPELINE_ARCHIVE.glob("*"))),
            "trash": len([f for f in PIPELINE_TRASH.glob("*") if not f.name.endswith(".reason.json")]) if PIPELINE_TRASH.exists() else 0,
            "duplicate_reappearing": len(dup["purged"]),
            "server_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "rev": HUD_REV,
            "root_dir": str(BASE_DIR),
        }

    def get_all_ideas(self):
        ideas = []
        cutoff_ts = time.time() - 48 * 3600
        with APPROVALS_LOCK:
            active_ids = {k: v.get("status") for k, v in ACTIVE_APPROVALS.items()}
        for f in sorted(PIPELINE_PENDING.glob("*.json"), key=os.path.getmtime, reverse=True):
            try:
                mtime = os.path.getmtime(f)
                with open(f, "r", encoding="utf-8") as fp:
                    data = json.load(fp)
                    iid = data.get("id")
                    if mtime < cutoff_ts and not (iid and iid in active_ids):
                        move_to_trash(f, reason="auto_expire_48h")
                        continue
                    if iid and iid in active_ids:
                        data["writing_status"] = active_ids[iid]
                    ideas.append(data)
            except Exception:
                continue
        return ideas

    def get_outbox_files(self):
        files = []
        target_files = list(PIPELINE_OUTBOX.glob("*.json")) + list(PIPELINE_OUTBOX.glob("*.md"))
        for f in sorted(target_files, key=os.path.getmtime, reverse=True):
            meta = {
                "name": f.name,
                "path": str(f),
                "size": f.stat().st_size,
                "updated_at": os.path.getmtime(f),
                "title": f.stem,
                "slug": f.stem,
                "site_id": "smartailife",
                "status": "published",
                "date": ""
            }
            try:
                with open(f, "r", encoding="utf-8") as fp:
                    content = fp.read()
                    if content.startswith("---"):
                        parts = content.split("---", 2)
                        if len(parts) >= 3:
                            fm = parts[1]
                            for line in fm.splitlines():
                                line = line.strip()
                                if line.startswith("title:"):
                                    meta["title"] = line.split("title:", 1)[1].strip().strip('"\'')
                                elif line.startswith("slug:"):
                                    meta["slug"] = line.split("slug:", 1)[1].strip().strip('"\'')
                                elif line.startswith("site_id:"):
                                    meta["site_id"] = line.split("site_id:", 1)[1].strip().strip('"\'')
                                elif line.startswith("status:"):
                                    meta["status"] = line.split("status:", 1)[1].strip().strip('"\'')
                                elif line.startswith("date:"):
                                    meta["date"] = line.split("date:", 1)[1].strip().strip('"\'')
            except Exception:
                pass
            files.append(meta)
        return files

    def unpublish_post(self, slug: str, filepath: str) -> dict:
        """記事を不許可・非公開（下書き化）にする"""
        ctx = self._verified_ssl_ctx()
        p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".html"}) if filepath else None
        
        # 1. ローカルMarkdownのステータス更新
        if p and p.exists():
            try:
                content = p.read_text("utf-8")
                if "status: \"published\"" in content:
                    content = content.replace("status: \"published\"", "status: \"draft\"")
                elif "status: published" in content:
                    content = content.replace("status: published", "status: draft")
                p.write_text(content, encoding="utf-8")
            except Exception as e:
                print(f"[Unpublish Local File Error] {e}", file=sys.stderr)

        # 2. EmDash CMS API へのステータス変更リクエスト
        if slug:
            clean_slug = slug.replace("post_", "")
            url = f"{EMDASH_API}/{clean_slug}"
            payload = {"status": "draft"}
            headers = {"Content-Type": "application/json", "User-Agent": "Antigravity-Dashboard/2.0"}
            _tok = self._ops_token()
            if _tok:
                headers["Authorization"] = f"Bearer {_tok}"
            req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
                    res_body = json.loads(r.read().decode("utf-8"))
                    return {
                        "status": "success",
                        "message": f"記事 [{slug}] を非公開（下書き）に変更しました",
                        "emdash": res_body,
                        "outbox": self.get_outbox_files()
                    }
            except Exception as e:
                print(f"[EmDash Unpublish Warning] {e}", file=sys.stderr)
        
        return {
            "status": "success",
            "message": f"記事 [{slug}] をローカルで下書きに戻しました",
            "outbox": self.get_outbox_files()
        }

    def delete_post_completely(self, slug: str, filepath: str, title: str = "") -> dict:
        """記事を削除する。実体はゴミ箱へ移動（復元可能）し、再起案防止レジストリへ記録する。"""
        ctx = self._verified_ssl_ctx()
        p = self._resolve_safe_path(filepath, allowed_roots=(BASE_DIR, REPO_ROOT), allowed_exts={".md", ".html"}) if filepath else None
        PIPELINE_REJECTED.mkdir(parents=True, exist_ok=True)

        extracted_title = title
        trash_name = ""
        if p and p.exists():
            try:
                content = p.read_text("utf-8")
                for line in content.splitlines():
                    if line.startswith("title:"):
                        extracted_title = line.split("title:", 1)[1].strip().strip('"\'')
                        break
            except Exception as e:
                print(f"[Delete Read Error] {e}", file=sys.stderr)
            trash_name = move_to_trash(p, reason="delete_post", keep_name=p.name)

        # 永久再起案防止アーカイブへ保存
        record_id = slug or f"deleted_{int(datetime.datetime.now().timestamp())}"
        reject_record = {
            "id": record_id,
            "slug": slug,
            "title": extracted_title or slug,
            "status": "deleted_by_owner",
            "deleted_at": now_iso(),
            "trash_name": trash_name,
        }
        rej_file = PIPELINE_REJECTED / f"{record_id}.json"
        try:
            with open(rej_file, "w", encoding="utf-8") as rf:
                json.dump(reject_record, rf, ensure_ascii=False, indent=2)
            # 永続レジストリにも即時記録
            record_to_history(record_id, extracted_title or slug, "")
        except Exception:
            pass
        audit("delete_post", slug or record_id, f"{extracted_title[:60]} -> trash/{trash_name}")

        # EmDash CMS API への DELETE リクエスト
        emdash_ok = False
        emdash_error = ""
        if slug:
            clean_slug = slug.replace("post_", "")
            url = f"{EMDASH_API}/{clean_slug}"
            _del_headers = {"User-Agent": "Antigravity-Dashboard/2.0"}
            _tok = self._ops_token()
            if _tok:
                _del_headers["Authorization"] = f"Bearer {_tok}"
            req = urllib.request.Request(url, headers=_del_headers, method="DELETE")
            try:
                with urllib.request.urlopen(req, context=ctx, timeout=15) as r:
                    res_body = json.loads(r.read().decode("utf-8"))
                    emdash_ok = True
                    return {
                        "status": "success",
                        "message": f"記事 [{slug}] を公開面から削除し、ローカル実体はゴミ箱へ移動・再起案防止アーカイブに記録しました",
                        "emdash": res_body,
                        "emdash_ok": True,
                        "trash_name": trash_name,
                        "outbox": self.get_outbox_files()
                    }
            except Exception as e:
                emdash_error = str(e)
                print(f"[EmDash Delete Warning] {e}", file=sys.stderr)

        # 公開面側の削除が失敗した場合は「ローカルだけ消えた」状態になるので正直に返す
        return {
            "status": "success",
            "message": (f"記事 [{slug}] のローカル実体をゴミ箱へ移動しました（公開面 EmDash の削除は失敗: {emdash_error[:90]}）"
                        if slug and emdash_error else
                        f"記事 [{slug or extracted_title}] をゴミ箱へ移動し、再起案防止アーカイブに記録しました"),
            "emdash_ok": emdash_ok,
            "emdash_error": emdash_error,
            "trash_name": trash_name,
            "outbox": self.get_outbox_files()
        }

    def get_trash_items(self) -> list:
        items = []
        if not PIPELINE_TRASH.exists():
            return items
        for mf in sorted(PIPELINE_TRASH.glob("*.reason.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                meta = json.loads(mf.read_text("utf-8"))
            except Exception:  # noqa: BLE001
                continue
            real = PIPELINE_TRASH / meta.get("trash_name", "")
            title, snippet = "", ""
            if real.exists():
                txt = real.read_text("utf-8", errors="replace")
                if real.suffix == ".json":
                    try:
                        d = json.loads(txt)
                        title = d.get("title", "")
                        snippet = (d.get("summary") or "")[:220]
                    except Exception:  # noqa: BLE001
                        pass
                else:
                    m = re.search(r'^title:\s*"?([^"\n]+)', txt, re.M)
                    title = m.group(1) if m else real.stem
                    body_txt = txt.split("---", 2)[-1] if txt.startswith("---") else txt
                    snippet = re.sub(r"[#*>\n]+", " ", body_txt).strip()[:220]
            items.append({
                "trash_name": meta.get("trash_name"),
                "original": meta.get("original"),
                "original_dir": Path(meta.get("original_dir", "")).name,
                "reason": meta.get("reason"),
                "trashed_at": meta.get("trashed_at"),
                "title": title,
                "snippet": snippet,
                "kind": "記事" if real.suffix == ".md" else "企画",
            })
        return items

    def get_hud_state(self) -> dict:
        """HUD が 1 回の取得で描画できる状態のまとめ（往復回数を減らす）。"""
        with APPROVALS_LOCK:
            approvals = dict(ACTIVE_APPROVALS)
        now_ts = time.time()
        ideas = self.get_all_ideas()
        for it in ideas:
            iid = it.get("id")
            mod = (PIPELINE_PENDING / f"{iid}.json") if iid else None
            if mod and mod.exists():
                it["age_days"] = round((now_ts - mod.stat().st_mtime) / 86400, 1)
        dup = reconcile_pipeline(dry_run=True, fast_if_cold=True)
        trash = self.get_trash_items()
        working_items = []
        now_ts2 = time.time()
        for f in sorted(PIPELINE_WORKING.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            if not f.stem.startswith("idea_"):
                continue
            meta = _item_meta(f)
            if not meta:
                continue
            meta["age_days"] = round((now_ts2 - f.stat().st_mtime) / 86400, 1)
            meta["writing_status"] = approvals.get(meta["id"], {}).get("status", "unknown")
            meta["error"] = approvals.get(meta["id"], {}).get("error", "")
            meta["path"] = str(f)
            working_items.append(meta)
        boundary_ok = None
        try:
            boundary_ok = self._public_boundary_report(non_blocking=True).get("ok")
        except Exception:  # noqa: BLE001
            boundary_ok = None
        return {
            "status": "ok",
            "rev": HUD_REV,
            "server_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "counts": self.get_system_status(dup=dup),
            "ideas": ideas,
            "working": working_items,
            "outbox": self.get_outbox_files(),
            "approvals": approvals,
            "trash_count": len(trash),
            "duplicates": {"pending": len([p for p in dup["purged"] if p["stage"] == "pending"]),
                            "working": len([p for p in dup["purged"] if p["stage"] == "working"]),
                            "items": dup["purged"][:40]},
            "boundary_ok": boundary_ok,
        }

    def get_office_live(self) -> dict:
        """2Dドット絵オフィスダッシュボード向けのリアルタイム役職・タスク状態を集約する。"""
        import sqlite3

        def _recent_files(folder: Path, limit: int = 5) -> tuple:
            if not folder.exists():
                return 0, []
            files = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")]
            files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            names = [p.stem[:42] for p in files[:limit]]
            return len(files), names

        n_ideas, idea_names = _recent_files(PIPELINE_IDEAS)
        n_pending, pending_names = _recent_files(PIPELINE_PENDING)
        n_working, working_names = _recent_files(PIPELINE_WORKING)
        n_outbox, outbox_names = _recent_files(PIPELINE_OUTBOX)

        harness_ver = "v1.0.0"
        harness_file = BASE_DIR / "harness_evolver" / "harnesses" / "production_harness.json"
        if harness_file.exists():
            try:
                harness_ver = json.loads(harness_file.read_text("utf-8")).get("version", harness_ver)
            except Exception:  # noqa: BLE001
                pass

        pending_proposals = []
        prop_file = BASE_DIR / "harness_evolver" / "pending_proposals.json"
        if prop_file.exists():
            try:
                props = json.loads(prop_file.read_text("utf-8"))
                pending_proposals = [p for p in props if p.get("status") == "pending_approval"]
            except Exception:  # noqa: BLE001
                pass

        kanban_active = []
        kanban_candidates = [
            Path.home() / ".hermes" / "kanban" / "kanban.db",
            BASE_DIR / "tools_bridge" / "kanban.db",
        ]
        kanban_db = next((p for p in kanban_candidates if p.exists()), None)
        if kanban_db:
            try:
                conn = sqlite3.connect(str(kanban_db), timeout=2.0)
                cur = conn.execute(
                    "SELECT id, title, status, priority FROM tasks WHERE status IN ('in_progress', 'todo') "
                    "ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END, updated_at DESC LIMIT 8"
                )
                kanban_active = [
                    {"id": r[0], "title": r[1], "status": r[2], "priority": r[3]}
                    for r in cur.fetchall()
                ]
                conn.close()
            except Exception:  # noqa: BLE001
                pass

        strata_online = False
        strata_model = "Inkling-2-Mini-SQv2-20-CHiPS"
        tel_file = BASE_DIR / "dashboard" / "cluster_telemetry_live.json"
        if tel_file.exists():
            try:
                tel = json.loads(tel_file.read_text("utf-8"))
                nodes = tel.get("nodes") or tel.get("cluster") or {}
                if isinstance(nodes, dict):
                    s = nodes.get("strata") or nodes.get("z790-al") or {}
                    strata_online = bool(s.get("online", True))
                    strata_model = s.get("model", strata_model)
            except Exception:  # noqa: BLE001
                pass

        with APPROVALS_LOCK:
            approvals = dict(ACTIVE_APPROVALS)
        active_writing = [
            {"id": k, "status": v.get("status"), "title": v.get("title", k)}
            for k, v in approvals.items()
            if v.get("status") in ("running", "queued", "generating")
        ]

        recent_events = []
        if AUDIT_LOG_FILE.exists():
            try:
                raw_audit = json.loads(AUDIT_LOG_FILE.read_text("utf-8"))
                for ev in raw_audit[-8:][::-1]:
                    recent_events.append({
                        "time": str(ev.get("ts") or ev.get("time") or "")[-8:],
                        "msg": f"{ev.get('action', 'event')}: {ev.get('target', ev.get('id', ''))}"[:60],
                    })
            except Exception:  # noqa: BLE001
                pass

        def _recent_activity(folder: Path, max_age_sec: int = 90) -> bool:
            if not folder.exists():
                return False
            now_ts = time.time()
            for p in folder.iterdir():
                if p.is_file() and not p.name.startswith("."):
                    try:
                        if now_ts - p.stat().st_mtime <= max_age_sec:
                            return True
                    except OSError:
                        pass
            return False

        cmdlines = []
        proc_dir = Path("/proc")
        if proc_dir.exists():
            for entry in proc_dir.iterdir():
                if entry.name.isdigit():
                    try:
                        raw = (entry / "cmdline").read_bytes()
                        if raw:
                            cmdlines.append(raw.replace(b"\x00", b" ").decode("utf-8", errors="ignore"))
                    except OSError:
                        pass
        else:
            try:
                ps_out = subprocess.run(["ps", "-eo", "command"], capture_output=True, text=True, timeout=2)
                cmdlines = ps_out.stdout.splitlines()
            except Exception:  # noqa: BLE001
                pass

        all_cmds = "\n".join(cmdlines)
        scout_running = IS_PIPELINE_TICKING or ("content_scout" in all_cmds) or _recent_activity(PIPELINE_IDEAS, 90)
        producer_running = (
            bool(active_writing)
            or IS_PUBLISHING
            or IS_PIPELINE_TICKING
            or any(k in all_cmds for k in ("article_generator.py", "auto_approve_target_divisions.py", "auto_division_publisher.py", "strata_emdash_publisher.py"))
            or _recent_activity(PIPELINE_WORKING, 90)
        )
        reviewer_running = (
            any(k in all_cmds for k in ("article_package_builder.py", "youtube_shorts_generator.py", "shorts_generator/generator.py", "upload_to_youtube.py", "review_ops"))
            or _recent_activity(PIPELINE_OUTBOX, 90)
        )
        evolver_running = IS_EVOLVER_RUNNING or ("harness_evolver" in all_cmds) or ("evolver.py" in all_cmds)
        director_running = IS_PIPELINE_TICKING or IS_PUBLISHING or bool(active_writing) or ("autonomous_pipeline_tick.py" in all_cmds)

        def _room_timing(is_running: bool, started_iso: str = "", folder: Path | None = None, est_minutes: int = 10):
            if not is_running:
                return "--:--", "--:--", None
            now_dt = datetime.datetime.now()
            start_dt = None
            if started_iso:
                try:
                    start_dt = datetime.datetime.fromisoformat(str(started_iso).replace("Z", "+00:00"))
                    if start_dt.tzinfo is not None:
                        start_dt = start_dt.astimezone().replace(tzinfo=None)
                except Exception:
                    start_dt = None
            if start_dt is None and folder is not None and folder.exists():
                latest_ts = 0.0
                for p in folder.iterdir():
                    if p.is_file() and not p.name.startswith("."):
                        try:
                            latest_ts = max(latest_ts, p.stat().st_mtime)
                        except OSError:
                            pass
                if latest_ts > 0:
                    start_dt = datetime.datetime.fromtimestamp(latest_ts)
            if start_dt is None:
                start_dt = now_dt
            eta_dt = start_dt + datetime.timedelta(minutes=est_minutes)
            if eta_dt < now_dt:
                eta_dt = now_dt + datetime.timedelta(minutes=2)
            elapsed_s = max(0.0, (now_dt - start_dt).total_seconds())
            pct = min(95, max(12, int((elapsed_s / max(60, est_minutes * 60)) * 88) + 10))
            return start_dt.strftime("%H:%M"), eta_dt.strftime("%H:%M"), pct

        # === 実稼働シグナル同期 (scout_cards / Outbox審査 / パイプライン状態 / クラスタ稼働) ===
        try:
            _bot_dir = Path.home() / ".hermes" / "scripts" / "ai_company_bot"
            _now_s = time.time()
            _sc_dir = _bot_dir / "scout_cards"
            if _sc_dir.exists() and any((_now_s - p.stat().st_mtime) < 7200 for p in _sc_dir.glob("*.md")):
                scout_running = True
            if n_ideas > 0 or n_pending > 0:
                scout_running = True
            _ps_file = _bot_dir / "pipeline_state.json"
            if n_outbox > 0 or (_ps_file.exists() and (_now_s - _ps_file.stat().st_mtime) < 3600):
                reviewer_running = True
            if any(n.get("online") for n in llms_live) and (n_working > 0 or n_outbox > 0):
                evolver_running = True
        except Exception:
            pass
        scout_start, scout_eta, scout_pct = _room_timing(scout_running, folder=PIPELINE_IDEAS, est_minutes=3)
        prod_start, prod_eta, prod_pct = _room_timing(
            producer_running,
            started_iso=active_writing[0].get("started_at", "") if active_writing else "",
            folder=PIPELINE_WORKING,
            est_minutes=25,
        )
        rev_start, rev_eta, rev_pct = _room_timing(reviewer_running, folder=PIPELINE_OUTBOX, est_minutes=5)
        evo_start, evo_eta, evo_pct = _room_timing(evolver_running, est_minutes=10)
        in_progress_kanban = [t for t in kanban_active if t.get("status") == "in_progress"]
        strat_start, strat_eta, strat_pct = _room_timing(
            bool(in_progress_kanban),
            started_iso=in_progress_kanban[0].get("updated_at", "") if in_progress_kanban else "",
            est_minutes=15,
        )
        dir_start, dir_eta, dir_pct = _room_timing(
            director_running,
            started_iso=active_writing[0].get("started_at", "") if active_writing else "",
            folder=PIPELINE_PENDING,
            est_minutes=25,
        )

        _yt_state = {}
        _yt_uploads = []
        try:
            _rem_out = REPO_ROOT / "output" / "remotion"
            _ysf = _rem_out / "youtube_autopilot_state.json"
            _ylf = _rem_out / "daily_youtube_ledger.json"
            if _ysf.exists():
                _yt_state = json.loads(_ysf.read_text("utf-8"))
            if _ylf.exists():
                _yt_uploads = json.loads(_ylf.read_text("utf-8")).get("uploads") or []
        except Exception:
            pass
        _yt_running_flag = bool(_yt_state.get("running")) or any(
            k in all_cmds for k in ("article_to_video_pipeline.py", "youtube_shorts_generator.py", "remotion")
        )
        _yt_stage = str(_yt_state.get("stage") or "idle")
        _yt_pct = int(_yt_state.get("progress_pct") or 0)
        _yt_title = str(_yt_state.get("current_title") or "")
        _yt_started = str(_yt_state.get("started_at") or "")
        _yt_cands_raw = _yt_state.get("candidates") or []
        _yt_cands = [str(c.get("title") or c.get("slug") or "")[:36] for c in _yt_cands_raw[:4]]
        _vw_running = (_yt_running_flag and _yt_stage in ("script", "deck", "llm", "selecting", "queued", "preparing")) or (
            "article_to_video_pipeline.py" in all_cmds and "remotion" not in all_cmds and _yt_stage not in ("tts", "voice", "audio", "render", "remotion", "upload")
        )
        _vp_running = (_yt_running_flag and _yt_stage in ("tts", "voice", "audio", "render", "remotion", "upload")) or any(
            k in all_cmds for k in ("remotion", "youtube_shorts_generator.py")
        )
        vw_start, vw_eta, vw_pct_est = _room_timing(_vw_running, started_iso=_yt_started, est_minutes=5)
        vp_start, vp_eta, vp_pct_est = _room_timing(_vp_running, started_iso=_yt_started, est_minutes=10)
        _sns_running = any(
            k in all_cmds for k in ("upload_to_youtube.py", "post_to_x", "x_post", "sns_publish", "auto_division_publisher.py")
        ) or _recent_activity(PIPELINE_OUTBOX, 90)
        sns_start, sns_eta, sns_pct = _room_timing(_sns_running, folder=PIPELINE_OUTBOX, est_minutes=5)

        agents = [
            {
                "id": "scout",
                "name": "ぽかあめスカウト",
                "sprite": "ginger_candy",
                "role": "01_content_scout",
                "zone": "scout_room",
                "target_zone": "approval_gate",
                "status": "working" if scout_running else "idle",
                "is_running": scout_running,
                "current_task": idea_names[0] if idea_names else "トレンド待機中",
                "held_tasks": idea_names,
                "queue_count": n_ideas,
                "workflow_steps": ["1. 8ラボ市場スキャン", "2. 企画Markdown起案", "3. 承認ゲートへ提出"],
                "active_step": 2 if n_pending > 0 else (1 if (scout_running or n_ideas > 0) else 0),
                "progress": scout_pct if scout_pct is not None else (100 if n_ideas > 0 else 0),
                "started_at": scout_start,
                "eta_at": scout_eta,
            },
            {
                "id": "producer",
                "name": "ソラヤライター",
                "sprite": "solar_house",
                "role": "02_production",
                "zone": "prod_studio",
                "target_zone": "review_ops",
                "status": "working" if producer_running else "idle",
                "is_running": producer_running,
                "current_task": (
                    active_writing[0]["title"]
                    if active_writing
                    else (f"執筆・自動生成稼働中（仕掛 {n_working}件）" if producer_running else (f"待機中（仕掛ストック {n_working}件）" if n_working > 0 else "承認済み案件を待機中"))
                ),
                "held_tasks": working_names,
                "queue_count": n_working,
                "workflow_steps": ["1. 最適LLMゼロ課金執筆", "2. SSOT数値・図解組込", "3. yomiyasu推敲提出"],
                "active_step": 1 if producer_running else 0,
                "progress": prod_pct if prod_pct is not None else 0,
                "started_at": prod_start,
                "eta_at": prod_eta,
            },
            {
                "id": "video_writer",
                "name": "もこ動画台本ライター",
                "sprite": "moko",
                "role": "02_video_script",
                "zone": "prod_studio",
                "target_zone": "review_ops",
                "status": "working" if _vw_running else ("error" if (not _yt_running_flag and _yt_stage == "error") else "idle"),
                "is_running": _vw_running,
                "current_task": (
                    _yt_title[:38] if (_vw_running and _yt_title)
                    else ("前回パイプライン停止中 (error)" if (not _yt_running_flag and _yt_stage == "error")
                    else (f"待機中（候補 {len(_yt_cands_raw)}件）" if _yt_cands_raw else "動画台本待機中"))
                ),
                "held_tasks": _yt_cands or ["候補スキャン待機中"],
                "queue_count": len(_yt_cands_raw),
                "workflow_steps": ["1. 優良記事選定", "2. 16:9スライド構成", "3. 掛け合い台本化"],
                "active_step": 1 if _vw_running else 0,
                "progress": (_yt_pct or vw_pct_est or 20) if _vw_running else 0,
                "started_at": vw_start,
                "eta_at": vw_eta,
            },
            {
                "id": "video_producer",
                "name": "げんさん映像・音声技師",
                "sprite": "gen_san",
                "role": "02_video_render",
                "zone": "prod_studio",
                "target_zone": "review_ops",
                "status": "working" if _vp_running else ("error" if (not _yt_running_flag and _yt_stage == "error") else "idle"),
                "is_running": _vp_running,
                "current_task": (
                    f"[{_yt_stage}] {_yt_title[:30]}" if (_vp_running and _yt_title)
                    else ("Remotion/音声停止中 (error)" if (not _yt_running_flag and _yt_stage == "error")
                    else "音声合成・Remotion待機中")
                ),
                "held_tasks": (
                    [_yt_title[:36]] if (_vp_running and _yt_title)
                    else ([f"最新公開: {str(_yt_uploads[-1].get('title') or _yt_uploads[-1].get('slug') or '')[:30]}"] if _yt_uploads else ["音声・Remotion待機中"])
                ),
                "queue_count": 1 if _vp_running else 0,
                "workflow_steps": ["1. VOICEVOX/Qwen3音声合成", "2. Remotion動画描画", "3. YouTube出力準備"],
                "active_step": 1 if _vp_running else 0,
                "progress": (_yt_pct or vp_pct_est or 30) if _vp_running else 0,
                "started_at": vp_start,
                "eta_at": vp_eta,
            },
            {
                "id": "sns_publisher",
                "name": "くろこ配信ディレクター",
                "sprite": "pottle",
                "role": "03_sns_publish",
                "zone": "review_ops",
                "target_zone": "approval_gate",
                "status": "working" if _sns_running else ("queued" if n_outbox > 0 else "idle"),
                "is_running": _sns_running,
                "current_task": (
                    f"配信処理中 ({outbox_names[0][:28]})" if (_sns_running and outbox_names)
                    else (f"配信待機中 (Outbox {n_outbox}件)" if n_outbox > 0 else "配信待機中")
                ),
                "held_tasks": outbox_names or ["配信キュー空"],
                "queue_count": n_outbox,
                "workflow_steps": ["1. HTTP 200到達検証", "2. X日英投稿作成", "3. YouTube/X公開"],
                "active_step": 1 if _sns_running else (2 if n_outbox > 0 else 0),
                "progress": sns_pct if sns_pct is not None else 0,
                "started_at": sns_start,
                "eta_at": sns_eta,
            },
            {
                "id": "reviewer",
                "name": "シャチフク先輩",
                "sprite": "shachifuku",
                "role": "03_review_ops / まなびラボ",
                "zone": "review_ops",
                "target_zone": "approval_gate",
                "status": "working" if reviewer_running else "idle",
                "is_running": reviewer_running,
                "current_task": outbox_names[0] if outbox_names else "品質監査スタンバイ",
                "held_tasks": outbox_names,
                "queue_count": n_outbox,
                "workflow_steps": ["1. yomiyasuLint検査", "2. SEO・SSOT整合確認", "3. Outbox公開準備"],
                "active_step": 1 if reviewer_running else (2 if n_outbox > 0 else 0),
                "progress": rev_pct if rev_pct is not None else (100 if n_outbox > 0 else 0),
                "started_at": rev_start,
                "eta_at": rev_eta,
            },
            {
                "id": "evolver",
                "name": "ようかん進化技師",
                "sprite": "yokan",
                "role": "harness_evolver",
                "zone": "evolver_lab",
                "target_zone": "approval_gate",
                "status": "working" if evolver_running else ("waiting_approval" if pending_proposals else "idle"),
                "is_running": evolver_running,
                "current_task": (
                    f"ベンチマーク評価実行中 ({harness_ver})"
                    if evolver_running
                    else (f"承認待ち変異: {pending_proposals[0]['version_id']}" if pending_proposals else f"待機中（現行 {harness_ver}）")
                ),
                "held_tasks": [p["version_id"] for p in pending_proposals] or [f"Dev 12件 / Holdout 8件 ({harness_ver})"],
                "queue_count": len(pending_proposals),
                "workflow_steps": ["1. ローカルLLM失敗分析", "2. 8変異案生成＆評価", "3. Holdout検証＆承認申請"],
                "active_step": 1 if evolver_running else (2 if pending_proposals else 0),
                "progress": evo_pct if evo_pct is not None else (100 if pending_proposals else 0),
                "started_at": evo_start,
                "eta_at": evo_eta,
            },
            {
                "id": "strategist",
                "name": "カピバラ参謀",
                "sprite": "capybara",
                "role": "00_strategy_ops",
                "zone": "strategy_room",
                "target_zone": "scout_room",
                "status": "working" if in_progress_kanban else "idle",
                "is_running": bool(in_progress_kanban),
                "current_task": in_progress_kanban[0]["title"] if in_progress_kanban else (kanban_active[0]["title"] if kanban_active else "GA4週次分析待機"),
                "held_tasks": [f"[{t['status']}] {t['title']}" for t in kanban_active[:4]],
                "queue_count": len(kanban_active),
                "workflow_steps": ["1. GA4・PVデータ収集", "2. カンバン優先度調整", "3. スカウト方針指示"],
                "active_step": 1 if in_progress_kanban else 0,
                "progress": strat_pct if strat_pct is not None else 0,
                "started_at": strat_start,
                "eta_at": strat_eta,
            },
            {
                "id": "director",
                "name": "ぽトル社長",
                "sprite": "pottle",
                "role": "Antigravity / 統括司令",
                "zone": "approval_gate",
                "target_zone": "prod_studio",
                "status": "working" if director_running else "idle",
                "is_running": director_running,
                "current_task": f"承認待ち {n_pending}件 / 実行中 {len(active_writing)}件",
                "held_tasks": pending_names or ["全8ラボ 待機監視中"],
                "queue_count": n_pending,
                "workflow_steps": ["1. 全体ボトルネック検知", "2. LLM/Laya最適配分", "3. 自動＆オーナー承認連携"],
                "active_step": 1 if director_running else (2 if n_pending > 0 else 0),
                "progress": dir_pct if dir_pct is not None else 0,
                "started_at": dir_start,
                "eta_at": dir_eta,
            },
        ]

        division_defs = [
            ("smartailife", "くらしAIラボ", "🤖", "ぽトル", "pottle", False),
            ("aichi-high", "まなびラボ", "🦉", "シャチフク先輩", "shachifuku", True),
            ("toyotahome", "すまいラボ", "🏠", "ソラヤくん", "solar_house", False),
            ("wakwak-money", "お金のラボ", "🍡", "ようかん先生", "yokan", False),
            ("nanbyo", "難病とからだ", "🍬", "ぽかあめちゃん", "ginger_candy", False),
            ("ai-hems", "でんきラボ", "🏠", "ソラヤくん", "solar_house", False),
            ("motor-paper", "モータ研究", "🍡", "ようかん先生", "yokan", True),
            ("hobby-labs", "ホビー検証", "🍬", "ぽかあめちゃん", "ginger_candy", True),
        ]

        def _div_stage_files(folder: Path, div_id: str) -> list:
            if not folder.exists():
                return []
            matched = []
            for p in folder.iterdir():
                if not p.is_file() or p.name.startswith("."):
                    continue
                if div_id in p.name.lower():
                    matched.append(p)
            matched.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return matched

        divisions_live = []
        div_harness_dir = BASE_DIR / "harness_evolver" / "harnesses" / "divisions"
        for div_id, div_name, div_icon, mascot_name, sprite_id, auto_approve in division_defs:
            d_ideas = _div_stage_files(PIPELINE_IDEAS, div_id)
            d_pending = _div_stage_files(PIPELINE_PENDING, div_id)
            d_working = _div_stage_files(PIPELINE_WORKING, div_id)
            d_outbox = _div_stage_files(PIPELINE_OUTBOX, div_id)
            d_ver = harness_ver
            d_hfile = div_harness_dir / f"{div_id}.json"
            if d_hfile.exists():
                try:
                    d_ver = json.loads(d_hfile.read_text("utf-8")).get("version", d_ver)
                except Exception:  # noqa: BLE001
                    pass
            d_props = [p for p in pending_proposals if p.get("division") == div_id]
            latest_item = (d_working or d_pending or d_ideas or d_outbox)
            divisions_live.append({
                "id": div_id,
                "name": div_name,
                "icon": div_icon,
                "mascot": mascot_name,
                "sprite": sprite_id,
                "auto_approve": auto_approve,
                "ideas": len(d_ideas),
                "pending": len(d_pending),
                "working": len(d_working),
                "outbox": len(d_outbox),
                "harness_version": d_ver,
                "pending_proposals": len(d_props),
                "latest_task": latest_item[0].stem[:42] if latest_item else "待機中",
            })

        # --- リアルタイム LLM 稼働モニター（10秒TTLキャッシュ）---
        win_policy = workload_policy.get_z790_runtime_policy()
        now_epoch = time.time()
        if now_epoch - LLM_PROBE_CACHE["ts"] > 10.0:
            def _probe_llama_node(urls: list[str], fallback_model: str, timeout: float = 1.0, api_key: str | None = None) -> tuple:
                online, model_name, busy = False, fallback_model, False
                headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
                for base_url in urls:
                    try:
                        req = urllib.request.Request(f"{base_url}/v1/models", method="GET", headers=headers)
                        with urllib.request.urlopen(req, timeout=timeout) as r:
                            if r.status == 200:
                                online = True
                                payload = json.loads(r.read().decode("utf-8", errors="replace"))
                                data_list = payload.get("data") or payload.get("models") or []
                                if data_list and isinstance(data_list[0], dict):
                                    mid = str(data_list[0].get("id") or data_list[0].get("model") or fallback_model)
                                    model_name = Path(mid).stem
                        if online:
                            try:
                                sreq = urllib.request.Request(f"{base_url}/slots", method="GET")
                                with urllib.request.urlopen(sreq, timeout=0.6) as sr:
                                    if sr.status == 200:
                                        slots = json.loads(sr.read().decode("utf-8", errors="replace"))
                                        if isinstance(slots, list) and slots:
                                            busy = any(bool(s.get("is_processing")) for s in slots)
                            except Exception:  # noqa: BLE001
                                pass
                            break
                    except Exception:  # noqa: BLE001
                        continue
                return online, model_name, busy

            def _probe_ollama_node(urls: list[str], fallback_model: str, timeout: float = 1.0) -> tuple:
                for base_url in urls:
                    try:
                        req = urllib.request.Request(f"{base_url}/api/tags", method="GET")
                        with urllib.request.urlopen(req, timeout=timeout) as r:
                            if r.status == 200:
                                payload = json.loads(r.read().decode("utf-8", errors="replace"))
                                models = [m.get("name") or m.get("model") for m in (payload.get("models") or [])]
                                models = [m for m in models if m]
                                model_name = fallback_model if fallback_model in models else (models[0] if models else fallback_model)
                                return True, model_name, False
                    except Exception:  # noqa: BLE001
                        continue
                return False, fallback_model, False

            from concurrent.futures import ThreadPoolExecutor  # noqa: E402
            import mlx_quiet_cluster  # noqa: E402

            def _probe_mac_all() -> dict:
                try:
                    return mlx_quiet_cluster.get_cluster_status(include_comfyui=False, timeout=0.45)
                except Exception:  # noqa: BLE001
                    return {"mac_nodes": {}, "exo": {}, "distributed": {}, "local_mlx": {}}

            def _probe_comfy_fast() -> dict:
                now_c = time.time()
                if COMFYUI_STATUS_CACHE["data"] is None or (now_c - COMFYUI_STATUS_CACHE["ts"]) > 30.0:
                    try:
                        COMFYUI_STATUS_CACHE["data"] = comfyui_client.get_status(auto_tunnel=False)
                        COMFYUI_STATUS_CACHE["ts"] = now_c
                    except Exception:  # noqa: BLE001
                        COMFYUI_STATUS_CACHE["data"] = {"online": False}
                return COMFYUI_STATUS_CACHE["data"] or {"online": False}

            with ThreadPoolExecutor(max_workers=6) as ex:
                fy = ex.submit(_probe_llama_node, ["http://127.0.0.1:47832", "http://100.86.91.70:47832"], "qwen3.8-27b", 1.0, "sk-local-z790al")
                fs = ex.submit(_probe_llama_node, ["http://127.0.0.1:18500", "http://100.86.91.70:18500"], "Inkling-2-Mini-SQv2-20-CHiPS", 1.0)
                fz = ex.submit(_probe_ollama_node, ["http://192.168.2.12:11434", "http://100.91.225.61:11434"], "qwen3:8b", 1.0)
                fb = ex.submit(_probe_llama_node, ["http://100.79.26.62:8080", "http://192.168.2.155:8080"], "Mistral-Nemo-Instruct-2407-Q4_K_M", 1.0)
                fm = ex.submit(_probe_mac_all)
                fc = ex.submit(_probe_comfy_fast)

                y_ok, y_model, y_busy = fy.result()
                s_ok, s_model, s_busy = fs.result()
                z_ok, z_model, z_busy = fz.result()
                b_ok, b_model, b_busy = fb.result()
                mac_info = fm.result()
                comfy_info = fc.result()

            mac_nodes = mac_info.get("mac_nodes") or {}
            m36 = mac_nodes.get("mlx_m3_36g") or {}
            m16 = mac_nodes.get("mlx_m3_16g") or {}
            m1 = mac_nodes.get("mac_m1_8g") or {}
            LLM_PROBE_CACHE["mac_cluster"] = mac_info
            LLM_PROBE_CACHE["comfyui"] = comfy_info
            try:
                import colab_omni_orchestrator  # noqa: E402
                LLM_PROBE_CACHE["cloud_compute"] = colab_omni_orchestrator.get_monthly_plan(probe_colab_live=False)
            except Exception:  # noqa: BLE001
                LLM_PROBE_CACHE["cloud_compute"] = {}

            gem_ok = False
            or_ok = bool(os.getenv("OPENROUTER_API_KEY") or (Path.home() / ".config" / "openrouter" / "api_key").exists())
            llm_cred_file = BASE_DIR / "config" / "credentials" / "llm.credentials.json"
            if llm_cred_file.exists():
                try:
                    lcred = json.loads(llm_cred_file.read_text("utf-8"))
                    gem_ok = bool(lcred.get("GEMINI_API_KEY") or lcred.get("GOOGLE_API_KEY"))
                    or_ok = or_ok or bool(lcred.get("OPENROUTER_API_KEY"))
                except Exception:  # noqa: BLE001
                    pass
            if not gem_ok:
                try:
                    sys.path.insert(0, str(BASE_DIR / "shared_scripts"))
                    import model_router  # noqa: E402
                    gem_ok = bool(model_router.get_gemini_key())
                except Exception:  # noqa: BLE001
                    pass
            LLM_PROBE_CACHE["nodes"] = [
                {"id": "yasakani", "name": "YASAKANI (4070TiS 16GB)", "model": y_model, "online": y_ok, "busy": y_busy,
                 "cost": "夜間静音保護" if win_policy.get("quiet_hours") else "0円/高速主力"},
                {"id": "strata", "name": "Strata (3060 12GB)", "model": s_model, "online": s_ok, "busy": s_busy,
                 "cost": "夜間静音保護" if win_policy.get("quiet_hours") else "0円/26.4B MoE+Vision"},
                {"id": "z790", "name": "Z790 (RTX 4060)", "model": z_model, "online": z_ok, "busy": z_busy,
                 "cost": "0円/夜間主力" if win_policy.get("quiet_hours") else "0円/3ノード並列"},
                {"id": "bc250", "name": "BC-250 (AMD 40CU)", "model": b_model, "online": b_ok, "busy": b_busy, "cost": "0円/並列・論理"},
                {"id": "mlx_m3_36g", "name": "Mac M3 Pro/Max (36GB)", "model": str(m36.get("model") or "mlx-community/Inkling-2-Mini-4bit"),
                 "online": bool(m36.get("online")), "busy": False,
                 "cost": "0円/完全静音主力" if win_policy.get("quiet_hours") else "0円/TTS&動画"},
                {"id": "mlx_m3_16g", "name": "MacBook M3 (16GB)", "model": str(m16.get("model") or "mlx-community/Qwen3.5-9B-MLX-4bit"),
                 "online": bool(m16.get("online")), "busy": False,
                 "cost": "0円/夜間並列+52GB分散"},
                {"id": "mac_m1_8g", "name": "MacBook Air M1 (8GB)", "model": str(m1.get("model") or "mlx-community/Qwen3.5-4B-MLX-4bit"),
                 "online": bool(m1.get("online")), "busy": False,
                 "cost": "0円/24h軽量スカウト"},
                {"id": "gemini", "name": "Gemini 4 Hydrogen", "model": "gemini-4-hydrogen", "online": gem_ok, "busy": False, "cost": "混雑時自動"},
                {"id": "openrouter", "name": "OpenRouter Free", "model": ":free 1M ctx", "online": or_ok, "busy": False, "cost": "最終予備"},
            ]
            LLM_PROBE_CACHE["ts"] = now_epoch

        any_llm_busy = producer_running or reviewer_running or evolver_running or scout_running
        usage_stats_pre = llm_usage_tracker.get_llm_stats()
        usage_engines_pre = usage_stats_pre.get("engines", {})
        llms_live = []
        quiet_now = bool(win_policy.get("quiet_hours"))
        yasakani_node = next((n for n in LLM_PROBE_CACHE["nodes"] if n["id"] == "yasakani"), {})
        strata_node = next((n for n in LLM_PROBE_CACHE["nodes"] if n["id"] == "strata"), {})
        z790_node = next((n for n in LLM_PROBE_CACHE["nodes"] if n["id"] == "z790"), {})
        bc250_node = next((n for n in LLM_PROBE_CACHE["nodes"] if n["id"] == "bc250"), {})
        m36_node = next((n for n in LLM_PROBE_CACHE["nodes"] if n["id"] == "mlx_m3_36g"), {})
        m16_node = next((n for n in LLM_PROBE_CACHE["nodes"] if n["id"] == "mlx_m3_16g"), {})
        mac_cluster_cache = LLM_PROBE_CACHE.get("mac_cluster") or {}
        comfy_cache = LLM_PROBE_CACHE.get("comfyui") or {}
        cloud_cache = LLM_PROBE_CACHE.get("cloud_compute") or {}
        for node in LLM_PROBE_CACHE["nodes"]:
            nid = node["id"]
            inferencing = bool(node.get("busy"))
            # 直近20秒以内に llm_usage_ledger.json に呼び出し記録があれば稼働中として点灯
            if not inferencing and node.get("online"):
                last_at = str((usage_engines_pre.get(nid) or {}).get("last_used_at") or "")
                if last_at:
                    try:
                        last_dt = datetime.datetime.fromisoformat(last_at)
                        if (datetime.datetime.now() - last_dt).total_seconds() <= 20.0:
                            inferencing = True
                    except Exception:  # noqa: BLE001
                        pass
            if any_llm_busy and not inferencing:
                if nid == "yasakani" and ("--prefer yasakani" in all_cmds or (not quiet_now and node["online"] and ("article_generator" in all_cmds or "article_package_builder" in all_cmds or "evolver.py" in all_cmds))):
                    inferencing = True
                elif nid == "strata" and ("--prefer strata" in all_cmds or (not quiet_now and node["online"] and ("article_generator" in all_cmds or "article_package_builder" in all_cmds or "evolver.py" in all_cmds))):
                    inferencing = True
                elif nid == "z790" and ("--prefer z790" in all_cmds or (quiet_now and node["online"] and ("article_generator" in all_cmds or "long_form_writer" in all_cmds))):
                    inferencing = True
                elif nid in ("mlx_m3_36g", "mlx_m3_16g", "mac_m1_8g") and (f"--prefer {nid}" in all_cmds or (quiet_now and node["online"] and ("article_generator" in all_cmds or "long_form_writer" in all_cmds))):
                    inferencing = True
                elif nid == "bc250" and ("--prefer bc250" in all_cmds or ((yasakani_node.get("busy") or strata_node.get("busy") or (quiet_now and not z790_node.get("online"))) and node["online"] and any_llm_busy)):
                    inferencing = True
                elif nid == "gemini" and ("--prefer gemini" in all_cmds or ((not yasakani_node.get("online") or yasakani_node.get("busy")) and (not strata_node.get("online") or strata_node.get("busy")) and not z790_node.get("online") and (bc250_node.get("busy") or not bc250_node.get("online")) and node["online"] and any_llm_busy)):
                    inferencing = True
            llms_live.append({
                **node,
                "state": "inferencing" if inferencing else ("online" if node["online"] else "offline"),
            })
        llm_usage_tracker.record_probe_ticks({n["id"]: n["state"] for n in llms_live})
        usage_stats = llm_usage_tracker.get_llm_stats()
        usage_engines = usage_stats.get("engines", {})
        for node in llms_live:
            st = usage_engines.get(node["id"], {})
            node["work_share_pct"] = st.get("work_share_pct", 0.0)
            node["call_share_pct"] = st.get("call_share_pct", 0.0)
            node["time_share_pct"] = st.get("time_share_pct", 0.0)
            node["duty_pct"] = st.get("duty_pct")
            node["calls"] = st.get("calls", 0)
            node["ok_calls"] = st.get("ok_calls", 0)
            node["err_calls"] = st.get("err_calls", 0)
            node["output_chars"] = st.get("output_chars", 0)
            node["elapsed_sec"] = st.get("elapsed_sec", 0.0)
            node["last_used_at"] = st.get("last_used_at", "")

        # --- ガントチャート用タスク一覧 ---
        def _extract_meta(folder: Path, stage_label: str, stage_idx: int, progress: int, status_tag: str, limit: int = 4) -> list:
            if not folder.exists():
                return []
            items = [p for p in folder.iterdir() if p.is_file() and not p.name.startswith(".")]
            items.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            out = []
            for p in items[:limit]:
                title_txt = p.stem[:38]
                div_txt = "ai-lab"
                for d_id, *_ in division_defs:
                    if d_id in p.name:
                        div_txt = d_id
                        break
                if p.suffix == ".json":
                    try:
                        jd = json.loads(p.read_text("utf-8"))
                        title_txt = str(jd.get("title") or title_txt)[:38]
                        div_txt = str(jd.get("division") or div_txt)
                    except Exception:  # noqa: BLE001
                        pass
                ts_str = datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%H:%M")
                out.append({
                    "id": p.stem[:28],
                    "title": title_txt,
                    "division": div_txt,
                    "stage": stage_label,
                    "stage_idx": stage_idx,
                    "progress": progress,
                    "status": status_tag,
                    "llm": "Strata" if LLM_PROBE_CACHE["nodes"][0]["online"] else ("Gemini4H" if LLM_PROBE_CACHE["nodes"][2]["online"] else "BC-250"),
                    "updated_at": ts_str,
                })
            return out

        # 実測使用LLMマッピングを構築 (pipeline_metrics.jsonl + recoverログ + 稼働中ノード)
        _actual_llm_map = {}
        try:
            _m_path = Path.home() / ".hermes" / "scripts" / "ai_company_bot" / "pipeline_metrics.jsonl"
            if _m_path.exists():
                for _ln in _m_path.read_text("utf-8").splitlines()[-200:]:
                    try:
                        _md = json.loads(_ln)
                        if _md.get("type") == "item" and _md.get("key") and _md.get("node_id"):
                            _actual_llm_map[_md["key"]] = _md["node_id"]
                    except Exception:
                        pass
        except Exception:
            pass

        def _fmt_llm_name(raw_id: str) -> str:
            _map = {
                "yasakani": "YASAKANI",
                "strata": "Strata",
                "z790": "Z790",
                "bc250": "BC-250",
                "mlx_m3_36g": "M3-36G(MLX)",
                "mlx_m3_16g": "M3-16G(MLX)",
                "mac_m1_8g": "M1-8G(MLX)",
                "gemini-colab-vm": "Colab-VM",
                "gemini": "Gemini",
                "openrouter": "OpenRouter",
            }
            return _map.get(str(raw_id).lower(), str(raw_id))

        _inf_llm = next((n["name"].split(" ")[0] for n in llms_live if n.get("state") == "inferencing"), None)
        _pref_engines = win_policy.get("preferred_engines") or ["yasakani", "mlx_m3_36g", "strata", "bc250"]
        _online_pool = [n["id"] for n in llms_live if n.get("online")]
        _default_engine = _inf_llm or _fmt_llm_name(next((e for e in _pref_engines if e in _online_pool), "yasakani"))

        def _detect_task_llm(item_id: str, filename: str = "", stage_kind: str = "") -> str:
            if filename and filename in _actual_llm_map:
                return _fmt_llm_name(_actual_llm_map[filename])
            _rlog = BASE_DIR / "logs" / f"recover_{item_id}.log"
            if _rlog.exists():
                try:
                    _rt = _rlog.read_text("utf-8", errors="ignore")
                    for _line in reversed(_rt.splitlines()):
                        if "執筆バックエンド確定:" in _line:
                            return _fmt_llm_name(_line.split(":", 1)[1].strip())
                except Exception:
                    pass
            if stage_kind == "pending":
                return "YASAKANI" if "yasakani" in _online_pool else _default_engine
            if "thumbgen" in item_id.lower() or "thumbgen" in filename.lower():
                return "Z790-ComfyUI" if comfy_cache.get("online") else "YASAKANI"
            return _default_engine

        gantt_tasks = []
        for aw in active_writing[:3]:
            gantt_tasks.append({
                "id": aw["id"][:28],
                "title": str(aw.get("title", aw["id"]))[:38],
                "division": "production",
                "stage": "⚡ 執筆稼働中",
                "stage_idx": 2,
                "progress": 65,
                "status": "running",
                "llm": _detect_task_llm(aw["id"], "", "working"),
                "updated_at": datetime.datetime.now().strftime("%H:%M"),
            })
        for _w in _extract_meta(PIPELINE_WORKING, "✍️ 制作中", 2, 60, "working" if producer_running else "queued", 4):
            _w["llm"] = _detect_task_llm(_w["id"], "", "working")
            gantt_tasks.append(_w)
        for _p in _extract_meta(PIPELINE_PENDING, "⏳ 承認待ち", 1, 40, "pending", 4):
            _p["llm"] = _detect_task_llm(_p["id"], "", "pending")
            gantt_tasks.append(_p)
        for _o in _extract_meta(PIPELINE_OUTBOX, "📦 納品/Shorts", 3, 90, "ready", 4):
            _fn = _o["id"] + (".json" if "_package" in _o["id"] else ".md")
            _o["llm"] = _detect_task_llm(_o["id"], _fn, "outbox")
            gantt_tasks.append(_o)
        for idx_k, kt in enumerate(kanban_active[:4]):
            is_ip = kt.get("status") == "in_progress"
            _kid = str(kt.get("id", ""))
            _ktitle = str(kt.get("title", ""))
            if "thumbgen" in _kid.lower():
                _kllm = "Z790-ComfyUI" if comfy_cache.get("online") else "Z790"
            else:
                _kllm = _detect_task_llm(_kid, "", "working")
            gantt_tasks.append({
                "id": _kid[:28],
                "title": _ktitle[:38],
                "division": "strategy",
                "stage": "🧭 戦略カンバン",
                "stage_idx": 1 if is_ip else 0,
                "progress": 55 if is_ip else 15,
                "status": "running" if is_ip else "queued",
                "llm": _kllm,
                "updated_at": "LIVE",
            })

        # --- 完了タスク一覧（直近24時間: 公開台帳 + アーカイブ(直下/サブ) + カンバンdone を新しい順に統合）---
        cutoff_ts = time.time() - 86400
        completed_tasks = []
        ledger_slugs: set[str] = set()
        articles_ts_slugs: set[str] = set()
        ledger_file = BASE_DIR / "pipeline" / "publish_ledger.jsonl"
        if ledger_file.exists():
            try:
                lines = [ln.strip() for ln in ledger_file.read_text("utf-8").splitlines() if ln.strip()]
                for ln in reversed(lines[-100:]):
                    rec = json.loads(ln)
                    ts_raw = str(rec.get("ts") or "")
                    sort_ts = 0.0
                    time_disp = "-"
                    if ts_raw:
                        try:
                            dt = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                            if dt.tzinfo is not None:
                                dt = dt.astimezone()
                            sort_ts = dt.timestamp()
                            time_disp = dt.strftime("%m/%d %H:%M")
                        except Exception:  # noqa: BLE001
                            time_disp = ts_raw[11:16] or "-"
                    if sort_ts < cutoff_ts:
                        continue
                    slug_val = str(rec.get("slug") or "").strip()
                    art_url = str(rec.get("published_url") or rec.get("url") or "").strip()
                    if not art_url and slug_val:
                        art_url = f"https://eosinophilicgastroenteritis-ege.pages.dev/articles/{slug_val}"
                    completed_tasks.append({
                        "title": str(slug_val or rec.get("package_file") or "公開記事")[:40],
                        "source": f"📦 {rec.get('division', 'pub')}",
                        "time": time_disp,
                        "url": art_url,
                        "_sort_ts": sort_ts,
                    })
            except Exception:  # noqa: BLE001
                pass

        def _append_archive_files(arc_dir: Path, badge: str) -> None:
            if not arc_dir.exists():
                return
            arc_files = [p for p in arc_dir.iterdir() if p.is_file() and not p.name.startswith(".")]
            arc_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for p in arc_files:
                mtime = p.stat().st_mtime
                if mtime < cutoff_ts:
                    break
                t_str = p.stem[:38]
                art_url = ""
                item_badge = badge
                if p.suffix == ".json":
                    try:
                        jdata = json.loads(p.read_text("utf-8"))
                        t_str = str(jdata.get("title") or t_str)[:38]
                        slug_val = str(jdata.get("slug") or "").strip()
                        still_in_outbox = bool(slug_val and list(PIPELINE_OUTBOX.glob(f"*{slug_val}*")))
                        if still_in_outbox:
                            item_badge = "📝 執筆完了(未公開)"
                        else:
                            art_url = str(jdata.get("published_url") or jdata.get("article_url") or "").strip()
                            if not art_url and slug_val:
                                art_url = f"https://eosinophilicgastroenteritis-ege.pages.dev/articles/{slug_val}"
                    except Exception:  # noqa: BLE001
                        pass
                elif p.suffix == ".md":
                    try:
                        head_lines = p.read_text("utf-8")[:1200].splitlines()
                        slug_val = ""
                        for hln in head_lines[:20]:
                            if hln.startswith("title:"):
                                t_str = hln.split(":", 1)[1].strip().strip('"').strip("'")[:38]
                            elif hln.startswith("slug:"):
                                slug_val = hln.split(":", 1)[1].strip().strip('"').strip("'")
                        if slug_val:
                            art_url = f"https://eosinophilicgastroenteritis-ege.pages.dev/articles/{slug_val}"
                    except Exception:  # noqa: BLE001
                        pass
                completed_tasks.append({
                    "title": t_str,
                    "source": item_badge,
                    "time": datetime.datetime.fromtimestamp(mtime).strftime("%m/%d %H:%M"),
                    "url": art_url,
                    "_sort_ts": mtime,
                })

        _append_archive_files(PIPELINE_ARCHIVE, "✅ 記事完了")
        for sub_name, badge in (("outbox_archived", "📰 公開完了"), ("working_completed", "✅ 制作完了")):
            _append_archive_files(PIPELINE_ARCHIVE / sub_name, badge)

        if kanban_db:
            try:
                conn = sqlite3.connect(str(kanban_db), timeout=2.0)
                cur = conn.execute(
                    "SELECT title, updated_at FROM tasks WHERE status = 'done' ORDER BY updated_at DESC LIMIT 100"
                )
                for r in cur.fetchall():
                    ts_raw = str(r[1] or "")
                    sort_ts = 0.0
                    time_disp = ts_raw[:16].replace("T", " ")
                    if ts_raw:
                        try:
                            dt = datetime.datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=datetime.timezone.utc)
                            dt_local = dt.astimezone()
                            sort_ts = dt_local.timestamp()
                            time_disp = dt_local.strftime("%m/%d %H:%M")
                        except Exception:  # noqa: BLE001
                            pass
                    if sort_ts < cutoff_ts:
                        continue
                    completed_tasks.append({
                        "title": str(r[0])[:38],
                        "source": "🏁 カンバン完了",
                        "time": time_disp,
                        "url": "",
                        "_sort_ts": sort_ts,
                    })
                conn.close()
            except Exception:  # noqa: BLE001
                pass

        completed_tasks.sort(key=lambda x: x.get("_sort_ts", 0.0), reverse=True)
        for item in completed_tasks:
            item.pop("_sort_ts", None)

        return {
            "status": "ok",
            "server_time": datetime.datetime.now().strftime("%H:%M:%S"),
            "pipeline_ticking": IS_PIPELINE_TICKING,
            "evolver_running": IS_EVOLVER_RUNNING,
            "counts": {
                "ideas": n_ideas,
                "pending": n_pending,
                "working": n_working,
                "outbox": n_outbox,
                "kanban_active": len(kanban_active),
                "harness_proposals": len(pending_proposals),
            },
            "harness_version": harness_ver,
            "window_policy": win_policy,
            "yasakani": {"online": bool(yasakani_node.get("online", False)), "model": yasakani_node.get("model", "qwen3.8-27b")},
            "strata": {"online": bool(strata_node.get("online", False)) or strata_online, "model": strata_node.get("model", strata_model)},
            "z790": {"online": z790_node.get("online", False), "model": z790_node.get("model", "qwen3:8b")},
            "mlx_m3_36g": {"online": bool(m36_node.get("online", False)), "model": m36_node.get("model", "mlx-community/Inkling-2-Mini-4bit")},
            "mlx_m3_16g": {"online": bool(m16_node.get("online", False)), "model": m16_node.get("model", "mlx-community/Qwen3.5-9B-MLX-4bit")},
            "mac_cluster": mac_cluster_cache,
            "comfyui": comfy_cache,
            "cloud_compute": cloud_cache,
            "llms": llms_live,
            "llm_usage_summary": usage_stats.get("summary", {}),
            "gantt_tasks": gantt_tasks[:16],
            "completed_tasks": completed_tasks[:200],
            "agents": agents,
            "divisions": divisions_live,
            "youtube_daily": self.get_youtube_pipeline().get("daily", {}),
            "recent_events": recent_events,
        }

    def render_local_article(self, slug: str) -> str | None:
        import html as _html
        import re
        safe_slug = re.sub(r"[^a-zA-Z0-9._-]", "", slug)
        if not safe_slug:
            return None
        title = safe_slug
        body_html = ""

        # 1. blog_drafts/<slug>.html
        draft_html = Path.home() / "apps" / "nanbyo" / "blog_drafts" / f"{safe_slug}.html"
        if draft_html.is_file():
            raw = draft_html.read_text("utf-8", errors="ignore")
            if "<html" in raw.lower() or "<body" in raw.lower():
                return raw
            body_html = raw

        # 2. outbox / archive package.json
        if not body_html:
            for folder in (PIPELINE_OUTBOX, PIPELINE_ARCHIVE, PIPELINE_ARCHIVE / "outbox_archived"):
                if not folder.exists():
                    continue
                for fp in folder.glob(f"*{safe_slug}*.json"):
                    try:
                        jd = json.loads(fp.read_text("utf-8"))
                        title = str(jd.get("title") or title)
                        content = str(jd.get("article_html") or jd.get("html") or jd.get("article_markdown") or jd.get("body") or jd.get("content") or "")
                        if content:
                            if "<p" in content or "<h2" in content or "<div" in content:
                                body_html = content
                            else:
                                body_html = "<pre style='white-space:pre-wrap;font-family:inherit;line-height:1.75;'>" + _html.escape(content) + "</pre>"
                            break
                    except Exception:
                        pass
                if body_html:
                    break

        # 3. outbox_archived / archive *.md
        if not body_html:
            for folder in (PIPELINE_ARCHIVE / "outbox_archived", PIPELINE_ARCHIVE, PIPELINE_OUTBOX):
                if not folder.exists():
                    continue
                for fp in folder.glob(f"*{safe_slug}*.md"):
                    try:
                        md = fp.read_text("utf-8", errors="ignore")
                        for ln in md.splitlines()[:25]:
                            if ln.startswith("title:"):
                                title = ln.split(":", 1)[1].strip().strip('"').strip("'")
                                break
                        body_html = "<pre style='white-space:pre-wrap;font-family:inherit;line-height:1.75;'>" + _html.escape(md) + "</pre>"
                        break
                    except Exception:
                        pass
                if body_html:
                    break

        if not body_html:
            return None

        return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{_html.escape(title)}</title>
  <style>
    body {{ margin:0; padding:28px 20px 60px; background:#0f172a; color:#e2e8f0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Hiragino Kaku Gothic ProN",sans-serif; line-height:1.8; }}
    .wrap {{ max-width:820px; margin:0 auto; background:#1e293b; border:1px solid #334155; border-radius:12px; padding:28px 32px; }}
    h1,h2,h3 {{ color:#f8fafc; }}
    a {{ color:#38bdf8; }}
    img {{ max-width:100%; border-radius:8px; }}
    pre {{ overflow-x:auto; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1 style="margin-top:0;font-size:22px;border-bottom:1px solid #334155;padding-bottom:12px;">{_html.escape(title)}</h1>
    {body_html}
  </div>
</body>
</html>"""

    def get_published_archive(self, force_refresh: bool = False) -> dict:
        import concurrent.futures
        import re

        LAB_NAMES = {
            "smartailife": "くらしAIラボ",
            "aichi-high": "まなびラボ",
            "toyotahome": "すまいラボ",
            "wakwak-money": "お金のラボ",
            "nanbyo": "難病とからだ",
            "ai-hems": "でんきラボ",
            "motor-paper": "モータ研究",
            "hobby-labs": "ホビー検証",
            "youtube": "YouTube",
        }
        SITE_BASE_URLS = {
            "toyotahome": "https://mytoyotahomebottle.pages.dev/articles",
            "aichi-high": "https://ikomainagoyaaichihighschool.pages.dev/articles",
        }
        DEFAULT_BASE_URL = "https://ai-living-lab.pages.dev/articles"

        aichi_articles_dir = Path("/home/miner/apps/AichiHighschoolRoom/articles")
        toyota_articles_dir = Path("/home/miner/apps/ToyotahomeMyhome/articles")
        def _site_url(slug: str, site_id: str) -> str:
            if site_id == "aichi-high" and (aichi_articles_dir / f"{slug}.html").is_file():
                return f"https://ikomainagoyaaichihighschool.pages.dev/articles/{slug}"
            if site_id == "toyotahome" and (toyota_articles_dir / f"{slug}.html").is_file():
                return f"https://mytoyotahomebottle.pages.dev/articles/{slug}"
            return f"{DEFAULT_BASE_URL}/{slug}"

        ledger_slugs: set[str] = set()
        articles_ts_slugs: set[str] = set()
        def _parse_ts(raw_ts: str, fallback_ts: float = 0.0) -> tuple[float, str]:
            if not raw_ts:
                if fallback_ts > 0:
                    dt = datetime.datetime.fromtimestamp(fallback_ts)
                    return fallback_ts, dt.strftime("%Y-%m-%d %H:%M")
                return 0.0, "-"
            s_ts = str(raw_ts).strip()
            try:
                if len(s_ts) == 10 and s_ts[4] == "-" and s_ts[7] == "-":
                    dt = datetime.datetime.strptime(s_ts, "%Y-%m-%d")
                    return dt.timestamp(), s_ts
                dt = datetime.datetime.fromisoformat(s_ts.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt.timestamp(), dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                return fallback_ts, s_ts[:16]

        # 0. YouTube (通常動画 + Shorts) & X 投稿マップを構築
        video_by_slug: dict[str, dict] = {}
        video_by_id: dict[str, dict] = {}
        x_by_slug: dict[str, dict] = {}

        replaced_old_ids: set[str] = set()
        rep_file = REPO_ROOT / "tools" / "youtube_replace_ledger.json"
        if rep_file.exists():
            try:
                for r in (json.loads(rep_file.read_text("utf-8")).get("replacements") or []):
                    if r.get("old_id"):
                        replaced_old_ids.add(str(r["old_id"]))
            except Exception:
                pass

        def _register_video(vid: str, yt_url: str, title: str, slug: str, lab: str, ts_str: str, is_short: bool = False):
            if vid and vid in replaced_old_ids:
                return
            if not yt_url and vid:
                yt_url = f"https://www.youtube.com/shorts/{vid}" if is_short else f"https://youtu.be/{vid}"
            if not yt_url:
                return
            rec = {
                "url": yt_url,
                "video_id": vid,
                "title": title or slug or vid,
                "slug": slug,
                "lab": ("aichi-high" if lab == "aichi" else (lab or "youtube")),
                "ts": ts_str,
                "is_short": is_short,
            }
            if slug and slug not in video_by_slug:
                video_by_slug[slug] = rec
            if vid and vid not in video_by_id:
                video_by_id[vid] = rec

        # 0a. daily_youtube_ledger.json (横長長編)
        lg_file = REPO_ROOT / "output" / "remotion" / "daily_youtube_ledger.json"
        if lg_file.exists():
            try:
                for up in (json.loads(lg_file.read_text("utf-8")).get("uploads") or []):
                    vid = str(up.get("video_id") or "").strip()
                    slug = str(up.get("slug") or "").strip()
                    yt_url = str(up.get("youtube_url") or "").strip()
                    is_sh = up.get("format") == "shorts" or "#Shorts" in str(up.get("title") or "")
                    _register_video(vid, yt_url, str(up.get("title") or ""), slug, str(up.get("lab") or "smartailife"), str(up.get("uploaded_at") or up.get("date") or ""), is_sh)
            except Exception:
                pass

        # 0b. tools/youtube_mnb_upload_ledger.json & youtube_lab_upload_ledger.json
        for fn in ("youtube_mnb_upload_ledger.json", "youtube_lab_upload_ledger.json"):
            fp = REPO_ROOT / "tools" / fn
            if fp.exists():
                try:
                    for up in (json.loads(fp.read_text("utf-8")).get("uploads") or []):
                        if up.get("status") != "uploaded":
                            continue
                        vid = str(up.get("video_id") or "").strip()
                        slug = str(up.get("slug") or "").strip()
                        lab = str(up.get("lab") or (slug.split("_")[0] if "_" in slug else "youtube"))
                        _register_video(vid, "", str(up.get("title") or ""), slug, lab, str(up.get("at") or ""), True)
                except Exception:
                    pass

        # 0c. tools/youtube_uploads.json (全公開動画・Shorts 69件台帳)
        yt_all_file = REPO_ROOT / "tools" / "youtube_uploads.json"
        if yt_all_file.exists():
            try:
                for up in json.loads(yt_all_file.read_text("utf-8")):
                    if up.get("privacy") == "private":
                        continue
                    vid = str(up.get("id") or "").strip()
                    title = str(up.get("title") or "")
                    desc = str(up.get("description") or "")
                    m_slug = re.search(r"/articles/([a-zA-Z0-9._-]+)", desc)
                    slug = m_slug.group(1) if m_slug else ""
                    dur = str(up.get("duration") or "")
                    is_sh = ("#Shorts" in title) or ("PT" in dur and "M" not in dur and "H" not in dur)
                    lab = "smartailife"
                    for lb in ("aichi-high", "toyotahome", "wakwak-money", "nanbyo", "ai-hems", "motor-paper", "hobby-labs"):
                        if lb in desc or lb in slug or (lb == "aichi-high" and "まなびラボ" in title) or (lb == "toyotahome" and "すまいラボ" in title):
                            lab = lb
                            break
                    _register_video(vid, "", title, slug, lab, str(up.get("publishedAt") or ""), is_sh)
            except Exception:
                pass

        # 0d. publish_ledger.jsonl & *_package.json から X投稿状態・追加Shortsを収集
        ledger_file = BASE_DIR / "pipeline" / "publish_ledger.jsonl"
        if ledger_file.exists():
            try:
                for ln in ledger_file.read_text("utf-8").splitlines():
                    if not ln.strip():
                        continue
                    rec = json.loads(ln)
                    slug = str(rec.get("slug") or "").strip()
                    if not slug:
                        continue
                    ledger_slugs.add(slug)
                    x_ja = str(rec.get("x_ja") or "")
                    x_en = str(rec.get("x_en") or "")
                    if x_ja == "published" or x_en == "published":
                        x_by_slug[slug] = {
                            "status": "published",
                            "url": str(rec.get("x_url") or f"https://x.com/search?q={urllib.parse.quote(slug)}&f=live"),
                            "title": slug,
                            "lab": str(rec.get("division") or "smartailife"),
                            "ts": str(rec.get("ts") or ""),
                        }
                    elif slug not in x_by_slug:
                        x_by_slug[slug] = {"status": x_ja or "error", "url": ""}
            except Exception:
                pass

        for folder in (PIPELINE_OUTBOX, PIPELINE_ARCHIVE, PIPELINE_ARCHIVE / "outbox_archived"):
            if not folder.exists():
                continue
            for fp in folder.glob("*_package.json"):
                try:
                    jd = json.loads(fp.read_text("utf-8"))
                    slug = str(jd.get("slug") or "").strip()
                    if not slug:
                        continue
                    xd = jd.get("x_dispatch") or {}
                    if (xd.get("ja") or {}).get("status") == "published" or (xd.get("en") or {}).get("status") == "published":
                        x_by_slug[slug] = {
                            "status": "published",
                            "url": f"https://x.com/search?q={urllib.parse.quote(slug)}&f=live",
                            "title": str(jd.get("title") or slug),
                            "lab": str(jd.get("division") or "smartailife"),
                            "ts": str(jd.get("created_at") or ""),
                        }
                except Exception:
                    pass

        items_by_key: dict[str, dict] = {}

        # 1. EmDash D1 から全サイトの公開記事を並列取得 (30分メモリキャッシュでD1読み取りを抑制)
        global EMDASH_ARCHIVE_CACHE
        if "EMDASH_ARCHIVE_CACHE" not in globals():
            EMDASH_ARCHIVE_CACHE = {"ts": 0.0, "posts": []}
        now_ep = time.time()
        if force_refresh or (now_ep - EMDASH_ARCHIVE_CACHE["ts"]) > 1800 or not EMDASH_ARCHIVE_CACHE["posts"]:
            emdash_sites = ["aichi-high", "smartailife", "toyotahome", "wakwak-money", "nanbyo", "ai-hems"]
            token = self._ops_token()

            def _fetch_site(sid: str) -> list:
                url = f"https://ai-living-lab.pages.dev/_emdash/api/content/posts?site_id={sid}&limit=200"
                hdrs = {"User-Agent": "Antigravity-Dashboard-Sync/1.0"}
                if token:
                    hdrs["Authorization"] = f"Bearer {token}"
                req = urllib.request.Request(url, headers=hdrs)
                try:
                    with urllib.request.urlopen(req, timeout=15) as r:
                        d = json.loads(r.read().decode("utf-8")).get("data", {})
                        return d.get("items") or []
                except Exception:
                    return []

            fetched = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                for res_list in ex.map(_fetch_site, emdash_sites):
                    fetched.extend(res_list)
            if fetched:
                EMDASH_ARCHIVE_CACHE = {"ts": now_ep, "posts": fetched}

        for p_item in EMDASH_ARCHIVE_CACHE.get("posts", []):
            if str(p_item.get("status") or "published") != "published":
                continue
            slug = str(p_item.get("slug") or "").strip()
            if not slug:
                continue
            sid = str(p_item.get("site_id") or p_item.get("siteId") or "smartailife")
            pub_raw = str(p_item.get("publishedAt") or p_item.get("createdAt") or p_item.get("updatedAt") or "")
            ts_val, ts_disp = _parse_ts(pub_raw)
            is_gem = (
                (slug not in ledger_slugs and not re.match(r"^[a-z-]+_\d{8}_\d{6}$", slug))
                or ("T12:00:00" in pub_raw and slug not in ledger_slugs)
                or (str((p_item.get("data") or {}).get("source") or "").lower() == "gemini")
            )
            items_by_key[slug] = {
                "id": f"article:{slug}",
                "type": "article",
                "slug": slug,
                "title": str(p_item.get("title") or slug),
                "lab": sid,
                "url": _site_url(slug, sid),
                "article_url": _site_url(slug, sid),
                "is_gemini": is_gem,
                "source_app": "gemini" if is_gem else "company",
                "date_display": ts_disp,
                "_sort_ts": ts_val,
            }

        # 2. nanbyo/src/data/articles.ts の全記事で補完
        articles_ts = Path.home() / "apps" / "nanbyo" / "src" / "data" / "articles.ts"
        if articles_ts.exists():
            try:
                txt = articles_ts.read_text("utf-8")
                blocks = re.findall(r"\{\s*\n\s*slug:\s*(['\"])([^'\"]+)\1([\s\S]*?)\n\s*\},", txt)
                total_b = len(blocks)
                for idx, (_, slug, body) in enumerate(blocks):
                    def _field(name: str) -> str:
                        m = re.search(rf'''{name}:\s*'([^']*)'|{name}:\s*"([^"]*)"''', body)
                        return (m.group(1) or m.group(2)) if m else ""
                    title = _field("title") or slug
                    date_s = _field("date")
                    site_id = _field("siteId") or "smartailife"
                    ts_val, ts_disp = _parse_ts(date_s)
                    ts_val += (total_b - idx) * 0.001
                    articles_ts_slugs.add(slug)
                    if slug in items_by_key and items_by_key[slug].get("is_gemini"):
                        if not str(items_by_key[slug].get("date_display") or "").endswith(("12:00", "21:00")):
                            items_by_key[slug]["is_gemini"] = False
                            items_by_key[slug]["source_app"] = "company"
                    if slug not in items_by_key:
                        items_by_key[slug] = {
                            "id": f"article:{slug}",
                            "type": "article",
                            "slug": slug,
                            "title": title,
                            "lab": site_id,
                            "url": _site_url(slug, site_id),
                            "article_url": _site_url(slug, site_id),
                            "date_display": ts_disp,
                            "_sort_ts": ts_val,
                        }
            except Exception:
                pass

        # 3. 記事行へ YouTube/Shorts & X リンクを結合
        matched_vids: set[str] = set()
        for slug, item in items_by_key.items():
            vinfo = video_by_slug.get(slug)
            xinfo = x_by_slug.get(slug)
            item["video_url"] = vinfo["url"] if vinfo else ""
            item["video_id"] = vinfo.get("video_id", "") if vinfo else ""
            item["is_short"] = bool(vinfo.get("is_short")) if vinfo else False
            if vinfo and vinfo.get("video_id"):
                matched_vids.add(vinfo["video_id"])
            item["x_url"] = xinfo["url"] if xinfo and xinfo.get("url") else ""
            item["x_status"] = xinfo.get("status", "") if xinfo else ""

        # 4. 記事に未紐付けの YouTube動画 / Shorts もすべて行として追加
        for vid, vinfo in video_by_id.items():
            if vid in matched_vids:
                continue
            vslug = vinfo.get("slug") or vid
            ts_val, ts_disp = _parse_ts(vinfo.get("ts", ""))
            xinfo = x_by_slug.get(vslug)
            items_by_key[f"vid:{vid}"] = {
                "id": f"video:{vid}",
                "type": "video",
                "slug": vslug,
                "title": vinfo.get("title") or vslug,
                "lab": vinfo.get("lab") or "youtube",
                "url": vinfo["url"],
                "article_url": "",
                "video_url": vinfo["url"],
                "video_id": vid,
                "is_short": bool(vinfo.get("is_short")),
                "x_url": xinfo["url"] if xinfo and xinfo.get("url") else "",
                "x_status": xinfo.get("status", "") if xinfo else "",
                "date_display": ts_disp,
                "_sort_ts": ts_val,
            }

        # 5. EmDash未反映だが X投稿済みの項目も追加
        for slug, xinfo in x_by_slug.items():
            if xinfo.get("status") == "published" and slug not in items_by_key:
                ts_val, ts_disp = _parse_ts(xinfo.get("ts", ""))
                items_by_key[f"x:{slug}"] = {
                    "id": f"x:{slug}",
                    "type": "x",
                    "slug": slug,
                    "title": xinfo.get("title") or slug,
                    "lab": xinfo.get("lab") or "smartailife",
                    "url": xinfo["url"],
                    "article_url": "",
                    "video_url": video_by_slug.get(slug, {}).get("url", ""),
                    "video_id": video_by_slug.get(slug, {}).get("video_id", ""),
                    "is_short": bool(video_by_slug.get(slug, {}).get("is_short")),
                    "x_url": xinfo["url"],
                    "x_status": "published",
                    "date_display": ts_disp,
                    "_sort_ts": ts_val,
                }

        items = sorted(items_by_key.values(), key=lambda x: x.get("_sort_ts", 0.0), reverse=True)
        import html as _html
        for it in items:
            it.pop("_sort_ts", None)
            t_clean = _html.unescape(str(it.get("title") or ""))
            t_clean = re.sub(r"<[^>]+>", "", t_clean).strip()
            it["title"] = t_clean
            if it.get("lab") == "aichi":
                it["lab"] = "aichi-high"
            if it.get("slug") == "toyotahome_20261118_170147":
                it["lab"] = "wakwak-money"
            it["lab_name"] = LAB_NAMES.get(it.get("lab", ""), it.get("lab", "-"))
        art_cnt = sum(1 for it in items if it.get("article_url"))
        vid_cnt = sum(1 for it in items if it.get("video_url"))
        x_cnt = sum(1 for it in items if it.get("x_url"))
        gem_cnt = sum(1 for it in items if it.get("is_gemini"))
        return {
            "status": "ok",
            "updated_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "total": len(items),
            "articles_count": art_cnt,
            "videos_count": vid_cnt,
            "x_count": x_cnt,
            "gemini_count": gem_cnt,
            "items": items,
        }

    def get_daily_reports(self) -> dict:
        now_s = time.time()
        cutoff = now_s - 86400.0

        def _fmt_ts(ts_val: float) -> str:
            return datetime.datetime.fromtimestamp(ts_val).strftime("%m/%d %H:%M")

        def _parse_iso(raw: str) -> float:
            if not raw:
                return 0.0
            try:
                dt = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone().replace(tzinfo=None)
                return dt.timestamp()
            except Exception:
                return 0.0

        def _scan_dir_24h(folder: Path, suffixes: tuple[str, ...] = (".json", ".md", ".mp4", ".html")) -> list[tuple[float, Path]]:
            out = []
            if not folder.exists():
                return out
            for p in folder.iterdir():
                if not p.is_file() or p.name.startswith("."):
                    continue
                if suffixes and p.suffix.lower() not in suffixes:
                    continue
                try:
                    mt = p.stat().st_mtime
                    if mt >= cutoff:
                        out.append((mt, p))
                except OSError:
                    pass
            out.sort(key=lambda x: x[0], reverse=True)
            return out

        # 1. ぽかあめスカウト (scout_cards + 01_ideas/02_pending/05_archive 24h)
        sc_dir = Path.home() / ".hermes" / "scripts" / "ai_company_bot" / "scout_cards"
        sc_24 = _scan_dir_24h(sc_dir, (".md",))
        idea_files_24 = (
            _scan_dir_24h(PIPELINE_IDEAS, (".md", ".json"))
            + _scan_dir_24h(PIPELINE_PENDING, (".md", ".json"))
            + _scan_dir_24h(PIPELINE_ARCHIVE, (".json",))
        )
        idea_files_24.sort(key=lambda x: x[0], reverse=True)
        scout_items = [{"time": _fmt_ts(mt), "label": fp.stem[:52]} for mt, fp in (sc_24 + idea_files_24)[:10]]

        # 2. ソラヤライター (pipeline_metrics.jsonl + 04_outbox / working_completed 24h)
        metrics_24 = []
        pm_file = Path.home() / ".hermes" / "scripts" / "ai_company_bot" / "pipeline_metrics.jsonl"
        if pm_file.exists():
            try:
                for ln in pm_file.read_text("utf-8").splitlines()[-300:]:
                    if not ln.strip():
                        continue
                    md = json.loads(ln)
                    ts_v = _parse_iso(md.get("ts") or "")
                    if ts_v >= cutoff and md.get("type") == "item":
                        metrics_24.append((ts_v, md))
            except Exception:
                pass
        outbox_24 = _scan_dir_24h(PIPELINE_OUTBOX, (".json", ".md"))
        arc_work_24 = _scan_dir_24h(PIPELINE_ARCHIVE / "working_completed", (".json", ".md"))
        prod_items = []
        for ts_v, md in reversed(metrics_24[-10:]):
            prod_items.append({"time": _fmt_ts(ts_v), "label": f"[{md.get('node_id', '-')}] {str(md.get('key', ''))[:42]}"})
        if not prod_items:
            for mt, fp in (outbox_24 + arc_work_24)[:10]:
                prod_items.append({"time": _fmt_ts(mt), "label": fp.stem[:52]})

        # 3. もこ動画台本ライター (remotion deck/slides + shorts scripts 24h)
        rem_dir = REPO_ROOT / "output" / "remotion"
        deck_24 = [x for x in _scan_dir_24h(rem_dir, (".json",)) if x[1].name.endswith("_deck.json")]
        sh_scripts_24 = _scan_dir_24h(REPO_ROOT / "tools" / "shorts_generator" / "scripts", (".json",))
        vw_items = [{"time": _fmt_ts(mt), "label": fp.stem.replace("_deck", "")[:52]} for mt, fp in (deck_24 + sh_scripts_24)[:10]]

        # 4. げんさん映像・音声技師 (remotion mp4 + daily_youtube_ledger + youtube_uploads 24h)
        mp4_24 = _scan_dir_24h(rem_dir, (".mp4",))
        yt_24 = []
        lg_file = rem_dir / "daily_youtube_ledger.json"
        if lg_file.exists():
            try:
                for up in (json.loads(lg_file.read_text("utf-8")).get("uploads") or []):
                    tv = _parse_iso(up.get("uploaded_at") or up.get("date") or "")
                    if tv >= cutoff:
                        yt_24.append((tv, f"[YouTube公開] {str(up.get('title') or up.get('slug'))[:40]}"))
            except Exception:
                pass
        vp_items = [{"time": _fmt_ts(tv), "label": lbl} for tv, lbl in yt_24] + [
            {"time": _fmt_ts(mt), "label": f"[MP4生成] {fp.name} ({round(fp.stat().st_size / 1048576, 1)}MB)"}
            for mt, fp in mp4_24[:8]
        ]

        # 5. くろこ配信ディレクター (publish_ledger.jsonl 24h)
        pub_24 = []
        x_ok_24 = 0
        x_err_24 = 0
        sh_ok_24 = 0
        pl_file = BASE_DIR / "pipeline" / "publish_ledger.jsonl"
        if pl_file.exists():
            try:
                for ln in pl_file.read_text("utf-8").splitlines()[-300:]:
                    if not ln.strip():
                        continue
                    rec = json.loads(ln)
                    tv = _parse_iso(rec.get("ts") or "")
                    if tv >= cutoff:
                        pub_24.append((tv, rec))
                        if rec.get("x_ja") == "published" or rec.get("x_en") == "published":
                            x_ok_24 += 1
                        elif rec.get("x_ja") == "error":
                            x_err_24 += 1
                        if rec.get("shorts_upload") == "published":
                            sh_ok_24 += 1
            except Exception:
                pass
        pub_24.sort(key=lambda x: x[0], reverse=True)
        sns_items = [
            {"time": _fmt_ts(tv), "label": f"[{r.get('division', '-')}] {str(r.get('slug', ''))[:32]} (X:{r.get('x_ja', '-')}, Shorts:{r.get('shorts_upload', '-')})"}
            for tv, r in pub_24[:10]
        ]

        # 6. シャチフク先輩 (outbox_archived + 04_outbox 24h)
        arc_out_24 = _scan_dir_24h(PIPELINE_ARCHIVE / "outbox_archived", (".json", ".md"))
        rev_items = [{"time": _fmt_ts(mt), "label": fp.stem[:52]} for mt, fp in (arc_out_24 + outbox_24)[:10]]

        # 7. ようかん進化技師 (harness_evolver/versions + pending_proposals 24h)
        evo_dir = BASE_DIR / "harness_evolver"
        ver_24 = _scan_dir_24h(evo_dir / "versions", (".json", ".md"))
        prop_24 = []
        prop_file = evo_dir / "pending_proposals.json"
        if prop_file.exists():
            try:
                for pr in json.loads(prop_file.read_text("utf-8")):
                    tv = _parse_iso(pr.get("created_at") or "")
                    if tv >= cutoff:
                        prop_24.append((tv, f"[{pr.get('status', '-')}] {pr.get('version_id', '-')}"))
            except Exception:
                pass
        evo_items = [{"time": _fmt_ts(tv), "label": lbl} for tv, lbl in prop_24] + [
            {"time": _fmt_ts(mt), "label": fp.stem[:52]} for mt, fp in ver_24[:8]
        ]

        # 8. カピバラ参謀 (kanban.db 24h + strategy_directives.json)
        kb_24 = []
        for kb_cand in (Path.home() / ".hermes" / "kanban" / "kanban.db", BASE_DIR / "tools_bridge" / "kanban.db"):
            if kb_cand.exists():
                try:
                    conn = sqlite3.connect(str(kb_cand), timeout=2.0)
                    rows = conn.execute("SELECT id, title, status, updated_at FROM tasks ORDER BY updated_at DESC LIMIT 80").fetchall()
                    conn.close()
                    for r in rows:
                        tv = _parse_iso(str(r[3] or ""))
                        if tv >= cutoff:
                            kb_24.append((tv, r[2], str(r[1] or r[0])))
                except Exception as _ke:
                    print("KB_24_ERR:", _ke)
                if kb_24:
                    break
        kb_done = sum(1 for _, st, _ in kb_24 if st == "done")
        strat_items = [{"time": _fmt_ts(tv), "label": f"[{st}] {ttl[:44]}"} for tv, st, ttl in kb_24[:10]]
        sd_file = BASE_DIR / "00_strategy_ops" / "strategy_directives.json"
        if sd_file.exists():
            try:
                sd = json.loads(sd_file.read_text("utf-8"))
                sd_tv = _parse_iso(sd.get("updated_at") or "")
                if sd_tv >= cutoff:
                    for rec in (sd.get("recommendations") or [])[:3]:
                        strat_items.insert(0, {"time": _fmt_ts(sd_tv), "label": str(rec.get("title") or "")[:48]})
            except Exception:
                pass

        # 8.5 Geminiアプリ (公開アーカイブから is_gemini 記事を集計)
        gem_items_24 = []
        gem_all = []
        try:
            arch = self.get_published_archive(force_refresh=False)
            for it in arch.get("items", []):
                if not it.get("is_gemini"):
                    continue
                dd = str(it.get("date_display") or "")
                tv = _parse_iso(dd.replace(" ", "T")) if dd and dd != "-" else 0.0
                row = {"time": dd[5:16] if len(dd) >= 16 else dd, "label": f"✨ [{it.get('lab_name', it.get('lab'))}] {str(it.get('title', ''))[:38]}"}
                gem_all.append(row)
                if tv >= cutoff:
                    gem_items_24.append(row)
        except Exception:
            pass

        # 9. ぽトル社長 (approvals_state + audit_log 24h)
        aud_24 = []
        if AUDIT_LOG_FILE.exists():
            try:
                for ev in json.loads(AUDIT_LOG_FILE.read_text("utf-8")):
                    tv = _parse_iso(str(ev.get("ts") or ev.get("time") or ""))
                    if tv >= cutoff:
                        aud_24.append((tv, f"{ev.get('action', 'event')}: {ev.get('target', ev.get('id', ''))}"[:52]))
            except Exception:
                pass
        aud_24.sort(key=lambda x: x[0], reverse=True)
        dir_items = [{"time": _fmt_ts(tv), "label": lbl} for tv, lbl in aud_24[:10]]

        reports = [
            {
                "id": "scout", "name": "ぽかあめスカウト", "role": "01_content_scout", "icon": "🍬",
                "status": "active" if (sc_24 or idea_files_24) else "idle",
                "metrics": [f"スカウトカード {len(sc_24)}件", f"起案/企画 {len(idea_files_24)}件"],
                "summary": f"直近24時間でスカウトカード {len(sc_24)}件・企画ファイル {len(idea_files_24)}件を検知しました。",
                "items": scout_items,
            },
            {
                "id": "producer", "name": "ソラヤライター", "role": "02_production", "icon": "🏠",
                "status": "active" if (metrics_24 or outbox_24 or arc_work_24) else "idle",
                "metrics": [f"推論生成 {len(metrics_24)}回", f"Outbox入稿 {len(outbox_24)}件"],
                "summary": f"直近24時間で {len(metrics_24)}件の生成メトリクスと {len(outbox_24) + len(arc_work_24)}件の記事成果物を処理しました。",
                "items": prod_items,
            },
            {
                "id": "video_writer", "name": "もこ動画台本ライター", "role": "02_video_script", "icon": "🍑",
                "status": "active" if (deck_24 or sh_scripts_24) else "idle",
                "metrics": [f"横長スライド台本 {len(deck_24)}本", f"Shorts台本 {len(sh_scripts_24)}本"],
                "summary": f"直近24時間でスライド台本 {len(deck_24)}本・Shorts台本 {len(sh_scripts_24)}本を作成しました。",
                "items": vw_items,
            },
            {
                "id": "video_producer", "name": "げんさん映像・音声技師", "role": "02_video_render", "icon": "🎬",
                "status": "active" if (mp4_24 or yt_24) else "idle",
                "metrics": [f"MP4レンダリング {len(mp4_24)}本", f"YouTube公開 {len(yt_24)}本"],
                "summary": f"直近24時間で MP4 動画 {len(mp4_24)}本を生成し、YouTube へ {len(yt_24)}本公開しました。",
                "items": vp_items,
            },
            {
                "id": "sns_publisher", "name": "くろこ配信ディレクター", "role": "03_sns_publish", "icon": "📣",
                "status": "warn" if (x_err_24 > 0 and x_ok_24 == 0) else ("active" if pub_24 else "idle"),
                "metrics": [f"配信処理 {len(pub_24)}件", f"X成功 {x_ok_24}/失敗 {x_err_24}", f"Shorts公開 {sh_ok_24}"],
                "summary": f"直近24時間で {len(pub_24)}件のパッケージ配信を実行しました（X成功 {x_ok_24}件 / Make.com待機・失敗 {x_err_24}件）。",
                "items": sns_items,
            },
            {
                "id": "reviewer", "name": "シャチフク先輩", "role": "03_review_ops", "icon": "🦉",
                "status": "active" if (arc_out_24 or outbox_24) else "idle",
                "metrics": [f"審査アーカイブ {len(arc_out_24)}件", f"Outbox待機 {len(outbox_24)}件"],
                "summary": f"直近24時間で {len(arc_out_24)}件の公開済み成果物を監査アーカイブしました。",
                "items": rev_items,
            },
            {
                "id": "evolver", "name": "ようかん進化技師", "role": "harness_evolver", "icon": "🍡",
                "status": "active" if (ver_24 or prop_24) else "idle",
                "metrics": [f"進化提案 {len(prop_24)}件", f"評価ログ {len(ver_24)}件"],
                "summary": f"直近24時間で {len(prop_24)}件のハーネス進化提案と {len(ver_24)}件のバージョン評価を実施しました。",
                "items": evo_items,
            },
            {
                "id": "strategist", "name": "カピバラ参謀", "role": "00_strategy_ops", "icon": "🦫",
                "status": "active" if kb_24 else "idle",
                "metrics": [f"カンバン更新 {len(kb_24)}件", f"完了 {kb_done}件"],
                "summary": f"直近24時間で戦略カンバン {len(kb_24)}件を更新し、うち {kb_done}件を完了しました。",
                "items": strat_items,
            },
            {
                "id": "gemini_app", "name": "Geminiアプリ (毎日投稿)", "role": "Gemini App / Daily Auto-Post", "icon": "✨",
                "status": "active" if gem_items_24 else "idle",
                "metrics": [f"直近24h投稿 {len(gem_items_24)}件", f"累計検出 {len(gem_all)}件"],
                "summary": f"Geminiアプリからの毎日自動投稿として、直近24時間付近で {len(gem_items_24)}件の記事が公開されました。",
                "items": gem_items_24[:10] or gem_all[:6],
            },
            {
                "id": "director", "name": "ぽトル社長", "role": "Antigravity / 統括司令", "icon": "🤖",
                "status": "active" if (aud_24 or pub_24) else "idle",
                "metrics": [f"統括イベント {len(aud_24)}件", f"全体配信 {len(pub_24)}件"],
                "summary": f"直近24時間で承認・統括ログ {len(aud_24)}件と全体パイプライン {len(pub_24)}件を統括しました。",
                "items": dir_items,
            },
        ]
        active_cnt = sum(1 for r in reports if r["status"] in ("active", "warn"))
        return {
            "status": "ok",
            "updated_at": datetime.datetime.now().strftime("%H:%M:%S"),
            "window_hours": 24,
            "summary": {
                "active_employees": active_cnt,
                "total_employees": len(reports),
                "articles_published_24h": len(pub_24),
                "videos_rendered_24h": len(mp4_24),
                "kanban_done_24h": kb_done,
            },
            "reports": reports,
        }

    def get_youtube_pipeline(self) -> dict:
        rem_dir = REPO_ROOT / "output" / "remotion"
        st_file = rem_dir / "youtube_autopilot_state.json"
        lg_file = rem_dir / "daily_youtube_ledger.json"
        state = json.loads(st_file.read_text("utf-8")) if st_file.exists() else {"running": False, "stage": "idle", "progress_pct": 0, "candidates": []}
        ledger = json.loads(lg_file.read_text("utf-8")) if lg_file.exists() else {"uploads": []}
        today_str = datetime.date.today().isoformat()
        uploads = ledger.get("uploads", [])
        today_uploads = [
            u for u in uploads
            if str(u.get("uploaded_at") or u.get("date") or "").startswith(today_str)
        ]
        today_mp4s = []
        if rem_dir.exists():
            today_start = datetime.datetime.combine(datetime.date.today(), datetime.time.min).timestamp()
            for mp4 in rem_dir.glob("*.mp4"):
                try:
                    if mp4.stat().st_mtime >= today_start:
                        today_mp4s.append(mp4.name)
                except OSError:
                    pass
        daily = {
            "date": today_str,
            "target": 2,
            "uploaded_today": len(today_uploads),
            "rendered_today": len(today_mp4s),
            "today_mp4s": today_mp4s[:10],
            "running": bool(state.get("running")),
            "stage": str(state.get("stage") or "idle"),
            "progress_pct": int(state.get("progress_pct") or 0),
            "current_title": str(state.get("current_title") or ""),
        }
        return {"status": "ok", "daily": daily, "state": state, "uploads": list(reversed(uploads))[:15]}

    def get_live_tasks(self) -> dict:
        import subprocess
        live = self.get_office_live()
        st = self.get_system_status()
        procs = []
        try:
            out = subprocess.check_output(["ps", "-eo", "pid,pcpu,pmem,comm,args"], text=True, timeout=3)
            for ln in out.splitlines()[1:]:
                if any(k in ln for k in ("yasakani", "strata", "hermes", "server.py", "astro", "scout", "pipeline", "remotion", "article_generator")):
                    if "tailscaled" in ln or "ps -eo" in ln:
                        continue
                    parts = ln.split(None, 4)
                    if len(parts) >= 5:
                        procs.append({"pid": parts[0], "cpu": parts[1], "mem": parts[2], "cmd": parts[4][:90]})
        except Exception:
            pass

        bottlenecks = []
        llms = live.get("llms", [])
        heavy_share = sum(float(l.get("work_share_pct") or 0) for l in llms if l.get("id") in ("z790", "strata"))
        mlx_share = sum(float(l.get("work_share_pct") or 0) for l in llms if "mlx" in str(l.get("id")) or "mac" in str(l.get("id")))
        if heavy_share > 70 and mlx_share < 5:
            bottlenecks.append({
                "severity": "high",
                "title": f"推論負荷の偏り (z790+strata={heavy_share:.1f}% / Mac MLX={mlx_share:.1f}%)",
                "action": "高速な Mac MLX (平均6〜12s) と並列パイプラインへオフロード中"
            })
        working_list = []
        if PIPELINE_WORKING.exists():
            now_s = time.time()
            for p in sorted(PIPELINE_WORKING.iterdir()):
                if p.is_file() and not p.name.startswith("."):
                    age_d = round((now_s - p.stat().st_mtime) / 86400.0, 2)
                    working_list.append({"id": p.stem, "title": p.name, "age_days": age_d})
        stale_w = [w for w in working_list if float(w.get("age_days") or 0) >= 0.5]
        if stale_w:
            bottlenecks.append({
                "severity": "high",
                "title": f"制作中(working)滞留: {len(stale_w)}件が12時間以上停滞",
                "action": "停滞中タスクの再キューまたは手動確認が必要"
            })
        for l in llms:
            calls = int(l.get("calls") or 0)
            errs = int(l.get("err_calls") or 0)
            if calls >= 10 and (errs / calls) > 0.2:
                bottlenecks.append({
                    "severity": "med",
                    "title": f"{l.get('name') or l.get('id')} エラー率高騰 ({errs}/{calls}件)",
                    "action": "タイムアウトまたはクォータ・接続先を確認"
                })
        outbox_ready = int(st.get("counts", {}).get("outbox_ready") or 0)
        if outbox_ready >= 10:
            bottlenecks.append({
                "severity": "med",
                "title": f"Outbox未消化キュー: {outbox_ready}件待機中",
                "action": "並列パイプライン (run_parallel_pipeline) で一括消化推奨"
            })

        return {
            "status": "ok",
            "server_time": live.get("server_time"),
            "counts": st.get("counts", {}),
            "working": working_list,
            "gantt": live.get("gantt_tasks", [])[:8],
            "processes": procs[:12],
            "llms": llms,
            "bottlenecks": bottlenecks,
        }

    def get_llm_history(self, engine_id: str, limit: int = 50) -> dict:
        eng = llm_usage_tracker._normalize_engine(engine_id)
        now_ts = time.time()
        cached = LLM_HISTORY_CACHE.get(eng)

        hist_data = llm_usage_tracker.get_engine_history(eng, limit=limit)
        all_stats = llm_usage_tracker.get_llm_stats()

        # Ensure probe cache has nodes metadata
        if not LLM_PROBE_CACHE.get("nodes"):
            try:
                self.get_office_live()
            except Exception:  # noqa: BLE001
                pass

        nodes_map = {n.get("id"): n for n in (LLM_PROBE_CACHE.get("nodes") or [])}
        node_meta = nodes_map.get(eng, {})

        # Unit and GPU mapping
        unit_map = {
            "yasakani": ("yasakani.service", 0),
            "strata": ("strata-gpu1.service", 1),
        }
        unit_name, gpu_idx = unit_map.get(eng, (None, None))

        if cached and (now_ts - cached.get("ts", 0.0)) < 5.0:
            hw_info = cached["hw"]
        else:
            uptime_sec = None
            uptime_human = ""
            started_at = ""
            service_state = ""
            mem_gb = None
            recent_logs = []
            active_inference = None
            gpu_info = None

            if unit_name:
                try:
                    r_show = subprocess.run(
                        [
                            "systemctl", "--user", "show", unit_name,
                            "-p", "ActiveState,SubState,ActiveEnterTimestamp,MemoryCurrent",
                            "--no-pager",
                        ],
                        capture_output=True, text=True, timeout=2.0, check=False,
                    )
                    kv = {}
                    for ln in (r_show.stdout or "").splitlines():
                        if "=" in ln:
                            k, v = ln.split("=", 1)
                            kv[k.strip()] = v.strip()
                    service_state = f"{kv.get('ActiveState', '')}/{kv.get('SubState', '')}".strip("/")
                    ts_raw = kv.get("ActiveEnterTimestamp", "")
                    if ts_raw:
                        # e.g. "Mon 2026-11-23 12:05:05 JST"
                        parts = ts_raw.split()
                        if len(parts) >= 3:
                            dt_str = f"{parts[1]} {parts[2]}"
                            try:
                                dt_obj = datetime.datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
                                started_at = dt_str
                                uptime_sec = max(0, int((datetime.datetime.now() - dt_obj).total_seconds()))
                                days, rem = divmod(uptime_sec, 86400)
                                hours, rem = divmod(rem, 3600)
                                mins, _ = divmod(rem, 60)
                                if days > 0:
                                    uptime_human = f"{days}日 {hours}時間 {mins}分"
                                elif hours > 0:
                                    uptime_human = f"{hours}時間 {mins}分"
                                else:
                                    uptime_human = f"{mins}分"
                            except Exception:  # noqa: BLE001
                                started_at = ts_raw
                    mem_raw = kv.get("MemoryCurrent", "")
                    if mem_raw.isdigit():
                        mem_gb = round(int(mem_raw) / (1024 ** 3), 2)
                except Exception:  # noqa: BLE001
                    pass

                try:
                    r_log = subprocess.run(
                        ["journalctl", "--user", "-u", unit_name, "-n", "40", "--no-pager"],
                        capture_output=True, text=True, timeout=2.0, check=False,
                    )
                    log_lines = [ln for ln in (r_log.stdout or "").splitlines() if ln.strip()]
                    recent_logs = list(reversed(log_lines[-20:]))
                    # Parse live inference telemetry lines like "[strata] answering: 3439 of max 10000 tokens, 32.9 tok/s, 107 s"
                    for ln in reversed(log_lines):
                        m = re.search(
                            r"answering:\s*(\d+)\s+of\s+max\s+(\d+)\s+tokens,\s*([\d.]+)\s+tok/s,\s*(\d+)\s*s",
                            ln,
                        )
                        if m:
                            active_inference = {
                                "tokens": int(m.group(1)),
                                "max_tokens": int(m.group(2)),
                                "tps": float(m.group(3)),
                                "elapsed_sec": int(m.group(4)),
                                "raw": ln[-180:],
                            }
                            break
                except Exception:  # noqa: BLE001
                    pass

            if gpu_idx is not None:
                try:
                    r_nv = subprocess.run(
                        [
                            "nvidia-smi",
                            "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
                            "--format=csv,noheader,nounits",
                        ],
                        capture_output=True, text=True, timeout=2.0, check=False,
                    )
                    for ln in (r_nv.stdout or "").splitlines():
                        cols = [c.strip() for c in ln.split(",")]
                        if len(cols) >= 7 and cols[0].isdigit() and int(cols[0]) == gpu_idx:
                            v_used = float(cols[3])
                            v_tot = float(cols[4])
                            gpu_info = {
                                "index": gpu_idx,
                                "name": cols[1],
                                "util_pct": float(cols[2]),
                                "vram_used_mb": round(v_used),
                                "vram_total_mb": round(v_tot),
                                "vram_pct": round((v_used / v_tot) * 100.0, 1) if v_tot > 0 else 0.0,
                                "temp_c": float(cols[5]),
                                "power_w": float(cols[6]),
                            }
                            break
                except Exception:  # noqa: BLE001
                    pass

            hw_info = {
                "unit": unit_name or "",
                "service_state": service_state,
                "started_at": started_at,
                "uptime_sec": uptime_sec,
                "uptime_human": uptime_human,
                "process_ram_gb": mem_gb,
                "gpu": gpu_info,
                "active_inference": active_inference,
                "recent_logs": recent_logs,
            }
            LLM_HISTORY_CACHE[eng] = {"ts": now_ts, "hw": hw_info}

        recent_calls = list(hist_data.get("recent_calls") or [])
        stats_obj = hist_data.get("stats") or {}

        # Ensure latest aggregate ledger timestamp appears at the top if not yet in live JSONL
        last_at = str(stats_obj.get("last_used_at") or "")
        if last_at and not any(str(c.get("ts") or "").startswith(last_at[:19]) and c.get("source") == "router_live" for c in recent_calls):
            recent_calls.append({
                "ts": last_at[:19],
                "engine": eng,
                "ok": True,
                "wall_sec": stats_obj.get("last_wall_sec"),
                "output_chars": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "est_tokens": 0,
                "tps": stats_obj.get("last_tps") or stats_obj.get("avg_tps") or 0.0,
                "model": node_meta.get("model") or "",
                "caller": "ledger:latest_call",
                "error": "",
                "source": "ledger_latest",
            })

        # Supplement with approvals_state.json when live JSONL history has few entries yet
        if len(recent_calls) < limit and APPROVALS_STATE_FILE.exists():
            try:
                app_map = json.loads(APPROVALS_STATE_FILE.read_text("utf-8"))
                matched = []
                for iid, meta in (app_map or {}).items():
                    if not isinstance(meta, dict):
                        continue
                    pref = str(meta.get("prefer") or "").lower()
                    if eng == pref or (eng in ("yasakani", "strata") and pref in ("", "auto")):
                        ts_val = str(meta.get("finished_at") or meta.get("started_at") or "")
                        matched.append({
                            "ts": ts_val[:19],
                            "engine": eng,
                            "ok": meta.get("status") == "completed",
                            "wall_sec": None,
                            "output_chars": 0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "total_tokens": 0,
                            "est_tokens": 0,
                            "tps": 0.0,
                            "model": node_meta.get("model") or "",
                            "caller": f"approval:{iid}",
                            "error": "" if meta.get("status") == "completed" else str(meta.get("status") or ""),
                            "source": "approval_worker",
                        })
                matched.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)
                for row in matched:
                    if len(recent_calls) >= limit:
                        break
                    recent_calls.append(row)
            except Exception:  # noqa: BLE001
                pass

        # Guarantee strict newest-first order across all merged sources
        recent_calls.sort(key=lambda x: str(x.get("ts") or ""), reverse=True)

        # Build switcher list
        all_engines = []
        eng_stats = all_stats.get("engines") or {}
        seen_ids = set()
        for n in (LLM_PROBE_CACHE.get("nodes") or []):
            nid = n.get("id")
            if not nid or nid in seen_ids:
                continue
            seen_ids.add(nid)
            st_row = eng_stats.get(llm_usage_tracker._normalize_engine(nid), {})
            all_engines.append({
                "id": nid,
                "name": n.get("name") or nid,
                "model": n.get("model") or "",
                "online": bool(n.get("online")),
                "busy": bool(n.get("busy")),
                "calls": int(st_row.get("calls", 0)),
                "work_share_pct": float(st_row.get("work_share_pct", 0.0)),
            })

        return {
            "status": "ok",
            "engine": eng,
            "name": node_meta.get("name") or eng.upper(),
            "model": node_meta.get("model") or hist_data.get("stats", {}).get("last_model") or "",
            "cost": node_meta.get("cost") or "",
            "online": bool(node_meta.get("online")),
            "busy": bool(node_meta.get("busy") or hw_info.get("active_inference")),
            "stats": hist_data.get("stats") or {},
            "hardware": hw_info,
            "recent_calls": recent_calls[:limit],
            "all_engines": all_engines,
            "server_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def get_live_economics(self) -> dict:
        """Compute live token & cost telemetry directly from llm_usage_tracker."""
        stats = llm_usage_tracker.get_llm_stats()
        engines = stats.get("engines") or {}
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        def _tok(eng_dict: dict) -> int:
            m = int(eng_dict.get("measured_total_tokens") or 0)
            return m if m > 0 else int(eng_dict.get("display_tokens") or 0)

        gemini_tokens = _tok(engines.get("gemini") or {})
        openrouter_tokens = _tok(engines.get("openrouter") or {})
        local_ids = (
            "yasakani", "strata", "z790", "bc250",
            "mlx_m3_36g", "mlx_m3_16g", "mac_m1_8g",
            "comfyui", "colab_gpu", "gemini_omni",
        )
        strata_tokens = sum(_tok(engines.get(k) or {}) for k in local_ids)
        extra_tokens = sum(
            _tok(v) for k, v in engines.items()
            if k not in local_ids and k not in ("gemini", "openrouter")
        )
        strata_tokens += extra_tokens

        total_tokens = strata_tokens + openrouter_tokens + gemini_tokens
        zero_cost_tokens = strata_tokens + openrouter_tokens
        local_ratio_pct = round((zero_cost_tokens / max(1, total_tokens)) * 100.0, 1) if total_tokens > 0 else 100.0
        actual_cloud_cost_yen = round((gemini_tokens / 1000.0) * 0.03, 2)
        actual_cloud_cost_usd = round(actual_cloud_cost_yen / 150.0, 3)
        saved_yen = int(round((zero_cost_tokens / 1000.0) * 0.45))

        return {
            "status": "optimal",
            "source": "live_ledger",
            "updated_at": now_str,
            "stats_summary": stats.get("summary") or {},
            "economics": {
                "total_tokens": total_tokens,
                "strata_tokens": strata_tokens,
                "openrouter_tokens": openrouter_tokens,
                "gemini_tokens": gemini_tokens,
                "saved_yen": saved_yen,
                "actual_cloud_cost_yen": actual_cloud_cost_yen,
                "actual_cloud_cost_usd": actual_cloud_cost_usd,
                "local_ratio_pct": local_ratio_pct,
            },
        }

    def get_live_cluster_telemetry(self) -> dict:
        """Compute live cluster health & node telemetry from live probes and workload_policy."""
        now_epoch = time.time()
        if not LLM_PROBE_CACHE.get("nodes") or (now_epoch - float(LLM_PROBE_CACHE.get("ts") or 0.0)) > 15.0:
            try:
                self.get_office_live()
            except Exception:  # noqa: BLE001
                pass

        win_policy = workload_policy.get_z790_runtime_policy()
        nodes = LLM_PROBE_CACHE.get("nodes") or []
        nmap = {n.get("id"): n for n in nodes if isinstance(n, dict)}
        mac_cache = LLM_PROBE_CACHE.get("mac_cluster") or {}
        mac_nodes = mac_cache.get("mac_nodes") or {}
        comfy_cache = LLM_PROBE_CACHE.get("comfyui") or {}
        cloud_cache = LLM_PROBE_CACHE.get("cloud_compute") or {}

        core_ids = ("yasakani", "strata", "z790", "bc250")
        if win_policy.get("quiet_hours"):
            expected_ids = ("z790", "bc250", "mlx_m3_36g")
        else:
            expected_ids = core_ids
        online_expected = sum(1 for eid in expected_ids if bool((nmap.get(eid) or {}).get("online")))
        online_any = sum(1 for n in nodes if bool(n.get("online")))
        if online_expected == len(expected_ids):
            health_score = 100
        elif online_expected > 0:
            health_score = max(40, int(round((online_expected / len(expected_ids)) * 100)))
        else:
            health_score = min(35, online_any * 15)
        status_label = "OPTIMAL" if health_score >= 85 else ("DEGRADED" if health_score >= 50 else "CRITICAL")

        return {
            "status": "ok",
            "source": "live_probe_cache",
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "health_score": health_score,
            "status_label": status_label,
            "window_policy": win_policy,
            "yasakani_gpu": nmap.get("yasakani") or {},
            "strata_gpu": nmap.get("strata") or {},
            "z790_gpu": nmap.get("z790") or {},
            "bc250_gpu": nmap.get("bc250") or {},
            "mac_cluster": mac_nodes,
            "mlx_distributed": mac_cache.get("distributed") or {},
            "z790_comfyui": comfy_cache,
            "cloud_compute": cloud_cache,
        }

    def get_kanban_data(self, include_all_done: bool = False) -> dict:
        """Read live boards, counts, and tasks from ~/.hermes/kanban/kanban.db."""
        db_path = Path.home() / ".hermes" / "kanban" / "kanban.db"
        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not db_path.exists():
            return {"status": "error", "message": "kanban.db not found", "counts": {}, "boards": [], "tasks": []}
        conn = sqlite3.connect(str(db_path), timeout=3.0)
        conn.row_factory = sqlite3.Row
        try:
            boards = [dict(r) for r in conn.execute(
                "SELECT id, name, created_at FROM boards ORDER BY created_at DESC"
            ).fetchall()]
            raw_counts = dict(conn.execute(
                "SELECT status, COUNT(*) FROM tasks GROUP BY status"
            ).fetchall())
            counts = {
                "backlog": int(raw_counts.get("backlog", 0)),
                "todo": int(raw_counts.get("todo", 0)),
                "in_progress": int(raw_counts.get("in_progress", 0)),
                "review": int(raw_counts.get("review", 0)),
                "done": int(raw_counts.get("done", 0)),
            }
            counts["total"] = sum(counts.values())

            active_rows = conn.execute(
                """
                SELECT id, board_id, title, status, priority,
                       substr(coalesce(description, ''), 1, 240) AS description,
                       created_at, updated_at
                FROM tasks
                WHERE status != 'done'
                ORDER BY
                    CASE status
                        WHEN 'in_progress' THEN 1
                        WHEN 'review' THEN 2
                        WHEN 'todo' THEN 3
                        ELSE 4
                    END,
                    CASE priority
                        WHEN 'high' THEN 1
                        WHEN 'medium' THEN 2
                        ELSE 3
                    END,
                    updated_at DESC
                """
            ).fetchall()

            done_sql = """
                SELECT id, board_id, title, status, priority,
                       substr(coalesce(description, ''), 1, 240) AS description,
                       created_at, updated_at
                FROM tasks
                WHERE status = 'done'
                ORDER BY updated_at DESC
            """
            if not include_all_done:
                done_sql += " LIMIT 100"
            done_rows = conn.execute(done_sql).fetchall()

            tasks = [dict(r) for r in active_rows] + [dict(r) for r in done_rows]
            return {
                "status": "ok",
                "source": "live_sqlite",
                "updated_at": now_str,
                "counts": counts,
                "boards": boards,
                "tasks": tasks,
                "done_truncated": not include_all_done and counts["done"] > 100,
            }
        finally:
            conn.close()

    def update_kanban_status(self, body: dict) -> dict:
        """Update task status (and optional priority) in ~/.hermes/kanban/kanban.db."""
        task_id = str(body.get("id") or "").strip()
        new_status = str(body.get("status") or "").strip()
        allowed_statuses = ("backlog", "todo", "in_progress", "review", "done")
        if not task_id:
            return {"status": "error", "message": "id required"}
        if new_status not in allowed_statuses:
            return {"status": "error", "message": f"invalid status: {new_status}"}
        db_path = Path.home() / ".hermes" / "kanban" / "kanban.db"
        if not db_path.exists():
            return {"status": "error", "message": "kanban.db not found"}

        now_iso = datetime.datetime.now().isoformat()
        conn = sqlite3.connect(str(db_path), timeout=3.0)
        try:
            cur = conn.execute(
                "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now_iso, task_id),
            )
            conn.commit()
            if cur.rowcount == 0:
                return {"status": "error", "message": f"task not found: {task_id}"}
            audit("kanban_update", task_id, detail=f"status -> {new_status}")
            return {"status": "ok", "id": task_id, "new_status": new_status, "updated_at": now_iso}
        finally:
            conn.close()

    def _serve_html_with_tokens(self, html_path: Path) -> None:
        try:
            html = html_path.read_text(encoding="utf-8")
        except OSError as exc:
            self.send_json_response({"error": f"{html_path.name} read failed: {exc}"}, status=500)
            return
        html = html.replace("{{OPS_TOKEN}}", self._ops_token())
        html = html.replace("{{HUD_REV}}", HUD_REV)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def _ops_token(self) -> str:
        """公開エッジ（ai-living-lab.pages.dev）の運営ゲート用トークン。
        ローカルHUDからのみ渡す。解像順: 環境変数 SLA_OPS_TOKEN →
        ai_company/config/credentials/ops.credentials.json（gitignore 済み）。"""
        try:
            return emdash_auth.ops_token()
        except Exception:
            return os.environ.get("SLA_OPS_TOKEN", "").strip()

    def _provided_ops_tokens(self) -> list:
        """HUD を操作できる運営者トークンの候補（平文は保存しない・ここで使い捨てる）。"""
        cands: list = []
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            cands.append(auth[7:].strip())
        for key in ("x-ops-token", "ops_token"):
            val = (self.headers.get(key) or "").strip()
            if val:
                cands.append(val)
        cookie = self.headers.get("Cookie", "") or ""
        for part in cookie.split(";"):
            name, _, value = part.strip().partition("=")
            if name in ("sla_ops", "ops_token") and value.strip():
                cands.append(value.strip())
        return [c.strip() for c in cands if c and c.strip()]

    _bridge_processes = {}
    _bridge_locks = {}

    def _bridge_authorized(self, query_str: str = "") -> bool:
        expected = os.environ.get("BRIDGE_AUTH_TOKEN", "").strip()
        if not expected:
            return True  # LAN内HUDでトークン未設定時は許可
        auth_hdr = self.headers.get("Authorization", "")
        provided = ""
        if auth_hdr.lower().startswith("bearer "):
            provided = auth_hdr[7:].strip()
        elif query_str:
            q = urllib.parse.parse_qs(query_str)
            provided = (q.get("token") or [""])[0].strip()
        return bool(provided and hmac.compare_digest(expected, provided))

    def _handle_bridge_run(self, body: dict) -> None:
        import uuid as _uuid
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            self.send_json_response({"error": "プロンプトが空です。"}, status=400)
            return
        mode = str(body.get("mode") or "gemini_cli")
        hydrogen_model = str(body.get("hydrogen_model") or "gemini-hydrogen")
        target_file = str(body.get("target_file") or "").strip()

        if mode == "gemini_cli":
            prompt_text = f"対象ファイル: {target_file}\n{prompt}" if target_file else prompt
            cmd = [shutil.which("gemini") or "/home/miner/.local/bin/gemini"] + (["-m", hydrogen_model] if hydrogen_model and hydrogen_model != "auto" else []) + ["-p", prompt_text]
            if body.get("yolo", True):
                cmd.append("-y")
        elif mode == "adk_pipeline":
            pipeline_script = str(Path(__file__).resolve().parent / "run_pipeline.py")
            cmd = [
                sys.executable, pipeline_script,
                prompt,
                "--output-dir", str(body.get("output_dir") or "./generated"),
                "--module-name", str(body.get("module_name") or "solution"),
            ]
            if target_file:
                cmd.extend(["--target-file", target_file])
            if str(body.get("test_file") or "").strip():
                cmd.extend(["--test-file", str(body.get("test_file")).strip()])
            if str(body.get("repo_dir") or "").strip():
                cmd.extend(["--repo-dir", str(body.get("repo_dir")).strip()])
            if str(body.get("repo_url") or "").strip():
                cmd.extend(["--repo-url", str(body.get("repo_url")).strip()])
            if str(body.get("branch") or "").strip():
                cmd.extend(["--branch", str(body.get("branch")).strip()])
            if body.get("create_pr"):
                cmd.append("--create-pr")
        else:
            self.send_json_response({"error": "不正な実行モードです。"}, status=400)
            return

        task_id = str(_uuid.uuid4())
        env = os.environ.copy()
        env["ADK_ARCHITECT_MODEL"] = hydrogen_model
        env["ADK_PRIMARY_LOCAL_MODEL"] = str(body.get("primary_local_model") or "openai/qwen3.8-flash-next")
        env["ADK_PRIMARY_LOCAL_BASE"] = str(body.get("primary_local_api_base") or "http://127.0.0.1:47832/v1")
        env["ADK_SECONDARY_LOCAL_MODEL"] = str(body.get("secondary_local_model") or "openai/phi-4")
        env["ADK_SECONDARY_LOCAL_BASE"] = str(body.get("secondary_local_api_base") or "http://100.79.26.62:8080/v1")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        def _send_sse(payload: dict):
            msg = f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(msg)
            self.wfile.flush()

        _send_sse({"type": "started", "task_id": task_id})
        _send_sse({"type": "info", "text": f"実行コマンド: {' '.join(cmd)}"})

        proc = None
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,
                cwd=str(Path(__file__).resolve().parent),
            )
            self._bridge_processes[task_id] = proc
            if proc.stdout:
                for raw_line in iter(proc.stdout.readline, b""):
                    decoded = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                    _send_sse({"type": "log", "text": decoded})
            rc = proc.wait()
            _send_sse({"type": "done", "code": rc})
        except FileNotFoundError:
            _send_sse({"type": "error", "text": f"コマンドが見つかりません: {cmd[0]}"})
        except Exception as exc:
            _send_sse({"type": "error", "text": str(exc)})
        finally:
            self._bridge_processes.pop(task_id, None)

    def _handle_bridge_cancel(self, task_id: str) -> None:
        import signal as _signal
        proc = self._bridge_processes.get(task_id)
        if not proc or proc.poll() is not None:
            self._bridge_processes.pop(task_id, None)
            self.send_json_response({"status": "already_finished", "task_id": task_id})
            return
        try:
            pgid = os.getpgid(proc.pid)
            os.killpg(pgid, _signal.SIGTERM)
            try:
                proc.wait(timeout=2.0)
                method = "SIGTERM"
            except subprocess.TimeoutExpired:
                os.killpg(pgid, _signal.SIGKILL)
                proc.wait()
                method = "SIGKILL"
            self.send_json_response({"status": "cancelled", "method": method, "task_id": task_id})
        except ProcessLookupError:
            self.send_json_response({"status": "already_finished", "task_id": task_id})
        finally:
            self._bridge_processes.pop(task_id, None)

    def _handle_github_webhook(self, raw_body: bytes) -> None:
        secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
        if not secret:
            self.send_json_response({"error": "GITHUB_WEBHOOK_SECRET が未設定です。"}, status=500)
            return
        sig_hdr = self.headers.get("X-Hub-Signature-256", "")
        if not sig_hdr.startswith("sha256="):
            self.send_json_response({"error": "X-Hub-Signature-256 が不正です。"}, status=401)
            return
        expected_sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected_sig, sig_hdr):
            self.send_json_response({"error": "Webhook 署名検証に失敗しました。"}, status=401)
            return

        gh_event = self.headers.get("X-GitHub-Event", "")
        if gh_event == "ping":
            self.send_json_response({"status": "pong"})
            return
        if gh_event != "issues":
            self.send_json_response({"status": "ignored", "reason": f"unsupported event: {gh_event}"})
            return

        payload = json.loads(raw_body.decode("utf-8"))
        action = payload.get("action", "")
        label_name = (payload.get("label") or {}).get("name", "")
        trigger_label = os.environ.get("GITHUB_TRIGGER_LABEL", "ai-autofix")
        if action != "labeled" or label_name != trigger_label:
            self.send_json_response({"status": "ignored", "action": action, "label": label_name})
            return

        issue = payload.get("issue") or {}
        repo = payload.get("repository") or {}
        issue_number = issue.get("number")
        repo_clone_url = repo.get("clone_url", "")
        if not issue_number or not repo_clone_url:
            self.send_json_response({"error": "Issue 番号またはリポジトリURLが取得できません。"}, status=400)
            return

        repo_full_name = repo.get("full_name", "")
        issue_title = issue.get("title", "")
        issue_body = issue.get("body") or ""

        def _worker():
            lock = self._bridge_locks.setdefault(repo_full_name, threading.Lock())
            with lock:
                ws_root = Path(os.environ.get("WEBHOOK_WORKSPACE_ROOT", "./workspaces")).resolve()
                repo_dir = ws_root / repo_full_name.replace("/", "__")
                branch_name = f"ai/issue-{issue_number}"
                t_match = re.search(r"(?:target|file)\s*:\s*`?([a-zA-Z0-9_./\-]+\.py)`?", issue_body, re.IGNORECASE)
                tst_match = re.search(r"test\s*:\s*`?([a-zA-Z0-9_./\-]+\.py)`?", issue_body, re.IGNORECASE)
                prompt = (
                    f"GitHub Issue #{issue_number}: {issue_title}\n\n"
                    f"【Issue 詳細】\n{issue_body}\n\n"
                    f"※ 修正完了後、PR本文に `Closes #{issue_number}` を含めてください。"
                )
                cmd = [
                    sys.executable, str(Path(__file__).resolve().parent / "run_pipeline.py"),
                    prompt, "--repo-dir", str(repo_dir), "--repo-url", repo_clone_url,
                    "--branch", branch_name, "--create-pr",
                ]
                if t_match:
                    cmd.extend(["--target-file", t_match.group(1)])
                if tst_match:
                    cmd.extend(["--test-file", tst_match.group(1)])
                env = os.environ.copy()
                env.setdefault("ADK_ARCHITECT_MODEL", "gemini-hydrogen")
                res = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(Path(__file__).resolve().parent))
                out = (res.stdout or "") + (res.stderr or "")
                pr_m = re.search(r"GitHub PR URL\s*:\s*(https://\S+)", out)
                if res.returncode == 0 and pr_m:
                    msg = f"🤖 **AI 自動修正パイプライン完了**\n\n- **Pull Request:** {pr_m.group(1)}\n- **作業ブランチ:** `{branch_name}`"
                else:
                    msg = f"⚠️ **AI 自動修正パイプラインエラー (code={res.returncode})**\n\n```\n{out[-1200:]}\n```"
                if repo_dir.exists():
                    subprocess.run(["gh", "issue", "comment", str(issue_number), "--body", msg], cwd=str(repo_dir), capture_output=True, text=True)

        threading.Thread(target=_worker, daemon=True).start()
        self.send_json_response({"status": "accepted", "issue": issue_number, "trigger_label": label_name})

    def _ops_authorized(self) -> dict:
        """平文トークンは比較専用。期待値は SHA-256 ハッシュのみを使って照合する。"""
        expected = ""
        env_keys = ("SLA_OPS_TOKEN_SHA256", "OPS_TOKEN_SHA256")
        for key in env_keys:
            val = (os.environ.get(key) or "").strip()
            if val:
                expected = val.lower()
                break
        try:
            creds = json.loads(CREDENTIALS_FILE.read_text(encoding="utf-8"))
            expected = (creds.get("ops_token_sha256") or expected).lower()
        except Exception:
            pass
        if not expected:
            own = self._ops_token()
            if own:
                expected = hashlib.sha256(own.encode("utf-8")).hexdigest()
        if not expected:
            return {"ok": False, "reason": "期待ハッシュが見つからない（ops.credentials.json / 環境変数のどちらかが必要）"}
        for token in self._provided_ops_tokens():
            if hmac.compare_digest(hashlib.sha256(token.encode("utf-8")).hexdigest(), expected):
                return {"ok": True, "reason": ""}
        return {"ok": False, "reason": "トークン不一致（ヘッダーに Authorization: Bearer <ops_token> を付けてください）"}

    def _spawn_restart(self):
        """HUD 自身を再起動させる補助スクリプトを detached で起動する（git の書込操作はしない）。"""
        helper = Path("/tmp/hud_restart_helper.py")
        helper.write_text(RESTART_HELPER, encoding="utf-8")
        subprocess.Popen(
            [sys.executable, str(helper), str(REPO_ROOT), str(os.getpid()),
             sys.executable, str(Path(__file__).resolve())],
            start_new_session=True,
            stdout=open("/tmp/hud_restart_helper.log", "ab"),
            stderr=subprocess.STDOUT,
        )

    def _public_boundary_report(self, non_blocking: bool = False) -> dict:
        """公開ページに運営機能の導線が混入していないかを HUD 側から検査する。
        検査ロジックは共有スクリプト ai_company/scripts/check_public_boundary.py に置く。

        外部サイトへ最大20秒×3回のHTTPを行うため、結果を TTL キャッシュする。
        non_blocking=True のとき初回コールドキャッシュでも即応し、裏スレッドで更新する（/api/state のタイムアウト防止）。
        """
        import importlib.util

        g = globals()
        cache = g.get("_BOUNDARY_CACHE") or {"ts": 0.0, "data": None, "refreshing": False}
        g["_BOUNDARY_CACHE"] = cache
        now = time.time()
        ttl = float(os.environ.get("HUD_BOUNDARY_TTL", "600"))
        if cache["data"] is not None and (now - cache["ts"]) < ttl:
            return cache["data"]

        def _refresh():
            try:
                result = self._run_boundary_check()
                cache["data"] = result
                cache["ts"] = time.time()
            finally:
                cache["refreshing"] = False

        if cache["data"] is None and not non_blocking:
            cache["refreshing"] = True
            _refresh()
        elif not cache.get("refreshing"):
            cache["refreshing"] = True
            threading.Thread(target=_refresh, daemon=True).start()
        return cache["data"] or {"ok": None, "pending": True}

    def _run_boundary_check(self) -> dict:
        import importlib.util

        script = BASE_DIR / "scripts" / "check_public_boundary.py"
        if not script.exists():
            return {"ok": False, "error": f"boundary checker not found: {script}"}
        spec = importlib.util.spec_from_file_location("sla_boundary", script)
        if spec is None or spec.loader is None:
            return {"ok": False, "error": "boundary checker could not be loaded"}
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        try:
            return module.run_boundary_check()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _motor_workbench_url(self) -> str:
        """Motor Workbench (Port 8520) の『今応答している』URLを返す。
        一般公開しない内部専用コンテンツなので、ダッシュボードからは必ずローカル側へ飛ばす。
        NAS 側コンテナを優先し、起動していなければこの Mac の LAN URL へ退避する。"""
        import socket as _sock
        import time as _time
        g = globals()
        cache = g.get("_MOTOR_URL_CACHE")
        if cache and (_time.time() - cache[0]) < 60:
            return cache[1]
        candidates = [
            "http://127.0.0.1:8520",       # 同一ホスト (z790-al) 上で起動している場合
            "http://192.168.2.11:8520",    # z790-al LAN URL
            "http://100.86.91.70:8520",    # z790-al Tailscale URL
            "http://192.168.2.100:8520",   # 旧 NAS フォールバック
            "http://192.168.2.10:8520",    # 開発用 Mac フォールバック
        ]
        live = candidates[0]
        for base in candidates:
            host = base.split("//", 1)[1].split(":")[0]
            try:
                with _sock.create_connection((host, 8520), timeout=0.5):
                    live = base
                    break
            except OSError:
                continue
        g["_MOTOR_URL_CACHE"] = (_time.time(), live)
        return live


    def get_device_power_stats(self) -> dict:
        """HEMS DB (room_telemetry / telemetry / ha_telemetry) と GPU (nvidia-smi) から
        個々の機器・系統別の消費電力量(kWh)と電力料金(円)を算出する。"""
        import sqlite3
        import subprocess
        from pathlib import Path

        hems_db = Path("/home/miner/apps/hems/hems.db")
        # 中部電力「スマートライフプラン【夜とく】」公式3区分単価
        NIGHT_RATE = 16.58
        HOME_RATE = 28.67
        DAY_RATE = 38.86

        devices = []
        gpus = []
        summary = {"today_kwh": 0.0, "today_yen": 0, "month_kwh": 0.0, "month_yen": 0, "now_w": 0}

        if hems_db.exists():
            try:
                conn = sqlite3.connect(str(hems_db), timeout=5.0)
                cur = conn.cursor()

                # 最新瞬時電力 (room_telemetry)
                cur.execute("SELECT living_w, aircon_w, master_bed_w, kids_room_w, kitchen_w, others_w, timestamp FROM room_telemetry ORDER BY id DESC LIMIT 1")
                latest_room = cur.fetchone() or (0, 0, 0, 0, 0, 0, "")

                # 最新瞬時電力 (ha_telemetry: PCS/PV/Battery)
                cur.execute("SELECT house_w, grid_w, pv_w, battery_w, battery_soc, timestamp FROM ha_telemetry ORDER BY id DESC LIMIT 1")
                latest_ha = cur.fetchone() or (0, 0, 0, 0, 0, "")

                channels = [
                    ("living_w", "🏠 リビング", "生活空間・照明・AV", float(latest_room[0] or 0)),
                    ("aircon_w", "❄️ エアコン系統", "個別ルームエアコン", float(latest_room[1] or 0)),
                    ("kitchen_w", "🍳 キッチン・IH", "IHクッキング・冷蔵庫・家電", float(latest_room[4] or 0)),
                    ("master_bed_w", "🛏️ 主寝室", "寝室エアコン・照明", float(latest_room[2] or 0)),
                    ("kids_room_w", "🧸 子供部屋", "学習デスク・空調", float(latest_room[3] or 0)),
                    ("others_w", "🖥️ サーバー・常時稼働", "z790-al / NAS / 待機電力等", float(latest_room[5] or 0)),
                ]

                def _agg_room(where_clause):
                    q = f"""
                        WITH rt AS (
                            SELECT timestamp, living_w, aircon_w, master_bed_w, kids_room_w, kitchen_w, others_w,
                                   MIN(120.0, MAX(1.0, (julianday(timestamp) - julianday(LAG(timestamp) OVER (ORDER BY timestamp))) * 86400.0)) AS dt,
                                   CASE
                                       WHEN (CAST(strftime('%H', timestamp) AS INT) >= 21 OR CAST(strftime('%H', timestamp) AS INT) < 7) THEN {NIGHT_RATE}
                                       WHEN (CAST(strftime('%w', timestamp) AS INT) BETWEEN 1 AND 5) AND (CAST(strftime('%H', timestamp) AS INT) >= 10 AND CAST(strftime('%H', timestamp) AS INT) < 17) THEN {DAY_RATE}
                                       ELSE {HOME_RATE}
                                   END AS rate
                            FROM room_telemetry
                            WHERE {where_clause}
                        )
                        SELECT
                            SUM(living_w * dt / 3600000.0), SUM(living_w * dt / 3600000.0 * rate),
                            SUM(aircon_w * dt / 3600000.0), SUM(aircon_w * dt / 3600000.0 * rate),
                            SUM(kitchen_w * dt / 3600000.0), SUM(kitchen_w * dt / 3600000.0 * rate),
                            SUM(master_bed_w * dt / 3600000.0), SUM(master_bed_w * dt / 3600000.0 * rate),
                            SUM(kids_room_w * dt / 3600000.0), SUM(kids_room_w * dt / 3600000.0 * rate),
                            SUM(others_w * dt / 3600000.0), SUM(others_w * dt / 3600000.0 * rate)
                        FROM rt
                    """
                    cur.execute(q)
                    return cur.fetchone() or (0.0,) * 12

                td = _agg_room("timestamp >= date('now', 'localtime')")
                mo = _agg_room("timestamp >= date('now', 'localtime', 'start of month')")

                for idx, (key, name, role, now_w) in enumerate(channels):
                    t_kwh = round(float(td[idx * 2] or 0.0), 2)
                    t_yen = round(float(td[idx * 2 + 1] or 0.0))
                    m_kwh = round(float(mo[idx * 2] or 0.0), 1)
                    m_yen = round(float(mo[idx * 2 + 1] or 0.0))
                    devices.append({
                        "id": key,
                        "name": name,
                        "role": role,
                        "now_w": round(now_w),
                        "today_kwh": t_kwh,
                        "today_yen": t_yen,
                        "month_kwh": m_kwh,
                        "month_yen": m_yen,
                    })
                    summary["today_kwh"] += t_kwh
                    summary["today_yen"] += t_yen
                    summary["month_kwh"] += m_kwh
                    summary["month_yen"] += m_yen
                    summary["now_w"] += round(now_w)

                # 系統・太陽光・蓄電池の本日/今月実績も別枠で付与
                cur.execute("""
                    WITH tl AS (
                        SELECT timestamp, pv_w, grid_w, battery_w,
                               MIN(120.0, MAX(1.0, (julianday(timestamp) - julianday(LAG(timestamp) OVER (ORDER BY timestamp))) * 86400.0)) AS dt,
                               CASE
                                   WHEN (CAST(strftime('%H', timestamp) AS INT) >= 21 OR CAST(strftime('%H', timestamp) AS INT) < 7) THEN ?
                                   WHEN (CAST(strftime('%w', timestamp) AS INT) BETWEEN 1 AND 5) AND (CAST(strftime('%H', timestamp) AS INT) >= 10 AND CAST(strftime('%H', timestamp) AS INT) < 17) THEN ?
                                   ELSE ?
                               END AS rate
                        FROM telemetry
                        WHERE timestamp >= date('now', 'localtime', 'start of month')
                    )
                    SELECT
                        SUM(CASE WHEN timestamp >= date('now', 'localtime') AND grid_w > 0 THEN grid_w * dt / 3600000.0 ELSE 0 END),
                        SUM(CASE WHEN timestamp >= date('now', 'localtime') AND grid_w > 0 THEN grid_w * dt / 3600000.0 * rate ELSE 0 END),
                        SUM(CASE WHEN grid_w > 0 THEN grid_w * dt / 3600000.0 ELSE 0 END),
                        SUM(CASE WHEN grid_w > 0 THEN grid_w * dt / 3600000.0 * rate ELSE 0 END),
                        SUM(CASE WHEN timestamp >= date('now', 'localtime') AND pv_w > 0 THEN pv_w * dt / 3600000.0 ELSE 0 END),
                        SUM(CASE WHEN pv_w > 0 THEN pv_w * dt / 3600000.0 ELSE 0 END),
                        SUM(CASE WHEN timestamp >= date('now', 'localtime') AND battery_w > 0 THEN battery_w * dt / 3600000.0 ELSE 0 END),
                        SUM(CASE WHEN timestamp >= date('now', 'localtime') AND battery_w < 0 THEN -battery_w * dt / 3600000.0 ELSE 0 END)
                    FROM tl
                """, (NIGHT_RATE, DAY_RATE, HOME_RATE))
                tr = cur.fetchone() or (0.0,) * 8
                devices.append({
                    "id": "grid_buy",
                    "name": "⚡ 系統買電 (電力会社購入分)",
                    "role": "太陽光・蓄電池で賄った残りの買電実績",
                    "now_w": max(0, round(float(latest_ha[1] or 0))),
                    "today_kwh": round(float(tr[0] or 0.0), 2),
                    "today_yen": round(float(tr[1] or 0.0)),
                    "month_kwh": round(float(tr[2] or 0.0), 1),
                    "month_yen": round(float(tr[3] or 0.0)),
                    "is_grid": True,
                })
                devices.append({
                    "id": "solar_pv",
                    "name": "☀️ 太陽光発電 (自家消費貢献)",
                    "role": f"蓄電池SOC {round(float(latest_ha[4] or 0))}% / 本日充電 {round(float(tr[6] or 0), 1)}kWh・放電 {round(float(tr[7] or 0), 1)}kWh",
                    "now_w": round(float(latest_ha[2] or 0)),
                    "today_kwh": round(float(tr[4] or 0.0), 2),
                    "today_yen": -round(float(tr[4] or 0.0) * HOME_RATE),
                    "month_kwh": round(float(tr[5] or 0.0), 1),
                    "month_yen": -round(float(tr[5] or 0.0) * HOME_RATE),
                    "is_solar": True,
                })
                conn.close()
            except Exception as e:
                print(f"[Dashboard] device_power_stats error: {e}")

        # 非稼働時間(アイドル)も含めたトークン当たり消費電力・電力料金の算出
        import json as _json
        from datetime import datetime as _dt
        today_str = _dt.now().strftime("%Y-%m-%d")
        month_str = _dt.now().strftime("%Y-%m")
        today_tokens_by_eng = {}
        month_tokens_by_eng = {}
        ledger_tokens_by_eng = {}
        hist_path = BASE_DIR / "dashboard" / "llm_usage_history.jsonl"
        ledger_path = BASE_DIR / "dashboard" / "llm_usage_ledger.json"

        if hist_path.exists():
            try:
                with open(hist_path, "r", encoding="utf-8") as _hf:
                    for _ln in _hf:
                        try:
                            _r = _json.loads(_ln)
                            _ts = str(_r.get("ts") or "")
                            _eng = str(_r.get("engine") or "")
                            _tok = int(_r.get("total_tokens") or _r.get("est_tokens") or round(float(_r.get("output_chars") or 0) / 2.2))
                            if _eng in ("yasakani", "strata", "z790", "bc250"):
                                if _ts.startswith(today_str):
                                    today_tokens_by_eng[_eng] = today_tokens_by_eng.get(_eng, 0) + _tok
                                if _ts.startswith(month_str):
                                    month_tokens_by_eng[_eng] = month_tokens_by_eng.get(_eng, 0) + _tok
                        except Exception:
                            pass
            except Exception:
                pass

        if ledger_path.exists():
            try:
                with open(ledger_path, "r", encoding="utf-8") as _lf:
                    _ld = _json.load(_lf)
                for _eng, _ev in (_ld.get("engines") or {}).items():
                    if _eng in ("yasakani", "strata", "z790", "bc250"):
                        _tok = int(_ev.get("total_tokens") or round(float(_ev.get("output_chars") or 0) / 2.2))
                        ledger_tokens_by_eng[_eng] = _tok
            except Exception:
                pass

        # サーバー・常時稼働系統 (others_w) の非稼働込み実測積算電力量・料金
        srv_dev = next((d for d in devices if d.get("id") == "others_w"), None)
        srv_today_kwh = float((srv_dev or {}).get("today_kwh") or 0.0)
        srv_today_yen = float((srv_dev or {}).get("today_yen") or 0.0)
        srv_month_kwh = float((srv_dev or {}).get("month_kwh") or 0.0)
        srv_month_yen = float((srv_dev or {}).get("month_yen") or 0.0)

        today_local_tokens = sum(today_tokens_by_eng.values())
        month_local_tokens = sum(month_tokens_by_eng.values()) or today_local_tokens
        ledger_local_tokens = sum(ledger_tokens_by_eng.values())

        # トークン当たり指標 (非稼働時間込み実測電力量 ÷ 処理トークン数)
        wh_per_1k_tok = round((srv_today_kwh * 1000.0) / (today_local_tokens / 1000.0), 2) if today_local_tokens > 0 else 0.0
        yen_per_1m_tok = round((srv_today_yen / (today_local_tokens / 1_000_000.0)), 0) if today_local_tokens > 0 else 0

        # エンジン別内訳 (非稼働時間込みの系統電力量を処理トークン比率で按分)
        engine_names = {
            "yasakani": "RTX 4070 Ti SUPER (YASAKANI)",
            "strata": "RTX 3060 (Strata)",
            "z790": "z790-al / Ollama",
            "bc250": "AMD BC-250 Cluster",
        }
        token_efficiency = []
        for _eng in ("yasakani", "strata", "z790", "bc250"):
            _t_tok = today_tokens_by_eng.get(_eng, 0)
            _l_tok = ledger_tokens_by_eng.get(_eng, 0)
            if _t_tok <= 0 and _l_tok <= 0:
                continue
            _share = (_t_tok / today_local_tokens) if today_local_tokens > 0 else 0.0
            _alloc_kwh = round(srv_today_kwh * _share, 2)
            _alloc_yen = round(srv_today_yen * _share)
            _eng_wh_1k = round((_alloc_kwh * 1000.0) / (_t_tok / 1000.0), 2) if _t_tok > 0 else 0.0
            _eng_yen_1m = round(_alloc_yen / (_t_tok / 1_000_000.0)) if _t_tok > 0 else 0
            token_efficiency.append({
                "engine": _eng,
                "label": engine_names.get(_eng, _eng),
                "today_tokens": _t_tok,
                "ledger_tokens": _l_tok,
                "alloc_today_kwh": _alloc_kwh,
                "alloc_today_yen": _alloc_yen,
                "wh_per_1k_tokens": _eng_wh_1k,
                "yen_per_1m_tokens": _eng_yen_1m,
            })

        summary["today_kwh"] = round(summary["today_kwh"], 2)
        summary["month_kwh"] = round(summary["month_kwh"], 1)
        return {
            "status": "ok",
            "tariff": {"night": NIGHT_RATE, "home": HOME_RATE, "day": DAY_RATE},
            "summary": summary,
            "devices": devices,
            "token_power": {
                "today_tokens": today_local_tokens,
                "month_tokens": month_local_tokens,
                "ledger_tokens": ledger_local_tokens,
                "server_today_kwh": srv_today_kwh,
                "server_today_yen": round(srv_today_yen),
                "server_month_kwh": srv_month_kwh,
                "server_month_yen": round(srv_month_yen),
                "wh_per_1k_tokens": wh_per_1k_tok,
                "yen_per_1m_tokens": yen_per_1m_tok,
                "engines": token_efficiency,
            },
        }

    def get_divisions_data(self) -> dict:
        """全8ラボのミッション、進捗、機能、最新記事一覧"""
        divisions = [
            {
                "id": "smartailife",
                "name": "くらしAIラボ",
                "shortName": "くらしAI",
                "color": "#4338ca",
                "icon": "🐼",
                "mission": "生成AIとローカルLLMを生活・実務の道具として使い倒すための実践的自動化アーキテクチャの確立",
                "url": "https://ai-living-lab.pages.dev",
                "features": ["自律エージェント運用", "ローカルLLM(Strata)連携", "ハードウェアハック", "AI文字起こし"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "Astro 5.x ＆ Cloudflare D1 統合", "done": True, "desc": "D1ハイブリッドデータベースとSSR移行完了"},
                    {"phase": "Phase 2", "title": "Strata Z790 ＆ Hermes ACP 統合", "done": True, "desc": "自宅RTX 3060推論とHermes Agentタスク共有確立"},
                    {"phase": "Phase 3", "title": "全8ラボスカウト＆EmDash自動入稿センター", "done": True, "desc": "自律発掘からコメント注入・D1即時公開まで完備"},
                    {"phase": "Phase 4", "title": "自律型SEO分析＆自動リライトエンジン", "done": False, "desc": "検索トレンド動的検知と既存記事の自律更新"},
                    {"phase": "Phase 5", "title": "YouTube Shorts＆X自動ポストの自律ループ", "done": False, "desc": "ブログ公開と同時にショート動画とSNSポスト全自動化"},
                    {"phase": "Phase 6", "title": "行動解析に基づく自律リコメンド", "done": False, "desc": "読者の回遊動線に合わせた他のラボ相互案内"}
                ]
            },
            {
                "id": "aichi-high",
                "name": "まなびラボ",
                "shortName": "まなび",
                "color": "#0284c7",
                "icon": "🎓",
                "mission": "愛知県公立・私立高校入試のデータ解析、倍率速報、内申点ボーダーと合格戦略の完全可視化",
                "url": "https://ai-living-lab.pages.dev/divisions/aichi-high",
                "features": ["公立・私立倍率速報", "内申点・当日点シミュレータ", "W出願組み合わせ判定", "自動入稿(承認不要)"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "W出願シミュレータ公開 & AdSense承認", "done": True, "desc": "複合選抜判定機実装とAdSense本番収益化達成"},
                    {"phase": "Phase 2", "title": "私立無償化・学費シミュレータ追加", "done": True, "desc": "世帯年収別補助金・実質負担額計算ツール拡充"},
                    {"phase": "Phase 3", "title": "承認不要 自律即時パブリッシング稼働", "done": True, "desc": "高校受験ニュースの自律スカウト・即時公開ライン確立"},
                    {"phase": "Phase 4", "title": "2026年度最新進学希望倍率＆定員減速報分析", "done": False, "desc": "進路希望状況からの各校倍率変動自律解説"},
                    {"phase": "Phase 5", "title": "全県模試ボーダーデータ連携・合否可能性マップ", "done": False, "desc": "内申点と当日点クロス集計による安全校判定"},
                    {"phase": "Phase 6", "title": "私立推薦基準・特待生奨学金データベース", "done": False, "desc": "尾張・名古屋市内主要私立の推薦条件完全網羅"}
                ]
            },
            {
                "id": "toyotahome",
                "name": "すまいラボ",
                "shortName": "すまい",
                "color": "#b45309",
                "icon": "🏡",
                "mission": "鉄骨ユニット工法の耐久性、スマートエアーズの実測光熱費、52Mフルローン返済のリアルな施主知見の体系化",
                "url": "https://ai-living-lab.pages.dev/divisions/toyotahome",
                "features": ["スマートエアーズ電気代実測", "ユニット工法耐震解析", "10年維持費シミュレータ", "オプション採用採否レビュー"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "52Mフルローン実録アーカイブ公開", "done": True, "desc": "18本の10年実録記事をD1/Pages化完了"},
                    {"phase": "Phase 2", "title": "設備交換・メンテナンス時期台帳の整備", "done": True, "desc": "水回り・空調機器の更新費用プール指針策定"},
                    {"phase": "Phase 3", "title": "スマートエアーズ年間電気代データベース化", "done": True, "desc": "全館空調の暖房・冷房別消費電力完全可視化"},
                    {"phase": "Phase 4", "title": "10年目点検・外壁目地・防蟻見積もり検証", "done": False, "desc": "保証延長にかかる実費見積もりと相場比較公開"},
                    {"phase": "Phase 5", "title": "鉄骨ユニット vs 他社（積水・ヘーベル）比較", "done": False, "desc": "工場生産ユニット工法の耐震性能・間取り制約比較"},
                    {"phase": "Phase 6", "title": "オプション採用満足度ランキング公開", "done": False, "desc": "10年使って本当に元が取れた神設備の格付け"}
                ]
            },
            {
                "id": "wakwak-money",
                "name": "お金のラボ",
                "shortName": "お金",
                "color": "#15803d",
                "icon": "📈",
                "mission": "住宅ローン返済と教育費ダブルピーク（夫47〜53歳）を克服し、100歳まで純資産プラスを維持するキャッシュフロー設計",
                "url": "https://ai-living-lab.pages.dev/divisions/wakwak-money",
                "features": ["100歳キャッシュフロー予測", "口座分離自動仕分けルール", "金利上昇耐性ストレステスト", "新NISA vs 繰上返済", "ふるさと納税・税額控除最適化"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "100歳キャッシュフロー数理モデル構築", "done": True, "desc": "夫42歳〜100歳教育費ピークと公的年金反映CF完成"},
                    {"phase": "Phase 2", "title": "残高監視デーモン & リバランサー稼働", "done": True, "desc": "引き落とし前の口座残高不足アラート自動化"},
                    {"phase": "Phase 3", "title": "三菱UFJ×SMBC口座分離ルール確立", "done": True, "desc": "生活決済とオルカン積立口座の完全分離ルール体系化"},
                    {"phase": "Phase 4", "title": "夫47〜53歳教育費ダブルピーク耐久テスト", "done": False, "desc": "高校・大学重なり期の年間400万円支出乗り切り試算"},
                    {"phase": "Phase 5", "title": "住宅ローン変動金利上昇ストレステスト", "done": False, "desc": "利上げに伴う返済増と繰上返済判断マップ公開"},
                    {"phase": "Phase 6", "title": "Web版100歳CFシミュレータの一般公開", "done": False, "desc": "老後資金・教育費ピークを試算できるSPAツール公開"}
                ]
            },
            {
                "id": "nanbyo",
                "name": "難病とからだラボ",
                "shortName": "医療",
                "color": "#be123c",
                "icon": "🩺",
                "mission": "好酸球性胃腸炎・重症喘息などの希少・指定難病当事者へ、医療費助成申請・生活QOL知見・最新医学論文を迅速に届ける",
                "url": "https://ai-living-lab.pages.dev/divisions/nanbyo",
                "features": ["医療費助成手続きナビ", "好酸球性胃腸炎生活知見", "抗体薬助成シミュレータ", "バイタル・服薬ログ管理"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "Note 15記事の自動インポート & Pages公開", "done": True, "desc": "好酸球性胃腸炎闘病記をPagesへ移譲完了"},
                    {"phase": "Phase 2", "title": "特定医療費受給者証 申請チェックリスト", "done": True, "desc": "臨床調査個人票手順と自己負担上限管理票の解説公開"},
                    {"phase": "Phase 3", "title": "重症難病当事者の就労・テレワークガイド", "done": False, "desc": "体調不良時の業務調整やオープン就労の実践知見"},
                    {"phase": "Phase 4", "title": "最新抗体薬（デュピクセント等）助成併用試算", "done": False, "desc": "高額療養費と難病助成を組み合わせた実質負担額算出"},
                    {"phase": "Phase 5", "title": "群発頭痛・激痛期対処と在宅酸素手配マニュアル", "done": False, "desc": "群発期の予防薬スケジュールと酸素濃縮器導入ノウハウ"},
                    {"phase": "Phase 6", "title": "医師面談スムーズ化シートの提供", "done": False, "desc": "診察時間で症状変化を的確に伝えるレポート生成"}
                ]
            },
            {
                "id": "ai-hems",
                "name": "でんきラボ",
                "shortName": "でんき",
                "color": "#0f766e",
                "icon": "⚡",
                "mission": "ニチコン14.9kWh蓄電池とECHONET LiteによるJIT深夜充電OSで、年間電気代30万円削減と買電ゼロ化を実現する",
                "url": "https://ai-living-lab.pages.dev/divisions/ai-hems",
                "features": ["JIT深夜充電アルゴリズム", "ECHONET Lite直接制御", "Wi-SUN Bルート瞬時電力", "卒FIT自家消費最適化"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "ニチコンTCP 3610＆HEMSプロトコル解析", "done": True, "desc": "ECHONET Lite仕様に基づき直接制御コード構築完了"},
                    {"phase": "Phase 2", "title": "IP自動追従＆復旧ボタン実装", "done": True, "desc": "ネットワーク変動時の自動復旧とUIボタン配備完了"},
                    {"phase": "Phase 3", "title": "JIT深夜充電アルゴリズム本番稼働", "done": True, "desc": "深夜16.3円帯に翌朝太陽光余剰を見越した最適充電"},
                    {"phase": "Phase 4", "title": "卒FIT売電終了後のエコキュート昼間沸き上げシフト", "done": False, "desc": "余剰電力をエコキュートに振り向け買電ゼロ化"},
                    {"phase": "Phase 5", "title": "年間電気代30万円削減の実測インフォグラフィック", "done": False, "desc": "買電・売電・蓄電池稼働実績を毎月自動図解化"},
                    {"phase": "Phase 6", "title": "停電時自立運転全負荷切り替えガイダンス", "done": False, "desc": "非常時のIH・エコキュート・空調の負荷管理ガイド"}
                ]
            },
            {
                "id": "motor-paper",
                "name": "モータ研究ラボ",
                "shortName": "モータ",
                "color": "#334155",
                "icon": "⚙️",
                "mission": "EV駆動用IPMSM・SynRMおよびSiCインバータに関する国内外の最新学術論文を自律収集・精読・技術解説する",
                "url": self._motor_workbench_url(),
                "localOnly": True,
                "features": ["ArXiv・IEEE論文自律探索", "高調波鉄損・サージ解析", "希土類フリーモータ動向", "自動入稿(承認不要)"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "1,664件メタデータDB化 & NAS連携", "done": True, "desc": "NAS内PDF全文インデックスとPort 8520配備完了"},
                    {"phase": "Phase 2", "title": "モータ技術用語体系・損失低減タクソノミ構築", "done": True, "desc": "IPMSM, SynRM, WF-FSMの専門用語マッピング辞書完成"},
                    {"phase": "Phase 3", "title": "承認不要 自律即時パブリッシング稼働", "done": True, "desc": "ArXiv・IEEE論文の自動探索・精読・自動公開確立"},
                    {"phase": "Phase 4", "title": "巻線界磁同期機（WF-FSM）深層サーベイ公開", "done": False, "desc": "ステータ界磁・回転子界磁のトルク密度向上論文解説"},
                    {"phase": "Phase 5", "title": "SiCインバータ高dv/dtサージ電圧抑制の数理解析", "done": False, "desc": "高スイッチング周波数化に伴うモータ巻線絶縁設計"},
                    {"phase": "Phase 6", "title": "効率マップ・磁気回路比較ビューアのWeb統合", "done": False, "desc": "論文中の効率等高線・トルクリプル波形をインタラクティブ表示"}
                ]
            },
            {
                "id": "hobby-labs",
                "name": "ウルトラマンラボ",
                "shortName": "ウルトラマン",
                "color": "#dc2626",
                "icon": "👾",
                "mission": "ウルトラマンソフビ（怪獣・ヒーローシリーズ）の精巧な造形美解析およびウルトラマンカードゲーム（UCG）の環境攻略",
                "url": "https://ai-living-lab.pages.dev/divisions/hobby-labs",
                "features": ["怪獣ソフビ造形・塗装解析", "UCGカードゲーム環境攻略", "コレクション保護・展示術", "昭和・平成・令和ソフビ変遷"],
                "roadmap": [
                    {"phase": "Phase 1", "title": "カード検索ツール & ソフビ造形アーカイブ公開", "done": True, "desc": "UCG高速検索エンジンと初期ソフビ造形レビュー配備完了"},
                    {"phase": "Phase 2", "title": "特撮ホビーから「ウルトラマン」へ専門改称", "done": True, "desc": "ソフビ＆カードゲーム特化のラボのリブランディング完了"},
                    {"phase": "Phase 3", "title": "UCG最新ブースター環境デッキ（ティガ軸）分析", "done": False, "desc": "大会上位入賞デッキのテンポアドバンテージとプレイング公開"},
                    {"phase": "Phase 4", "title": "歴代怪獣ソフビ（旧800 vs 現500）金型進化比較", "done": False, "desc": "縮小化に伴う造形ディテール・塗装省略とプロップ再現度検証"},
                    {"phase": "Phase 5", "title": "ソフビ紫外線退色防止＆アクリルケース展示ガイド", "done": False, "desc": "退色・可塑剤ブリードを防ぐ最適な保管環境設計"},
                    {"phase": "Phase 6", "title": "スマホカメラによるUCGデッキ画像認識・一括リスト化", "done": False, "desc": "実物カード写真からデッキレシピを即座にデジタル化"}
                ]
            }
        ]
        return {"status": "ok", "divisions": divisions}

    # /api/file で読んでよいルート（これ以外は 403）。運営認証情報や .git は絶対に読ませない。
    READABLE_ROOTS = ("pipeline/", "dashboard/", "01_content_scout/", "02_production/", "content/", "tools/")
    FORBIDDEN_PARTS = ("config/", "credentials", ".git/", ".dev.vars", ".env", "secret",
                       "approvals_state", "hud_audit")
    ALLOWED_EDIT_EXTS = {".md", ".json", ".txt", ".html", ".svg", ".csv"}

    @staticmethod
    def _verified_ssl_ctx() -> ssl.SSLContext:
        try:
            import certifi
            return ssl.create_default_context(cafile=certifi.where())
        except Exception:
            return ssl.create_default_context()

    @classmethod
    def _resolve_safe_path(cls, filepath: str, allowed_roots=None, allowed_exts=None, forbid_parts: bool = True) -> Path | None:
        if not filepath or not isinstance(filepath, str) or filepath.startswith("-"):
            return None
        try:
            p = Path(filepath).resolve()
        except Exception:
            return None
        roots = [r.resolve() for r in (allowed_roots or (BASE_DIR, REPO_ROOT))]
        rel_matched = None
        for r in roots:
            try:
                rel_matched = p.relative_to(r)
                break
            except ValueError:
                continue
        if rel_matched is None:
            return None
        if forbid_parts:
            rel_str = str(rel_matched).replace("\\", "/").lower()
            if any(part in rel_str for part in cls.FORBIDDEN_PARTS):
                return None
            if any(part.startswith(".") for part in rel_matched.parts):
                return None
        if allowed_exts is not None and p.suffix.lower() not in allowed_exts:
            return None
        return p

    def serve_file_content(self, filepath):
        p = Path(filepath)
        if not p.exists():
            self.send_json_response({"error": "File not found"}, status=404)
            return
        try:
            rel = str(p.resolve().relative_to(BASE_DIR.resolve()))
        except ValueError:
            self.send_json_response({"error": "対象がルート外です"}, status=403)
            return
        low = rel.lower()
        if any(part in low for part in self.FORBIDDEN_PARTS) or not rel.startswith(self.READABLE_ROOTS):
            self.send_json_response({"error": "このパスは読み取り許可されていません"}, status=403)
            return
        if p.suffix not in (".md", ".json", ".txt", ".svg", ".csv"):
            self.send_json_response({"error": "許可された拡張子ではありません"}, status=403)
            return
        with open(p, "r", encoding="utf-8") as f:
            content = f.read()
        self.send_json_response({"path": rel, "content": content})

    def send_json_response(self, data, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        # ローカル専用HUD。野良ページ経由で読ませない（CORSを開かない）
        origin = self.headers.get("Origin", "")
        allowed_origins = {"http://100.86.91.70:8899", "http://192.168.2.11:8899", "http://127.0.0.1:8899", "http://localhost:8899", "http://192.168.2.100:8899"}
        self.send_header("Access-Control-Allow-Origin", origin if origin in allowed_origins else "http://100.86.91.70:8899")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-HUD-Rev", HUD_REV)
        self.end_headers()
        self.wfile.write(json.dumps(data, ensure_ascii=False).encode("utf-8"))

def start_weekly_strategy_scheduler():
    """
    NAS Docker コンテナ内自律スケジューラ
    毎週月曜日 06:00 (JST) に事業戦略部（GA4週次バッチ）を自動実行する
    """
    def loop():
        global IS_PIPELINE_TICKING
        last_executed_day = None
        last_tick_ts = time.time()
        day_tick_sec = int(os.environ.get("HUD_DAY_TICK_SEC", "180"))
        night_tick_sec = int(os.environ.get("HUD_NIGHT_TICK_SEC", "1800"))
        while True:
            try:
                now = datetime.datetime.now()
                now_ts = time.time()
                quiet_now = workload_policy.is_quiet_hours()
                has_backlog = bool(
                    (PIPELINE_PENDING.exists() and any(PIPELINE_PENDING.glob("*.json")))
                    or (PIPELINE_IDEAS.exists() and any(PIPELINE_IDEAS.glob("*.md")))
                )
                interval_sec = night_tick_sec if quiet_now else (day_tick_sec if has_backlog else 900)
                # 昼間に滞留があれば高頻度(既定3分)で次タスクを供給し、GPUアイドル時間を最小化する
                if now_ts - last_tick_ts >= interval_sec:
                    last_tick_ts = now_ts
                    tick_script = BASE_DIR / "scripts" / "autonomous_pipeline_tick.py"
                    if tick_script.exists():
                        with PIPELINE_LOCK:
                            already_running = IS_PIPELINE_TICKING or IS_PUBLISHING
                            if not already_running:
                                IS_PIPELINE_TICKING = True
                        if not already_running:
                            try:
                                lim = "2" if quiet_now else "4"
                                subprocess.run([sys.executable, str(tick_script), "--promote-limit", lim, "--approve-limit", lim], check=False)
                            finally:
                                with PIPELINE_LOCK:
                                    IS_PIPELINE_TICKING = False
                # 毎週月曜日 (weekday() == 0) の朝 06:00
                today_str = now.strftime("%Y-%m-%d")
                if now.weekday() == 0 and now.hour == 6 and now.minute == 0:
                    if last_executed_day != today_str:
                        last_executed_day = today_str
                        print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] 自律スケジューラ発火: 事業戦略部 GA4週次バッチを実行します")
                        strat_engine = BASE_DIR / "00_strategy_ops" / "ga4_strategy_engine.py"
                        if strat_engine.exists():
                            subprocess.run([sys.executable, str(strat_engine)], check=False)
            except Exception as e:
                print(f"[!] スケジューラ例外: {e}")
            time.sleep(30)

    t = threading.Thread(target=loop, daemon=True, name="WeeklyStrategyScheduler")
    t.start()
    print("[+] 自律スケジューラ起動: 毎週月曜 06:00 JST 自動分析待機中")

def run():
    load_approvals()
    PIPELINE_TRASH.mkdir(parents=True, exist_ok=True)
    # 「消したのに再出現」したものを起動時にゴミ箱へ退避（復元可能・ログあり）。
    # 無効化する場合のみ HUD_NO_RECONCILE=1 を渡す。
    if os.environ.get("HUD_NO_RECONCILE", "").strip() not in ("1", "true"):
        try:
            res = reconcile_pipeline(dry_run=False)
            if res["purged"]:
                print(f"[+] 起動時整合: 重複 {len(res['purged'])} 件をゴミ箱へ退避しました")
                for p in res["purged"][:12]:
                    print(f"      - [{p['stage']}] {p['title']} ({', '.join(p['why'])})")
        except Exception as exc:  # noqa: BLE001
            print(f"[!] 起動時整合をスキップ: {exc}")
    if os.environ.get("HUD_NO_SCHEDULER", "").strip() not in ("1", "true"):
        start_weekly_strategy_scheduler()
    os.chdir(str(BASE_DIR / "dashboard"))
    server_address = ("", PORT)
    httpd = ThreadingHTTPServer(server_address, AICompanyHandler)
    print(f"=====================================================")
    print(f" Antigravity AIカンパニー 管理ダッシュボード起動中")
    print(f" URL: http://localhost:{PORT}")
    print(f" 母艦ディレクトリ: {BASE_DIR}")
    print(f"=====================================================")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[!] サーバー停止")
        httpd.server_close()

if __name__ == "__main__":
    run()
