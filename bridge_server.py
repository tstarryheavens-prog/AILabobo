import asyncio
import hashlib
import hmac
import os
import json
import re
import secrets
import signal
import subprocess
import uuid
from pathlib import Path
from typing import Dict
from fastapi import FastAPI, HTTPException, Request, Depends, Header
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

app = FastAPI(title="Gemini Hydrogen + 2-Tier Local LLM Dev Bridge")

# デフォルトバインドを 192.168.2.22:8899 に設定
BIND_HOST = os.getenv("BRIDGE_HOST", "192.168.2.22")
BIND_PORT = int(os.getenv("BRIDGE_PORT", "8899"))
AUTH_TOKEN = os.getenv("BRIDGE_AUTH_TOKEN") or secrets.token_urlsafe(24)

GITHUB_WEBHOOK_SECRET = os.getenv("GITHUB_WEBHOOK_SECRET", "")
WEBHOOK_WORKSPACE_ROOT = Path(os.getenv("WEBHOOK_WORKSPACE_ROOT", "./workspaces")).resolve()
TRIGGER_LABEL = os.getenv("GITHUB_TRIGGER_LABEL", "ai-autofix")

security = HTTPBearer(auto_error=False)
ACTIVE_PROCESSES: Dict[str, asyncio.subprocess.Process] = {}
REPO_LOCKS: Dict[str, asyncio.Lock] = {}

def verify_token(
    request: Request,
    credentials: HTTPAuthorizationCredentials = Depends(security)
) -> str:
    provided_token = ""
    if credentials and credentials.scheme.lower() == "bearer":
        provided_token = credentials.credentials
    elif "token" in request.query_params:
        provided_token = request.query_params["token"]

    if not provided_token or not secrets.compare_digest(provided_token, AUTH_TOKEN):
        raise HTTPException(status_code=401, detail="認証エラー: 有効な BRIDGE_AUTH_TOKEN が必要です。")
    return provided_token

class ExecRequest(BaseModel):
    mode: str  # "gemini_cli" or "adk_pipeline"
    hydrogen_model: str = "gemini-hydrogen"
    primary_local_model: str = "openai/qwen2.5-coder:14b"
    primary_local_api_base: str = "http://127.0.0.1:11434/v1"
    secondary_local_model: str = "openai/qwen2.5-coder:7b"
    secondary_local_api_base: str = "http://127.0.0.1:11435/v1"
    prompt: str
    output_dir: str = "./generated"
    module_name: str = "solution"
    target_file: str = ""
    test_file: str = ""
    repo_dir: str = ""
    repo_url: str = ""
    branch: str = ""
    create_pr: bool = False
    yolo: bool = True

@app.get("/", response_class=HTMLResponse)
async def serve_frontend():
    html_path = Path(__file__).parent / "adk_bridge.html"
    if not html_path.exists():
        html_path = Path(__file__).parent / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>adk_bridge.html が見つかりません</h1>", status_code=404)
    return HTMLResponse(html_path.read_text(encoding="utf-8"))

