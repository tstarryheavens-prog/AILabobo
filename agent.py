import json
import sys
import subprocess
import tempfile
import os
if os.environ.get("HYDROGEN_MODEL") in ("", "auto", None):
    os.environ["HYDROGEN_MODEL"] = "gemini-2.5-flash"
import re
from pathlib import Path
from typing import Optional, AsyncGenerator, List
from pydantic import BaseModel, Field
import litellm
from google import genai
from google.genai import types
from google.adk.agents import LlmAgent, BaseAgent, SequentialAgent, LoopAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.agents.callback_context import CallbackContext
from google.adk.events import Event, EventActions
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.models.lite_llm import LiteLlm

# ==========================================
# 0. SKILL.md & 既存ソースコードローダー
# ==========================================
def load_skill_markdown(skill_path: str) -> str:
    path = Path(skill_path)
    if not path.exists():
        return "可読性、エッジケース処理、型安全性、単一責任の原則に基づいて厳格にコードレビューを行ってください。"
    content = path.read_text(encoding="utf-8")
    content = re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, count=1, flags=re.DOTALL)
    return content.strip()

REVIEW_SKILL_CRITERIA = load_skill_markdown(".agent/skills/code-review/SKILL.md")

def load_existing_context() -> tuple[str, str, str]:
    target_path_str = os.getenv("ADK_TARGET_FILE", "").strip()
    test_path_str = os.getenv("ADK_TEST_FILE", "").strip()

    existing_code = ""
    existing_test = ""
    module_import_name = "solution"

    if target_path_str:
        t_path = Path(target_path_str)
        if t_path.exists():
            existing_code = t_path.read_text(encoding="utf-8")
            module_import_name = t_path.stem

    if test_path_str:
        tst_path = Path(test_path_str)
        if tst_path.exists():
            existing_test = tst_path.read_text(encoding="utf-8")
    elif target_path_str:
        auto_test = Path(target_path_str).parent / f"test_{Path(target_path_str).name}"
        if auto_test.exists():
            existing_test = auto_test.read_text(encoding="utf-8")

    return existing_code, existing_test, module_import_name

EXISTING_CODE, EXISTING_TEST, TARGET_MODULE_NAME = load_existing_context()

# ==========================================
# 1. Pydanticスキーマ定義
# ==========================================
class DesignSpec(BaseModel):
    summary_spec: str = Field(description="機能要件・バグ修正方針・エッジケースの簡潔な要約")
    implementation_prompt: str = Field(description="実装担当向けの具体的な変更箇所・関数シグネチャ・制約")
    pytest_code: str = Field(description="そのまま実行可能なPythonテストコード（Markdown記号なし）")

class CodeOutput(BaseModel):
    python_code: str = Field(description="実行可能な完全なPythonソースコード（省略や`...`は禁止、Markdown記号なし）")

class ReviewResult(BaseModel):
    approved: bool = Field(description="スキル基準をすべて満たし修正不要であれば True、改善点があれば False")
    issues: List[str] = Field(default_factory=list, description="指摘事項の簡潔な箇条書きリスト")
    refined_code: str = Field(
        default="",
        description="approved が False の場合のみ完全な修正版Pythonコード（Markdown記号なし）。True の場合は空文字。"
    )

# ==========================================
# 2. 3層モデル定義（Tier 0 -> Tier 1 -> Tier 2 Hydrogen）
# ==========================================
PRIMARY_LOCAL_MODEL = os.getenv("ADK_PRIMARY_LOCAL_MODEL", "openai/qwen3.8-flash-next")
PRIMARY_LOCAL_BASE = os.getenv("ADK_PRIMARY_LOCAL_BASE", "http://127.0.0.1:47832/v1")

SECONDARY_LOCAL_MODEL = os.getenv("ADK_SECONDARY_LOCAL_MODEL", "openai/phi-4")
SECONDARY_LOCAL_BASE = os.getenv("ADK_SECONDARY_LOCAL_BASE", "http://100.79.26.62:8080/v1")

HYDROGEN_MODEL = os.getenv("ADK_ARCHITECT_MODEL", "gemini-2.5-flash")
if not HYDROGEN_MODEL or HYDROGEN_MODEL == "auto":
    HYDROGEN_MODEL = "gemini-2.5-flash"

