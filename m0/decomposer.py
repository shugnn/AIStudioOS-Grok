"""Real task decomposer — replaces the always-empty skeleton.

Flow: build a prompt from the goal, ask the unified model adapter (role=manager)
for a decomposition, parse it into structured tasks, write each task as
proposed via the control plane. Key rules (design doc):

  - every task carries: goal, title, description, input path, delivery path,
    completion criteria, dependencies, estimated cost, allowed tools,
    idempotency key.
  - proposed only; approval goes through authorize (human).
  - EMPTY decomposition => DecomposeError, stop, never substitute a preset or
    hard-coded task list.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from control_plane.control_plane import ControlPlane

from m0.model_adapter import ModelAdapter, ModelUnavailable, sha256_text

REQUIRED_FIELDS = (
    "goal_ref", "title", "description", "input_path", "delivery_path",
    "completion_criteria", "depends_on", "estimated_cost_usd",
    "allowed_tools", "idempotency_key",
)


class DecomposeError(RuntimeError):
    pass


def build_prompt(goal: dict[str, Any], response_schema: dict[str, Any]) -> str:
    """Readable prompt sent to the manager model. No secrets."""
    lines = [
        "# 角色：指挥者（任务分解）",
        "",
        "目标：",
        f"- 标题：{goal.get('title', '')}",
        f"- 说明：{goal.get('description', '')}",
        "- 验收标准：",
    ]
    for c in goal.get("acceptance_criteria", []):
        lines.append(f"  - {c}")
    lines += [
        "",
        "请把该目标拆成可执行的任务。每条任务必须包含以下字段：",
    ]
    for f in REQUIRED_FIELDS:
        lines.append(f"- {f}")
    lines += [
        "",
        "规则：只提出、不批准、不执行；提出停在 proposed；预算不足走 blocked；",
        "不得用预置或硬编码任务列表；输出必须是 JSON 对象，键为 tasks（数组）。",
        "",
        "输出 schema（照此形状返回合法 JSON）：",
        json.dumps(response_schema, ensure_ascii=False, indent=2),
    ]
    return "\n".join(lines) + "\n"


def decompose(
    cp: ControlPlane,
    adapter: ModelAdapter,
    goal_id: str,
    prompt_path: Path,
    output_path: Path,
    response_schema: dict[str, Any],
    plan_path: Path,
) -> dict[str, Any]:
    goal = cp.get_goal(goal_id)
    if goal is None:
        raise DecomposeError(f"goal not found: {goal_id}")

    # Write the prompt to disk so the exact input is auditable.
    prompt_path = Path(prompt_path)
    prompt_path.parent.mkdir(parents=True, exist_ok=True)
    prompt_path.write_text(build_prompt(goal.to_dict(), response_schema), encoding="utf-8")

    try:
        text = adapter.call("manager", prompt_path, output_path)
    except ModelUnavailable as exc:
        raise DecomposeError(f"decomposition could not call model: {exc}") from exc

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise DecomposeError(f"model output is not valid JSON: {exc}") from exc

    tasks = data.get("tasks")
    if not isinstance(tasks, list) or len(tasks) == 0:
        # Empty decomposition is a hard failure. Do NOT fall back to presets.
        raise DecomposeError("decomposition returned empty task list; stop, no preset substitution")

    created: list[dict[str, Any]] = []
    for spec in tasks:
        missing = [f for f in REQUIRED_FIELDS if f not in spec]
        if missing:
            raise DecomposeError(f"task missing required fields {missing}: {spec.get('title')}")
        task = cp.propose_task(
            goal_id,
            title=spec["title"],
            description=spec["description"],
            proposed_by="model_decomposer",
            estimated_cost_usd=float(spec["estimated_cost_usd"]),
            idempotency_key=spec["idempotency_key"],
            goal_ref=spec["goal_ref"],
            input_path=spec["input_path"],
            delivery_path=spec["delivery_path"],
            completion_criteria=spec["completion_criteria"],
            depends_on=spec["depends_on"],
            allowed_tools=spec["allowed_tools"],
        )
        created.append({"id": task.id, "title": task.title, "status": task.status.value})

    # Human-readable plan & budget book (reviewable, versioned by hash).
    plan_path = Path(plan_path)
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_lines = [
        f"# 计划与预算书 · {goal.title}",
        "",
        f"- 目标 id：{goal_id}",
        "- 分解模型：" + adapter.model_id,
        f"- 提示 sha256：{sha256_text(prompt_path.read_text(encoding='utf-8'))}",
        "- 预算：¥0（calls=0，不新增付费）",
        "",
        "## 任务",
        "",
    ]
    for spec, c in zip(tasks, created):
        plan_lines += [
            f"### {c['id']} · {spec['title']}",
            f"- 所属目标：{spec['goal_ref']}",
            f"- 要做的事：{spec['description']}",
            f"- 输入路径：{spec['input_path']}",
            f"- 交付位置：{spec['delivery_path']}",
            f"- 完成条件：{spec['completion_criteria']}",
            f"- 依赖：{spec['depends_on']}",
            f"- 预估费用：¥{spec['estimated_cost_usd']}",
            f"- 允许工具：{spec['allowed_tools']}",
            f"- 幂等键：{spec['idempotency_key']}",
            "",
        ]
    plan_path.write_text("\n".join(plan_lines) + "\n", encoding="utf-8")

    return {"tasks": created, "raw": data, "prompt_sha256": sha256_text(prompt_path.read_text(encoding="utf-8"))}
