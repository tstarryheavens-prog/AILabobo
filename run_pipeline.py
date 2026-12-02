import asyncio
import argparse
import difflib
import os
import pathlib as _pl
_ef = _pl.Path(__file__).resolve().parent / ".env"
if _ef.exists():
    for _l in _ef.read_text(encoding="utf-8", errors="ignore").splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1)
            if _v.strip():
                os.environ[_k.strip()] = _v.strip().strip('"').strip("'")
os.environ.setdefault("GEMINI_API_KEY", "local-adk-dummy-key")
if os.environ.get("HYDROGEN_MODEL") in ("", "auto", None):
    os.environ["HYDROGEN_MODEL"] = "gemini-2.5-flash"
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from google.genai import types
from google.adk.runners import InMemoryRunner

APP_NAME = "coding_agent_team"
USER_ID = "local_dev_user"

def _strip_code_fences(text: str) -> str:
    return re.sub(r"^```[a-zA-Z]*\n|```$", "", text.strip(), flags=re.MULTILINE).strip()

def _run_git(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True)
    if check and result.returncode != 0:
        raise RuntimeError(f"コマンド失敗 ({' '.join(args)}):\n{result.stderr.strip() or result.stdout.strip()}")
    return result

def prepare_git_workspace(repo_dir: str, repo_url: str, branch_name: str) -> tuple[Path, str]:
    repo_path = Path(repo_dir).resolve()

    if not repo_path.exists() or not (repo_path / ".git").exists():
        if not repo_url:
            raise RuntimeError(f"リポジトリが存在せず、--repo-url も未指定です: {repo_path}")
        repo_path.parent.mkdir(parents=True, exist_ok=True)
        print(f"[Git] クローン実行中: {repo_url} -> {repo_path}")
        subprocess.run(["git", "clone", repo_url, str(repo_path)], check=True)
    else:
        print(f"[Git] リポジトリ最新化中: {repo_path}")
        _run_git(["git", "fetch", "origin"], cwd=repo_path)
        default_branch = "main"
        head_ref = _run_git(["git", "symbolic-ref", "refs/remotes/origin/HEAD"], cwd=repo_path, check=False)
        if head_ref.returncode == 0 and head_ref.stdout.strip():
            default_branch = head_ref.stdout.strip().split("/")[-1]
        _run_git(["git", "checkout", default_branch], cwd=repo_path, check=False)
        _run_git(["git", "pull", "origin", default_branch], cwd=repo_path, check=False)

    target_branch = branch_name.strip() or f"ai/task-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    chk = _run_git(["git", "rev-parse", "--verify", target_branch], cwd=repo_path, check=False)
    if chk.returncode == 0:
        _run_git(["git", "checkout", target_branch], cwd=repo_path)
    else:
        _run_git(["git", "checkout", "-b", target_branch], cwd=repo_path)

    print(f"[Git] 作業ブランチ準備完了: {target_branch}")
    return repo_path, target_branch