primary_worker_model = LiteLlm(
    model=PRIMARY_LOCAL_MODEL,
    api_base=PRIMARY_LOCAL_BASE,
    api_key="local-not-needed",
    timeout=45.0
)

try:
    fallback_genai_client = genai.Client()
except Exception:
    fallback_genai_client = None

# ==========================================
# 3. 2段階フォールバック & サーキットブレーカー
# ==========================================
async def _invoke_secondary_local(llm_request: LlmRequest) -> LlmResponse:
    messages = []
    if llm_request.config and llm_request.config.system_instruction:
        sys_inst = llm_request.config.system_instruction
        sys_text = sys_inst if isinstance(sys_inst, str) else "".join(
            p.text for p in getattr(sys_inst, "parts", []) if getattr(p, "text", None)
        )
        if sys_text:
            messages.append({"role": "system", "content": sys_text})

    for content in llm_request.contents or []:
        role = "assistant" if content.role == "model" else "user"
        text = "".join(p.text for p in (content.parts or []) if getattr(p, "text", None))
        if text:
            messages.append({"role": role, "content": text})

    completion_kwargs = {
        "model": SECONDARY_LOCAL_MODEL,
        "api_base": SECONDARY_LOCAL_BASE,
        "api_key": "local-not-needed",
        "messages": messages,
        "timeout": 45.0,
    }

    if llm_request.config and getattr(llm_request.config, "response_schema", None):
        schema_obj = llm_request.config.response_schema
        json_schema = (
            schema_obj.model_json_schema()
            if hasattr(schema_obj, "model_json_schema")
            else (schema_obj if isinstance(schema_obj, dict) else None)
        )
        if json_schema:
            completion_kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": getattr(schema_obj, "__name__", "structured_output"),
                    "schema": json_schema,
                    "strict": True
                }
            }

    resp = await litellm.acompletion(**completion_kwargs)
    output_text = resp.choices[0].message.content or ""
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part.from_text(text=output_text)]),
        turn_complete=True
    )

async def _invoke_hydrogen_fallback(llm_request: LlmRequest) -> LlmResponse:
    config_kwargs = {}
    if llm_request.config and llm_request.config.system_instruction:
        config_kwargs["system_instruction"] = llm_request.config.system_instruction
    if llm_request.config:
        if getattr(llm_request.config, "response_mime_type", None):
            config_kwargs["response_mime_type"] = llm_request.config.response_mime_type
        if getattr(llm_request.config, "response_schema", None):
            config_kwargs["response_schema"] = llm_request.config.response_schema

    gen_config = types.GenerateContentConfig(**config_kwargs) if config_kwargs else None
    response = await fallback_genai_client.aio.models.generate_content(
        model=HYDROGEN_MODEL,
        contents=llm_request.contents,
        config=gen_config
    )
    return LlmResponse(content=response.candidates[0].content, turn_complete=True)

async def route_by_healthy_tier(
    callback_context: CallbackContext,
    llm_request: LlmRequest
) -> Optional[LlmResponse]:
    tier = callback_context.state.get("llm_tier", 0)
    if tier == 1:
        try:
            return await _invoke_secondary_local(llm_request)
        except Exception:
            callback_context.state["llm_tier"] = 2
            return await _invoke_hydrogen_fallback(llm_request)
    if tier >= 2:
        return await _invoke_hydrogen_fallback(llm_request)
    return None

async def two_tier_fallback_on_error(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
    error: Exception
) -> Optional[LlmResponse]:
    callback_context.state["llm_tier"] = 1
    print(f"[Tier 0 -> Tier 1] {callback_context.agent_name} エラー ({type(error).__name__}) -> 予備ノードへ切替")
    try:
        return await _invoke_secondary_local(llm_request)
    except Exception as sec_err:
        callback_context.state["llm_tier"] = 2
        print(f"[Tier 1 -> Tier 2] 予備ノードも失敗 ({type(sec_err).__name__}) -> {HYDROGEN_MODEL} へ切替")
        return await _invoke_hydrogen_fallback(llm_request)

# ==========================================
# 4. 決定論的テスト実行 & 最終リグレッションゲート
# ==========================================
def _strip_code_fences(text: str) -> str:
    return re.sub(r"^```[a-zA-Z]*\n|```$", "", text.strip(), flags=re.MULTILINE).strip()

