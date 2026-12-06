"""办结批次领域服务：把方案撤回、分段验收等事项先受理入批，再统一提交办结。

批次创建 / 明细登记走通用资源链（``POST /api/closure_batch``），
“提交办结”动作委托 ``completion.finalize_batch`` 在单事务内原子生效，
避免按请求到达顺序判定完成、避免两笔事项部分生效。
"""
from __future__ import annotations

from typing import Any

from app.services import completion
from app.services.base import BaseModuleService
from app.store import store


class BatchService(BaseModuleService):
    MODULE = "closure_batch"
    ENTITY = "办结批次"
    OPERATION_TERM = "提交办结"
    LIST_FIELDS = ["批次编号", "关联方案", "批次类型", "明细", "负责人", "附注"]
    # 批次编号可由服务生成；关联方案也可从明细事项推断。
    REQUIRED_FIELDS: list[str] = []
    STATUS_ORDER = ["已受理", "待办结", "已办结", "已撤回"]
    ACTION_RULES = {"提交办结": "已办结", "撤回批次": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回批次"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if missing or entry is None:
            return entry, missing

        if not str(entry.get("批次编号") or "").strip():
            entry["批次编号"] = f"PC-{int(entry.get('id', 0)):04d}"

        raw_items = values.get("明细") or values.get("事项") or values.get("items") or []
        raw_items = completion.parse_json_lenient(raw_items)
        if not isinstance(raw_items, list):
            raw_items = []
        items = [completion.normalize_batch_item(item) for item in raw_items]
        for item in items:
            item.setdefault("受理状态", "已受理")
            item.setdefault("办结状态", "待办结")
        entry["明细"] = items

        if not str(entry.get("关联方案") or "").strip():
            for item in items:
                code = item.get("方案编号")
                if code:
                    entry["关联方案"] = code
                    break
        if not str(entry.get("批次类型") or "").strip():
            kinds = {item.get("kind") for item in items}
            entry["批次类型"] = "撤回+分段验收" if {"withdraw", "accept"} <= kinds else "分段办结"

        # 登记入批即“已受理、未生效”：正式业务记录状态不在此改动。
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "提交办结":
            return completion.finalize_batch(entry_id=entry_id)
        return super().run_action(entry_id, action)

    def add_items(
        self, entry_id: int, raw_items: Any
    ) -> tuple[dict[str, Any] | None, str]:
        """向已受理批次追加明细事项（仍保持“已受理、未生效”）。"""
        items = completion.parse_json_lenient(raw_items)
        if isinstance(items, dict):
            items = [items]
        if not isinstance(items, list) or not items:
            return None, "批次明细不能为空"
        with store.edit(self.MODULE):
            batch = store.find(self.MODULE, entry_id)
            if batch is None:
                return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
            if batch.get("status") == "已办结":
                return None, "批次已办结，不能再追加受理事项"
            normalized = [completion.normalize_batch_item(item) for item in items]
            for item in normalized:
                item.setdefault("受理状态", "已受理")
                item.setdefault("办结状态", "待办结")
            existing = batch.get("明细")
            if not isinstance(existing, list):
                existing = []
            existing.extend(normalized)
            batch["明细"] = existing
            batch["status"] = self.STATUS_ORDER[0]
            batch["pending"] = True
            batch["abnormal"] = False
            if not str(batch.get("关联方案") or "").strip():
                for item in normalized:
                    if item.get("方案编号"):
                        batch["关联方案"] = item["方案编号"]
                        break
            return batch, f"已向批次「{batch.get('批次编号')}」追加 {len(normalized)} 笔受理事项，尚未生效"
