"""养护方案领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

S11 起养护方案持有“完工清单”（分段范围、施工状态、交工凭据与验收回写），
完工验收确认与办结批次通过 ``app.services.completion`` 核对并回写该清单。
"""
from __future__ import annotations

from typing import Any

from app.services import completion
from app.services.base import BaseModuleService


class RepairService(BaseModuleService):
    MODULE = "repair"
    ENTITY = "养护方案"
    OPERATION_TERM = "方案确认"
    ACTION_HOLD = None
    # 完工清单是结构化字段（分段 / 凭据 / 验收回写），随登记持久化；
    # 前端普通列仍展示基础字段，清单通过回读接口与验收页核对。
    LIST_FIELDS = [
        "方案编号",
        "病害类型",
        "处置措施",
        "预估造价",
        "负责人",
        "附注",
        "完工清单",
    ]
    REQUIRED_FIELDS = ["方案编号", "病害类型", "处置措施"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"方案确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if missing or entry is None:
            return entry, missing
        # 归一化完工清单（可能是 JSON 字符串或 list[dict]），保证后续核对可读。
        checklist = completion.parse_json_lenient(values.get("完工清单"))
        if isinstance(checklist, list):
            entry["完工清单"] = checklist
        else:
            entry["完工清单"] = []
        return entry, []