def _execute_pytest(raw_code: str, raw_test: str) -> tuple[bool, str]:
    clean_code = _strip_code_fences(raw_code)
    clean_test = _strip_code_fences(raw_test)

    with tempfile.TemporaryDirectory() as tmpdir:
        mod_name = TARGET_MODULE_NAME or "solution"
        target_path = os.path.join(tmpdir, f"{mod_name}.py")
        test_path = os.path.join(tmpdir, f"test_{mod_name}.py")

        with open(target_path, "w", encoding="utf-8") as f:
            f.write(clean_code)

        import_stmt = f"from {mod_name} import *\n"
        test_body = (
            clean_test
            if (f"from {mod_name}" in clean_test or f"import {mod_name}" in clean_test)
            else (import_stmt + clean_test)
        )
        with open(test_path, "w", encoding="utf-8") as f:
            f.write(test_body)

        result = subprocess.run(
            [sys.executable, "-m", "pytest", test_path, "--tb=short", "-q"],
            capture_output=True, text=True, timeout=15
        )

    if result.returncode == 0:
        return True, "ALL_TESTS_PASSED"
    error_log = (result.stdout + "\n" + result.stderr)[-1500:]
    return False, f"TEST_FAILED:\n{error_log}"

class DeterministicPytestAgent(BaseAgent):
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        code_obj = ctx.session.state.get("current_code") or {}
        spec_obj = ctx.session.state.get("design_spec") or {}
        raw_code = code_obj.get("python_code", "") if isinstance(code_obj, dict) else str(code_obj)
        raw_test = spec_obj.get("pytest_code", "") if isinstance(spec_obj, dict) else ""

        passed, msg = _execute_pytest(raw_code, raw_test)
        ctx.session.state["test_result"] = msg

        yield Event(
            author=self.name,
            content=types.Content(role="model", parts=[types.Part.from_text(text=msg)]),
            actions=EventActions(escalate=passed)
        )

class FinalRegressionGateAgent(BaseAgent):
    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        code_obj = ctx.session.state.get("current_code") or {}
        spec_obj = ctx.session.state.get("design_spec") or {}
        review_obj = ctx.session.state.get("review_result") or {}

        base_code = _strip_code_fences(
            code_obj.get("python_code", "") if isinstance(code_obj, dict) else str(code_obj)
        )
        raw_test = spec_obj.get("pytest_code", "") if isinstance(spec_obj, dict) else ""
        approved = review_obj.get("approved", True) if isinstance(review_obj, dict) else True
        refined_code = _strip_code_fences(
            review_obj.get("refined_code", "") if isinstance(review_obj, dict) else ""
        )

        if approved or not refined_code:
            ctx.session.state["final_code"] = base_code
            ctx.session.state["final_status"] = "APPROVED_WITHOUT_CHANGES"
            yield Event(
                author=self.name,
                content=types.Content(role="model", parts=[types.Part.from_text(text="【最終検証スキップ】レビュー合格のためコードを採用しました。")])
            )
            return

        passed, msg = _execute_pytest(refined_code, raw_test)
        if passed:
            ctx.session.state["final_code"] = refined_code
            ctx.session.state["final_status"] = "REFINED_AND_PASSED"
            summary = "【最終検証合格】レビュー修正版コードで全pytestが通過しました。"
        else:
            ctx.session.state["final_code"] = base_code
            ctx.session.state["final_status"] = "REFINED_FAILED_ROLLED_BACK"
            summary = f"【自動ロールバック】修正版がテストに失敗したため修正前の合格コードを維持しました。\n{msg}"

        yield Event(
            author=self.name,
            content=types.Content(role="model", parts=[types.Part.from_text(text=summary)])
        )

def skip_if_passed(callback_context: CallbackContext) -> Optional[types.Content]:
    if "ALL_TESTS_PASSED" in callback_context.state.get("test_result", ""):
        _cur = callback_context.state.get("current_code", "")
        _py = _cur.get("python_code", "") if isinstance(_cur, dict) else str(_cur)
        return types.Content(
            role="model",
            parts=[types.Part.from_text(text=json.dumps({"python_code": _py}))]
        )
    return None