@app.post("/api/bridge/run")
@app.post("/api/run")
async def run_task(req: ExecRequest, _: str = Depends(verify_token)):
    if not req.prompt.strip():
        raise HTTPException(status_code=400, detail="プロンプトが空です。")

    if req.mode == "gemini_cli":
        prompt_text = f"対象ファイル: {req.target_file}\n{req.prompt}" if req.target_file.strip() else req.prompt
        cmd = ["gemini", "-m", req.hydrogen_model, "-p", prompt_text]
        if req.yolo:
            cmd.append("-y")
    elif req.mode == "adk_pipeline":
        cmd = [
            "python3", "run_pipeline.py",
            req.prompt,
            "--output-dir", req.output_dir,
            "--module-name", req.module_name
        ]
        if req.target_file.strip():
            cmd.extend(["--target-file", req.target_file.strip()])
        if req.test_file.strip():
            cmd.extend(["--test-file", req.test_file.strip()])
        if req.repo_dir.strip():
            cmd.extend(["--repo-dir", req.repo_dir.strip()])
        if req.repo_url.strip():
            cmd.extend(["--repo-url", req.repo_url.strip()])
        if req.branch.strip():
            cmd.extend(["--branch", req.branch.strip()])
        if req.create_pr:
            cmd.append("--create-pr")
    else:
        raise HTTPException(status_code=400, detail="不正な実行モードです。")

    task_id = str(uuid.uuid4())
    env = os.environ.copy()
    env["ADK_ARCHITECT_MODEL"] = req.hydrogen_model
    env["ADK_PRIMARY_LOCAL_MODEL"] = req.primary_local_model
    env["ADK_PRIMARY_LOCAL_BASE"] = req.primary_local_api_base
    env["ADK_SECONDARY_LOCAL_MODEL"] = req.secondary_local_model
    env["ADK_SECONDARY_LOCAL_BASE"] = req.secondary_local_api_base

    async def event_stream():
        cmd_str = " ".join(cmd)
        yield f"data: {json.dumps({'type': 'started', 'task_id': task_id})}\n\n"
        yield f"data: {json.dumps({'type': 'info', 'text': f'実行コマンド: {cmd_str}'})}\n\n"

        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=True
            )
            ACTIVE_PROCESSES[task_id] = process

            assert process.stdout is not None
            while True:
                line = await process.stdout.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").rstrip("\r\n")
                yield f"data: {json.dumps({'type': 'log', 'text': decoded})}\n\n"

            return_code = await process.wait()
            yield f"data: {json.dumps({'type': 'done', 'code': return_code})}\n\n"

        except FileNotFoundError:
            yield f"data: {json.dumps({'type': 'error', 'text': f'コマンドが見つかりません: {cmd[0]}'})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'text': str(e)})}\n\n"
        finally:
            ACTIVE_PROCESSES.pop(task_id, None)

    return StreamingResponse(event_stream(), media_type="text/event-stream")