def commit_and_create_pr(
    repo_path: Path,
    branch_name: str,
    files_to_stage: list[Path],
    prompt: str,
    summary_spec: str,
    final_status: str,
    issues: list[str]
) -> str:
    rel_files = [str(f.relative_to(repo_path)) for f in files_to_stage if f.exists()]
    if not rel_files:
        raise RuntimeError("コミット対象のファイルが見つかりません。")

    _run_git(["git", "add", *rel_files], cwd=repo_path)

    diff_chk = _run_git(["git", "diff", "--cached", "--quiet"], cwd=repo_path, check=False)
    if diff_chk.returncode == 0:
        print("[Git] コミットすべき差分がないため PR 作成をスキップしました。")
        return ""

    short_title = prompt.replace("\n", " ")[:60]
    _run_git(["git", "commit", "-m", f"feat(ai): {short_title}"], cwd=repo_path)

    print(f"[Git] リモートへプッシュ中: origin {branch_name}")
    _run_git(["git", "push", "-u", "origin", branch_name], cwd=repo_path)

    issues_md = "\n".join(f"- {i}" for i in issues) if issues else "- 指摘事項なし（スキル基準クリア）"
    pr_body = (
        f"## 概要（要件・修正指示）\n{prompt}\n\n"
        f"## 設計・仕様サマリー（Gemini Hydrogen）\n{summary_spec}\n\n"
        f"## 自動検証・スキルレビュー結果\n"
        f"- **最終ステータス:** `{final_status}`\n"
        f"- **対象ファイル:** {', '.join(f'`{f}`' for f in rel_files)}\n\n"
        f"### レビューコメント\n{issues_md}\n"
    )

    print("[GitHub] Pull Request を作成中...")
    pr_res = _run_git(
        ["gh", "pr", "create", "--title", f"[AI] {short_title}", "--body", pr_body],
        cwd=repo_path,
        check=False
    )
    if pr_res.returncode == 0:
        pr_url = pr_res.stdout.strip()
        print(f"[GitHub] PR 作成完了: {pr_url}")
        return pr_url
    else:
        print(f"[GitHub 警告] gh pr create 失敗（Pushまでは完了）:\n{pr_res.stderr.strip()}")
        return ""

async def execute_and_save(
    prompt: str,
    output_dir: str = "./generated",
    module_name: str = "solution",
    target_file: str = "",
    test_file: str = "",
    repo_dir: str = "",
    repo_url: str = "",
    branch_name: str = "",
    create_pr: bool = False
) -> None:
    repo_path: Path | None = None
    active_branch = ""

    if repo_dir.strip():
        repo_path, active_branch = prepare_git_workspace(repo_dir.strip(), repo_url.strip(), branch_name)

    resolved_target = target_file.strip()
    resolved_test = test_file.strip()
    if repo_path and resolved_target and not Path(resolved_target).is_absolute():
        resolved_target = str(repo_path / resolved_target)
    if repo_path and resolved_test and not Path(resolved_test).is_absolute():
        resolved_test = str(repo_path / resolved_test)

    if resolved_target:
        os.environ["ADK_TARGET_FILE"] = resolved_target
    if resolved_test:
        os.environ["ADK_TEST_FILE"] = resolved_test

    from agent import root_agent

    runner = InMemoryRunner(agent=root_agent, app_name=APP_NAME)
    session = await runner.session_service.create_session(app_name=APP_NAME, user_id=USER_ID)
    user_message = types.Content(role="user", parts=[types.Part.from_text(text=prompt.replace("{", "{ ").replace("}", " }"))])

    print("=== ADK ハイブリッドパイプライン実行開始 ===")
    async for event in runner.run_async(
        user_id=USER_ID,
        session_id=session.id,
        new_message=user_message
    ):
        if event.content and event.content.parts:
            text_chunk = "".join(p.text for p in event.content.parts if p.text).strip()
            if text_chunk:
                preview = text_chunk.replace("\n", " ")[:120]
                print(f"[{event.author}] {preview}...")

    final_session = await runner.session_service.get_session(
        app_name=APP_NAME, user_id=USER_ID, session_id=session.id
    )
    state = final_session.state

    final_code = state.get("final_code", "")
    design_spec = state.get("design_spec") or {}
    summary_spec = design_spec.get("summary_spec", "") if isinstance(design_spec, dict) else ""
    raw_pytest_code = design_spec.get("pytest_code", "") if isinstance(design_spec, dict) else ""
    final_status = state.get("final_status", "UNKNOWN")
    review_result = state.get("review_result") or {}
    issues = review_result.get("issues", []) if isinstance(review_result, dict) else []

    if not final_code:
        _cur = final_session.state.get("current_code")
        if isinstance(_cur, dict):
            final_code = _cur.get("python_code", "")
        elif isinstance(_cur, str):
            try:
                final_code = json.loads(_cur).get("python_code", _cur)
            except Exception:
                final_code = _cur
    if not final_code:
        raise RuntimeError("パイプラインは終了しましたが、state['final_code'] が空です。")

    clean_final_code = _strip_code_fences(final_code) + "\n"
    clean_test_code = _strip_code_fences(raw_pytest_code)

    if resolved_target:
        code_path = Path(resolved_target)
        code_path.parent.mkdir(parents=True, exist_ok=True)
        resolved_module = code_path.stem

        old_code = ""
        if code_path.exists():
            old_code = code_path.read_text(encoding="utf-8")
            if not repo_path:
                backup_path = code_path.with_suffix(code_path.suffix + ".bak")
                shutil.copy2(code_path, backup_path)

        test_path = Path(resolved_test) if resolved_test else (code_path.parent / f"test_{code_path.name}")
        diff_path = code_path.with_suffix(code_path.suffix + ".diff")
    else:
        base_out = (repo_path / output_dir) if (repo_path and not Path(output_dir).is_absolute()) else Path(output_dir)
        base_out.mkdir(parents=True, exist_ok=True)
        resolved_module = module_name
        code_path = base_out / f"{module_name}.py"
        test_path = base_out / f"test_{module_name}.py"
        diff_path = base_out / f"{module_name}.py.diff"
        old_code = ""

    import_header = f"from {resolved_module} import *\n\n"
    if f"from {resolved_module}" in clean_test_code or f"import {resolved_module}" in clean_test_code:
        full_test_content = clean_test_code + "\n"
    else:
        full_test_content = import_header + clean_test_code + "\n"

    diff_lines = list(difflib.unified_diff(
        old_code.splitlines(keepends=True),
        clean_final_code.splitlines(keepends=True),
        fromfile=f"a/{code_path.name}",
        tofile=f"b/{code_path.name}"
    ))
    diff_text = "".join(diff_lines) if diff_lines else "# 差分なし\n"
    diff_path.write_text(diff_text, encoding="utf-8")

    code_path.write_text(clean_final_code, encoding="utf-8")
    test_path.write_text(full_test_content, encoding="utf-8")

    pr_url = ""
    if repo_path and create_pr:
        pr_url = commit_and_create_pr(
            repo_path=repo_path,
            branch_name=active_branch,
            files_to_stage=[code_path, test_path],
            prompt=prompt,
            summary_spec=summary_spec,
            final_status=final_status,
            issues=issues
        )

    print("\n=== 実行完了サマリー ===")
    print(f"最終ステータス : {final_status}")
    print(f"実装コード保存 : {code_path.resolve()}")
    print(f"テスト保存     : {test_path.resolve()}")
    if pr_url:
        print(f"GitHub PR URL  : {pr_url}")

