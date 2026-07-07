"""基于 HelloAgents SimpleAgent 的行程 Patch 编辑 Agent。"""

from __future__ import annotations

import json
import re
from typing import Any

from hello_agents import SimpleAgent

from ..models.schemas import PatchOperation, TripEditRequest, TripEditResponse, TripPlan
from ..services.llm_service import get_llm
from ..services.trip_patch_service import (
    apply_patch,
    normalize_patch,
    recalculate_budget,
    validate_patch,
    verify_plan,
)


PATCH_AGENT_PROMPT = """你是一个专业的旅行计划局部编辑 Agent。

你的任务：
根据用户的自然语言修改需求，对已有旅行计划生成一组小而可审计的 JSON Patch。

你必须遵守：
1. 只输出 JSON，不要输出 Markdown、解释、前后缀文本。
2. 顶层对象必须是 {"patch": [...]}。
3. patch 必须是 RFC6902 风格数组。
4. 支持的 op 只有 add、remove、replace。
5. 每条操作必须包含 op、path、reason。
6. add 和 replace 必须包含 value。
7. 不要重新生成整份旅行计划，只能局部修改。
8. 除非用户明确要求修改城市或日期，否则不要修改 /city、/start_date、/end_date。
9. 不要把任意一天的 attractions 删除到空数组。
10. 优先修改景点、酒店、餐饮、游览时长、单日描述、总体建议等局部字段。
11. 如果用户要求控制预算，优先替换高费用酒店、删除高票价景点或降低餐饮费用，不要只替换 /budget/total。

示例输出：
{
  "patch": [
    {
      "op": "remove",
      "path": "/days/0/attractions/1",
      "reason": "用户要求删除该景点。"
    },
    {
      "op": "replace",
      "path": "/days/1/description",
      "value": "第2天调整为更轻松的节奏。",
      "reason": "用户希望第二天轻松一点。"
    }
  ]
}
"""


