"""完工验收领域服务：字段、状态和动作来自业务配置，跨模块核对在 completion 中。

修复要点（S11）：

* 登记时即按“养护方案编号”核对原方案，不存在的方案直接拒绝，不产生申请；
* 列表上的“提交确认 / 验收确认”沿同一调用链再次核对原方案、交工范围与
  交工凭据，无效方案 / 张冠李戴的分段不能形成已确认结论；
* 验收确认在单个跨模块事务内完成状态流转，并把结果回写到养护方案完工清单；
* 重复确认同一验收单幂等，同一交工凭据 / 同一在办范围只认一次已确认交工。
"""
from __future__ import annotations

from typing import Any

from app.services import completion
from app.services.base import BaseModuleService
from app.store import store


class AcceptService(BaseModuleService):
    MODULE = "accept"
    ENTITY = "完工验收"
    OPERATION_TERM = "验收确认"
    ACTION_HOLD = None
    # 交工范围 / 交工凭据是分段办结的核对字段，随登记持久化并出现在列表与导出中。
    LIST_FIELDS = [
        "验收编号",
        "养护方案",
        "交工范围",
        "交工凭据",
        "验收日期",
        "验收结论",
        "负责人",
        "附注",
    ]
    REQUIRED_FIELDS = ["验收编号", "养护方案", "验收日期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"验收确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if missing or entry is None:
            return entry, missing

        # 验收登记页面提交时即核对原方案：不存在的养护方案不得登记为验收申请。
        plan_code = str(values.get(completion.ACCEPT_PLAN_FIELD) or "").strip()
        plan = completion.find_plan(store.rows("repair"), plan_code)
        if plan is None:
            raise completion.CompletionError(
                f"养护方案「{plan_code}」不存在或未登记，完工验收不能关联无效方案；"
                f"请先在养护方案中核对方案编号后再提交"
            )

        # 登记时若已填写分段范围 / 凭据，立即核对证据链，避免北幅证据办南幅。
        scope_raw = completion.first_value(values, completion.SCOPE_ALIASES)
        if scope_raw:
            evidence_raw = completion.first_value(values, completion.EVIDENCE_ALIASES)
            completion.validate_delivery(plan, scope_raw, evidence_raw)
        return entry, []

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 撤回等非结论动作沿用基类调用链。
        if action not in ("验收确认", "提交确认"):
            return super().run_action(entry_id, action)

        try:
            with store.transaction() as tx:  # noqa: F841
                rows = store.rows(self.MODULE)
                entry = next((row for row in rows if int(row.get("id", 0)) == entry_id), None)
                if entry is None:
                    return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
                target = self.ACTION_RULES.get(action)
                if target is None:
                    return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

                # 已确认验收重复点击：幂等回执，不重复回写、不重复计交工。
                if action == "验收确认" and entry.get("status") == "已确认":
                    return entry, (
                        f"{self.ENTITY}「{entry.get('验收编号')}」已确认，"
                        f"重复提交按同一次交工幂等处理"
                    )

                plan_code = completion.text_value(entry.get(completion.ACCEPT_PLAN_FIELD))
                plan = completion.find_plan(store.rows("repair"), plan_code)
                if plan is None:
                    raise completion.CompletionError(
                        f"验收单「{entry.get('验收编号')}」关联的养护方案「{plan_code}」"
                        f"不存在，不能形成有效验收结论"
                    )

                if action == "提交确认":
                    scope_raw = completion.first_value(entry, completion.SCOPE_ALIASES)
                    if scope_raw:
                        completion.validate_delivery(
                            plan,
                            scope_raw,
                            completion.first_value(entry, completion.EVIDENCE_ALIASES),
                        )
                    entry["status"] = target
                    entry["pending"] = True
                    entry["abnormal"] = False
                    return entry, f"{self.ENTITY}已提交确认，请执行验收确认核对原方案与交工范围"

                # 验收确认：完整核对证据链，确认并跨模块回写完工清单。
                ctx = completion.confirm_acceptance(entry, plan)
                scope_text = ctx["scope"]
                credential = ctx.get("credential")
                evidence = (
                    completion.text_value(credential.get("凭据编号"))
                    if credential is not None
                    else completion.first_value(entry, completion.EVIDENCE_ALIASES)
                )
                return entry, (
                    f"{self.ENTITY}已验收确认：原方案「{plan_code}」核对一致，"
                    f"{scope_text}交工凭据{('「' + evidence + '」') if evidence else ''}有效，"
                    f"确认结果已回写养护方案完工清单"
                )
        except completion.CompletionError as exc:
            # 核对失败：事务已回滚，验收单保持原状态，回执明确为不通过。
            return None, exc.message