def main() -> None:
    parser = argparse.ArgumentParser(description="GitHub連携 ADK ハイブリッド開発パイプライン")
    parser.add_argument("prompt", type=str, help="要件または修正指示プロンプト")
    parser.add_argument("-o", "--output-dir", type=str, default="./generated", help="新規作成時の保存先ディレクトリ")
    parser.add_argument("-m", "--module-name", type=str, default="solution", help="新規作成時のモジュール名")
    parser.add_argument("-t", "--target-file", type=str, default="", help="既存Pythonファイルのパス")
    parser.add_argument("--test-file", type=str, default="", help="既存テストファイルのパス")
    parser.add_argument("--repo-dir", type=str, default="", help="Gitリポジトリのローカルパス")
    parser.add_argument("--repo-url", type=str, default="", help="未クローン時のGitHubリポジトリURL")
    parser.add_argument("--branch", type=str, default="", help="作成する作業用ブランチ名")
    parser.add_argument("--create-pr", action="store_true", help="完了後に自動コミット・プッシュ・PR作成を実行する")
    args = parser.parse_args()

    asyncio.run(execute_and_save(
        prompt=args.prompt,
        output_dir=args.output_dir,
        module_name=args.module_name,
        target_file=args.target_file,
        test_file=args.test_file,
        repo_dir=args.repo_dir,
        repo_url=args.repo_url,
        branch_name=args.branch,
        create_pr=args.create_pr
    ))

if __name__ == "__main__":
    main()