class TripEditAgent:
    """旅行计划局部编辑 Agent。"""

    def __init__(self):
        """初始化行程编辑 Agent。"""
        print("🔄 开始初始化行程 Patch 编辑 Agent...")

        try:
            self.llm = get_llm()
            self.patch_agent = SimpleAgent(
                name="行程Patch编辑专家",
                llm=self.llm,
                system_prompt=PATCH_AGENT_PROMPT,
            )
            print("✅ 行程 Patch 编辑 Agent 初始化成功")

        except Exception as e:
            print(f"❌ 行程 Patch 编辑 Agent 初始化失败: {str(e)}")
            import traceback
            traceback.print_exc()
            raise

    def edit_trip(self, request: TripEditRequest) -> TripEditResponse:
        """生成、校验、应用并复核一次行程局部修改。"""
        try:
            print(f"\n{'='*60}")
            print("📝 开始生成行程 Patch...")
            print(f"城市: {request.current_plan.city}")
            print(f"用户需求: {request.user_instruction}")
            print(f"{'='*60}\n")

            patch = self._generate_patch(request)
            patch = self._sort_remove_operations(patch)
            print(f"生成 Patch: {json.dumps(patch, ensure_ascii=False)}")

            validation = validate_patch(request.current_plan, patch)
            if not validation.valid:
                print(f"⚠️ Patch 校验失败: {validation.issues}")
                return TripEditResponse(
                    success=False,
                    message="Patch 校验失败。",
                    patch=[PatchOperation(**operation) for operation in patch],
                    updated_plan=request.current_plan,
                    verification_report=validation,
                )

            updated_plan_dict = apply_patch(request.current_plan, patch)
            updated_plan_dict = recalculate_budget(updated_plan_dict)
            verification = verify_plan(updated_plan_dict)
            updated_plan = TripPlan(**updated_plan_dict)

            print(f"✅ 行程 Patch 应用完成,校验分: {verification.score}")
            return TripEditResponse(
                success=verification.valid,
                message="行程修改已应用。" if verification.valid else "行程修改存在校验问题。",
                patch=[PatchOperation(**operation) for operation in patch],
                updated_plan=updated_plan,
                verification_report=verification,
            )

        except Exception as e:
            print(f"❌ 行程 Patch 编辑失败: {str(e)}")
            import traceback
            traceback.print_exc()
            raise

    def _generate_patch(self, request: TripEditRequest) -> list[dict[str, Any]]:
        """优先使用 SimpleAgent 生成 patch，失败时使用规则兜底。"""
        try:
            query = self._build_patch_query(request)
            response = self.patch_agent.run(query)
            patch = self._parse_patch_response(response)
            if patch:
                return patch
            print("⚠️ Agent 未生成有效 patch，改用规则兜底")

        except Exception as exc:
            print(f"⚠️ Agent 生成 patch 失败，改用规则兜底: {exc}")

        return self._generate_patch_with_rules(request.current_plan, request.user_instruction)

    def _build_patch_query(self, request: TripEditRequest) -> str:
        """构造 Patch Agent 的用户输入。"""
        plan_json = json.dumps(request.current_plan.model_dump(mode="json"), ensure_ascii=False)
        return f"""请根据用户需求，为下面的旅行计划生成 JSON Patch。

当前旅行计划 JSON:
{plan_json}

用户修改需求:
{request.user_instruction}

请只返回 JSON，格式为:
{{"patch": [...]}}
"""

    def _parse_patch_response(self, response: str) -> list[dict[str, Any]]:
        """从 Agent 响应中解析 patch 数组。"""
        data = self._parse_json_object(response)
        patch = data.get("patch", [])
        if not isinstance(patch, list):
            raise ValueError("Agent 返回的 patch 不是数组。")
        return normalize_patch(patch)

    def _generate_patch_with_rules(self, plan: TripPlan, instruction: str) -> list[dict[str, Any]]:
        """基于简单规则生成兜底 patch，方便本地调试闭环。"""
        patch: list[dict[str, Any]] = []
        normalized_instruction = instruction.strip()

        if self._looks_like_delete_instruction(normalized_instruction):
            patch.extend(self._delete_attractions_by_name(plan, normalized_instruction))

        relaxed_day = self._extract_day_number(normalized_instruction)
        if relaxed_day is not None:
            patch.extend(self._make_day_relaxed(plan, relaxed_day))

        budget_limit = self._extract_budget_limit(normalized_instruction)
        if budget_limit is not None:
            patch.extend(self._reduce_obvious_costs(plan, budget_limit))

        if not patch:
            patch.append({
                "op": "replace",
                "path": "/overall_suggestions",
                "value": f"{plan.overall_suggestions}\n用户修改需求：{instruction}",
                "reason": "暂未识别出可安全自动执行的局部修改，先记录用户需求供人工复核。",
            })

        return normalize_patch(patch)

    def _delete_attractions_by_name(self, plan: TripPlan, instruction: str) -> list[dict[str, Any]]:
        """根据景点名称生成删除操作。"""
        operations: list[dict[str, Any]] = []
        for day_index, day in enumerate(plan.days):
            if len(day.attractions) <= 1:
                continue
            for attr_index, attraction in enumerate(day.attractions):
                if attraction.name and attraction.name in instruction:
                    operations.append({
                        "op": "remove",
                        "path": f"/days/{day_index}/attractions/{attr_index}",
                        "reason": f"用户要求删除{attraction.name}。",
                    })
        return operations

    def _make_day_relaxed(self, plan: TripPlan, day_number: int) -> list[dict[str, Any]]:
        """生成让指定天更轻松的兜底 patch。"""
        day_index = day_number - 1
        if day_index < 0 or day_index >= len(plan.days):
            return []

        day = plan.days[day_index]
        operations: list[dict[str, Any]] = []

        if len(day.attractions) > 1:
            operations.append({
                "op": "remove",
                "path": f"/days/{day_index}/attractions/{len(day.attractions) - 1}",
                "reason": f"通过删除最后一个景点，让第{day_number}天更轻松。",
            })

        operations.append({
            "op": "replace",
            "path": f"/days/{day_index}/description",
            "value": f"{day.description} 已调整为更轻松的节奏。",
            "reason": f"用户要求第{day_number}天更轻松。",
        })

        return operations

    def _reduce_obvious_costs(self, plan: TripPlan, budget_limit: int) -> list[dict[str, Any]]:
        """生成降低明显费用项的兜底 patch。"""
        operations: list[dict[str, Any]] = []
        current_total = plan.budget.total if plan.budget else 0
        if current_total and current_total <= budget_limit:
            return operations

        for day_index, day in enumerate(plan.days):
            if day.hotel and day.hotel.estimated_cost > 0:
                cheaper_hotel = day.hotel.model_dump(mode="json")
                cheaper_hotel["estimated_cost"] = max(0, int(day.hotel.estimated_cost * 0.75))
                cheaper_hotel["price_range"] = "已按预算下调"
                operations.append({
                    "op": "replace",
                    "path": f"/days/{day_index}/hotel",
                    "value": cheaper_hotel,
                    "reason": "下调酒店预估费用，以满足用户的预算控制需求。",
                })
                break

        return operations

    def _sort_remove_operations(self, patch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """同一列表内的 remove 按索引倒序排列，避免删除时索引漂移。"""
        def sort_key(operation: dict[str, Any]) -> tuple[str, int]:
            if operation.get("op") != "remove":
                return (operation.get("path", ""), -1)
            parts = operation.get("path", "").rstrip("/").split("/")
            parent = "/".join(parts[:-1])
            try:
                index = int(parts[-1])
            except (ValueError, IndexError):
                index = -1
            return (parent, -index)

        removes = [operation for operation in patch if operation.get("op") == "remove"]
        others = [operation for operation in patch if operation.get("op") != "remove"]
        return sorted(removes, key=sort_key) + others

    def _parse_json_object(self, text: str) -> dict[str, Any]:
        """从文本中提取 JSON 对象。"""
        content = text.strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?", "", content).strip()
            content = re.sub(r"```$", "", content).strip()

        start = content.find("{")
        end = content.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("Agent 响应中没有找到 JSON 对象。")
        return json.loads(content[start:end + 1])

    def _looks_like_delete_instruction(self, instruction: str) -> bool:
        """判断用户是否表达了删除意图。"""
        return any(word in instruction for word in ["删掉", "删除", "去掉", "不去", "remove", "delete"])

    def _extract_day_number(self, instruction: str) -> int | None:
        """提取“第 N 天轻松一点”之类的天数。"""
        match = re.search(r"第\s*(\d+)\s*天.*?(轻松|少|relax|lighter)", instruction, re.IGNORECASE)
        if match:
            return int(match.group(1))
        return None

    def _extract_budget_limit(self, instruction: str) -> int | None:
        """提取预算上限数字。"""
        match = re.search(r"(?:预算|budget).*?(\d{3,6})", instruction, re.IGNORECASE)
        if match:
            return int(match.group(1))
        return None


_trip_edit_agent = None


def get_trip_edit_agent() -> TripEditAgent:
    """获取行程 Patch 编辑 Agent 单例。"""
    global _trip_edit_agent

    if _trip_edit_agent is None:
        _trip_edit_agent = TripEditAgent()

    return _trip_edit_agent


def edit_trip_with_patch(request: TripEditRequest) -> TripEditResponse:
    """兼容旧调用方式的便捷函数。"""
    return get_trip_edit_agent().edit_trip(request)