@app.post("/api/bridge/cancel/{task_id}")
@app.post("/api/cancel/{task_id}")
async def cancel_task(task_id: str, _: str = Depends(verify_token)):
    process = ACTIVE_PROCESSES.get(task_id)
    if not process or process.returncode is not None:
        ACTIVE_PROCESSES.pop(task_id, None)
        return {"status": "already_finished", "task_id": task_id}

    try:
        pgid = os.getpgid(process.pid)
        os.killpg(pgid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
            kill_method = "SIGTERM"
        except asyncio.TimeoutError:
            os.killpg(pgid, signal.SIGKILL)
            await process.wait()
            kill_method = "SIGKILL"
        return {"status": "cancelled", "method": kill_method, "task_id": task_id}
    except ProcessLookupError:
        return {"status": "already_finished", "task_id": task_id}
    finally:
        ACTIVE_PROCESSES.pop(task_id, None)

@app.get("/api/bridge/files")
@app.get("/api/files")
async def read_generated_files(
    output_dir: str = "./generated",
    module_name: str = "solution",
    target_file: str = "",
    test_file: str = "",
    repo_dir: str = "",
    _: str = Depends(verify_token)
):
    repo_base = Path(repo_dir.strip()) if repo_dir.strip() else None

    if target_file.strip():
        t_path = Path(target_file.strip())
        code_file = (repo_base / t_path) if (repo_base and not t_path.is_absolute()) else t_path
        if test_file.strip():
            tst_p = Path(test_file.strip())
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

    return {
        "code": code_file.read_text(encoding="utf-8") if code_file.exists() else "",
        "test": tst_file.read_text(encoding="utf-8") if tst_file.exists() else "",
        "diff": diff_file.read_text(encoding="utf-8") if diff_file.exists() else ""
    }

def _verify_github_signature(raw_body: bytes, signature_header: str) -> None:
    if not GITHUB_WEBHOOK_SECRET:
        raise HTTPException(status_code=500, detail="GITHUB_WEBHOOK_SECRET が未設定です。")
    if not signature_header or not signature_header.startswith("sha256="):
        raise HTTPException(status_code=401, detail="X-Hub-Signature-256 が不正です。")

    expected_sig = "sha256=" + hmac.new(
        GITHUB_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(expected_sig, signature_header):
        raise HTTPException(status_code=401, detail="Webhook 署名検証に失敗しました。")

def _extract_target_paths(issue_body: str) -> tuple[str, str]:
    target_match = re.search(r"(?:target|file)\s*:\s*`?([a-zA-Z0-9_./\-]+\.py)`?", issue_body, re.IGNORECASE)
    test_match = re.search(r"test\s*:\s*`?([a-zA-Z0-9_./\-]+\.py)`?", issue_body, re.IGNORECASE)
    return (target_match.group(1) if target_match else ""), (test_match.group(1) if test_match else "")

def _post_issue_comment(repo_dir: Path, issue_number: int, message: str) -> None:
    if repo_dir.exists():
        subprocess.run(
            ["gh", "issue", "comment", str(issue_number), "--body", message],
            cwd=str(repo_dir), capture_output=True, text=True
        )

async def _run_autofix_background(
    repo_full_name: str,
    repo_clone_url: str,
    issue_number: int,
    issue_title: str,
    issue_body: str
) -> None:
    lock = REPO_LOCKS.setdefault(repo_full_name, asyncio.Lock())
    async with lock:
        repo_dir = WEBHOOK_WORKSPACE_ROOT / repo_full_name.replace("/", "__")
        branch_name = f"ai/issue-{issue_number}"
        target_file, test_file = _extract_target_paths(issue_body)

        prompt = (
            f"GitHub Issue #{issue_number}: {issue_title}\n\n"
            f"【Issue 詳細】\n{issue_body}\n\n"
            f"※ 修正完了後、PR本文に `Closes #{issue_number}` を含めてください。"
        )

        cmd = [
            "python3", "run_pipeline.py",
            prompt,
            "--repo-dir", str(repo_dir),
            "--repo-url", repo_clone_url,
            "--branch", branch_name,
            "--create-pr"
        ]
        if target_file:
            cmd.extend(["--target-file", target_file])
        if test_file:
            cmd.extend(["--test-file", test_file])

        env = os.environ.copy()
        env.setdefault("ADK_ARCHITECT_MODEL", "gemini-hydrogen")

        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env
        )
        stdout_bytes, _ = await process.communicate()
        output_log = stdout_bytes.decode("utf-8", errors="replace")

        pr_match = re.search(r"GitHub PR URL\s*:\s*(https://\S+)", output_log)
        pr_url = pr_match.group(1) if pr_match else ""

        if process.returncode == 0 and pr_url:
            comment = (
                f"🤖 **AI 自動修正パイプライン完了（Gemini Hydrogen + Local LLM）**\n\n"
                f"- **Pull Request:** {pr_url}\n"
                f"- **作業ブランチ:** `{branch_name}`"
            )
            _post_issue_comment(repo_dir, issue_number, comment)
        else:
            comment = (
                f"⚠️ **AI 自動修正パイプラインエラー（終了コード: {process.returncode}）**\n\n"
                f"```\n{output_log[-1200:]}\n```"
            )
            _post_issue_comment(repo_dir, issue_number, comment)

@app.post("/api/webhook/github")
async def github_webhook_receiver(
    request: Request,
    x_github_event: str = Header(default=""),
    x_hub_signature_256: str = Header(default="")
):
    raw_body = await request.body()
    _verify_github_signature(raw_body, x_hub_signature_256)

    if x_github_event == "ping":
        return {"status": "pong"}
    if x_github_event != "issues":
        return {"status": "ignored", "reason": f"unsupported event: {x_github_event}"}

    payload = json.loads(raw_body.decode("utf-8"))
    action = payload.get("action", "")
    label_name = (payload.get("label") or {}).get("name", "")

    if action != "labeled" or label_name != TRIGGER_LABEL:
        return {"status": "ignored", "action": action, "label": label_name}

    issue = payload.get("issue") or {}
    repo = payload.get("repository") or {}
    issue_number = issue.get("number")
    repo_clone_url = repo.get("clone_url", "")

    if not issue_number or not repo_clone_url:
        raise HTTPException(status_code=400, detail="Issue 番号またはリポジトリURLが取得できません。")

    asyncio.create_task(
        _run_autofix_background(
            repo_full_name=repo.get("full_name", ""),
            repo_clone_url=repo_clone_url,
            issue_number=issue_number,
            issue_title=issue.get("title", ""),
            issue_body=issue.get("body") or ""
        )
    )
    return {"status": "accepted", "issue": issue_number, "trigger_label": label_name}

if __name__ == "__main__":
    import uvicorn
    print("=" * 60)
    print(f"サーバー起動: http://{BIND_HOST}:{BIND_PORT}")
    print(f"アクセス用トークン: {AUTH_TOKEN}")
    print(f"アクセスURL: http://{BIND_HOST}:{BIND_PORT}/?token={AUTH_TOKEN}")
    print("=" * 60)
    uvicorn.run(app, host=BIND_HOST, port=BIND_PORT)