# ==========================================
# 5. エージェント定義とパイプライン構築
# ==========================================
if EXISTING_CODE:
    spec_instruction = (
        "以下の【既存コード】と【既存テスト】に対するユーザーのバグ修正・リファクタリング要望を分析し、"
        "既存の公開インターフェースを壊さない修正仕様・実装指示・更新版pytestコードをJSONスキーマに従って生成してください。\n\n"
        f"【既存コード（{TARGET_MODULE_NAME}.py）】\n{EXISTING_CODE}\n\n"
        f"【既存テスト】\n{EXISTING_TEST or 'なし（新規作成してください）'}"
    )
    coder_base_context = f"【修正前の既存コード】\n{EXISTING_CODE}\n\n"
else:
    spec_instruction = (
        "ユーザーの要望を分析し、実装担当とテスト担当が迷わず作業できるよう、"
        "指定されたJSONスキーマに従って仕様要約・実装指示・pytest用テストコードを厳密に分離して生成してください。"
    )
    coder_base_context = ""

coder_base_context = coder_base_context.replace("{", "｛").replace("}", "｝")

spec_agent = LlmAgent(
    name="hydrogen_spec_architect",
    model=HYDROGEN_MODEL,
    instruction=lambda _ctx: spec_instruction,
    output_schema=DesignSpec,
    output_key="design_spec"
)

coder_agent = LlmAgent(
    name="local_coder",
    model=primary_worker_model,
    include_contents="none",
    before_model_callback=route_by_healthy_tier,
    on_model_error_callback=two_tier_fallback_on_error,
    instruction=(
        "以下の実装指示と直前のテスト結果をもとに、省略のない完全なPython実装コードを生成してください。"
        "出力は必ず指定されたJSONスキーマの `python_code` フィールドに純粋なコードのみを入れてください。\n\n"
        f"{coder_base_context}"
        "【実装指示】\n{design_spec.implementation_prompt}\n\n"
        "【前回の試行コード】\n{current_code.python_code?}\n\n"
        "【前回のテスト結果】\n{test_result?}"
    ),
    output_schema=CodeOutput,
    output_key="current_code"
)

pytest_runner_agent = DeterministicPytestAgent(name="deterministic_pytest_runner")

fix_loop = LoopAgent(
    name="local_tdd_fix_loop",
    sub_agents=[coder_agent, pytest_runner_agent],
    max_iterations=5
)

fallback_rescuer_agent = LlmAgent(
    name="hydrogen_fallback_rescuer",
    model=HYDROGEN_MODEL,
    include_contents="none",
    before_agent_callback=skip_if_passed,
    instruction=(
        "ローカルモデルによる修正ループでテストが通過しませんでした。"
        "以下の要件要約・実装指示・エラーログを確認し、完全に修正したPythonコードを `python_code` フィールドに出力してください。\n\n"
        "【要件要約】\n{design_spec.summary_spec}\n\n"
        "【実装指示】\n{design_spec.implementation_prompt}\n\n"
        "【未完成のコード】\n{current_code.python_code}\n\n"
        "【直近のエラーログ】\n{test_result}"
    ),
    output_schema=CodeOutput,
    output_key="current_code"
)

skill_reviewer_agent = LlmAgent(
    name="local_skill_reviewer",
    model=primary_worker_model,
    include_contents="none",
    before_model_callback=route_by_healthy_tier,
    on_model_error_callback=two_tier_fallback_on_error,
    instruction=(
        "あなたはシニアコードレビュアーです。以下の【レビュー基準（SKILL.md）】に厳格に従い、"
        "提示された実装コードをレビューしてください。\n\n"
        "【ルール】\n"
        "- 基準をすべて満たす場合は `approved: true` とし、`refined_code` は空文字にしてください。\n"
        "- 改善が必要な場合のみ `approved: false` とし、`issues` に問題点を列挙した上で、"
        "既存の機能やテスト仕様を壊さない完全な修正版コードを `refined_code` に出力してください。\n\n"
        f"【レビュー基準（SKILL.md）】\n{REVIEW_SKILL_CRITERIA}\n\n"
        "【要件要約】\n{design_spec.summary_spec}\n\n"
        "【レビュー対象コード】\n{current_code.python_code}"
    ),
    output_schema=ReviewResult,
    output_key="review_result"
)

final_regression_gate = FinalRegressionGateAgent(name="final_regression_gate")

root_agent = SequentialAgent(
    name="hydrogen_local_hybrid_pipeline",
    sub_agents=[
        spec_agent,
        fix_loop,
        fallback_rescuer_agent,
        skill_reviewer_agent,
        final_regression_gate
    ]
)
