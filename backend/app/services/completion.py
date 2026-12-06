"""完工验收 × 养护方案的分段办结领域逻辑。

调用链：``app.routers.resource`` / ``app.routers.completion``
→ ``app.services.accept`` / ``app.services.batch``
→ 本模块的方案核对、交工凭据校验、完工清单回写与办结批次原子生效。

业务约定（S11）：

* 完工验收必须关联**真实存在**的养护方案（按方案编号核对），不存在的方案
  不能产生任何有效验收结论；
* 养护方案持有“完工清单”，按交工范围（北幅/南幅，兼容“北半幅”等历史
  旧范围）登记施工状态与有效交工凭据；有效验收只能写到真实可核对且已
  完工的范围，北幅凭据不能支撑南幅通过；
* 验收确认结果回写到养护方案完工清单；同一交工凭据 / 同一在办范围只认
  一次已确认交工（重复请求幂等）；
* “方案撤回 + 北幅验收”可进入同一办结批次，批次受理时不改动正式状态，
  提交办结时在一个 SQLite 事务内按“分段验收回写 → 方案撤回终态”原子
  生效；撤回先成为终态的独立路径下，北幅须凭留存证据重新领办；
* 历史已签验收资料按原交工范围（如“北半幅”）保留，仍可映射回北幅核对。
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any

from app.store import store

PLAN_CODE_FIELD = "方案编号"
ACCEPT_PLAN_FIELD = "养护方案"

# 验收单上可能出现的范围 / 凭据字段名（兼容不同入口与历史资料）。
SCOPE_ALIASES = ("交工范围", "验收范围", "分段范围", "施工范围", "范围", "分段")
EVIDENCE_ALIASES = ("交工凭据", "凭据编号", "交工证据", "证据编号", "交工凭据编号", "凭据")

# 完工清单上可能使用的结构键。
CHECKLIST_KEYS = ("完工清单", "完工范围清单", "分段清单", "分段完工清单")

# 历史旧范围 → 规范范围。已签资料里的“北半幅”等原文保留在验收记录上，
# 这里只用于把旧范围映射回当前分段清单核对。
SCOPE_ALIASES_MAP: dict[str, str] = {
    "北幅": "北幅",
    "北半幅": "北幅",
    "北段": "北幅",
    "北侧幅": "北幅",
    "北面": "北幅",
    "北": "北幅",
    "north": "北幅",
    "南幅": "南幅",
    "南半幅": "南幅",
    "南段": "南幅",
    "南侧幅": "南幅",
    "南面": "南幅",
    "南": "南幅",
    "south": "南幅",
}

DONE_CONSTRUCTION = {"已完工", "已交工", "完工", "交工完成", "已完成"}
VOID_CREDENTIAL_STATUS = {"无效", "作废", "已作废", "失效"}


class CompletionError(Exception):
    """业务核对失败：消息直接作为动作回执，且不会产生有效验收结论。"""

    def __init__(self, message: str, code: str = "completion_check_failed"):
        super().__init__(message)
        self.message = message
        self.code = code


# ---------------------------------------------------------------------------
# 基础取值与归一化
# ---------------------------------------------------------------------------

def today() -> str:
    return date.today().isoformat()


def text_value(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def first_value(row: dict[str, Any], keys: tuple[str, ...]) -> str:
    """按别名顺序取第一个非空字段值。"""
    for key in keys:
        value = text_value(row.get(key))
        if value:
            return value
    return ""


def parse_json_lenient(value: Any) -> Any:
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        raw = value.strip()
        if raw and raw[0] in "[{":
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return []
    return []


def normalize_scope(raw: Any) -> str | None:
    """把任意范围原文归一到规范分段；无法识别时返回去空白原文。"""
    text = text_value(raw)
    if not text:
        return None
    compact = text.replace(" ", "").replace("　", "").replace("\t", "")
    if compact in SCOPE_ALIASES_MAP:
        return SCOPE_ALIASES_MAP[compact]
    lowered = compact.casefold()
    if lowered in SCOPE_ALIASES_MAP:
        return SCOPE_ALIASES_MAP[lowered]
    # 旧资料常见写法：“北半幅（K0+000~K0+800）”“北幅 K1+200”等。
    for alias in sorted(SCOPE_ALIASES_MAP, key=len, reverse=True):
        if alias and alias in compact:
            return SCOPE_ALIASES_MAP[alias]
    return compact


def find_plan(plan_rows: list[dict[str, Any]], code: Any) -> dict[str, Any] | None:
    """按方案编号精确（去空白、大小写不敏感兜底）查找真实养护方案。"""
    wanted = text_value(code)
    if not wanted:
        return None
    for row in plan_rows:
        if text_value(row.get(PLAN_CODE_FIELD)) == wanted:
            return row
    wanted_lower = wanted.casefold()
    for row in plan_rows:
        if text_value(row.get(PLAN_CODE_FIELD)).casefold() == wanted_lower:
            return row
    return None


def get_checklist(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """读取（必要时初始化）方案上的完工清单，兼容多种结构键与 JSON 字符串。"""
    for key in CHECKLIST_KEYS:
        if key in plan:
            data = parse_json_lenient(plan.get(key))
            if isinstance(data, list):
                plan[key] = data
                return data
    items: list[dict[str, Any]] = []
    plan["完工清单"] = items
    return items


def scope_names(items: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for item in items:
        name = text_value(item.get("范围")) or text_value(item.get("分段"))
        if name and name not in names:
            names.append(name)
    return names


def find_scope_item(
    plan: dict[str, Any], raw_scope: Any
) -> tuple[dict[str, Any], str] | tuple[None, None]:
    """按规范范围 / 别名在完工清单中定位分段项。"""
    wanted = normalize_scope(raw_scope)
    if wanted is None:
        return None, None
    items = get_checklist(plan)
    for item in items:
        canonical = normalize_scope(item.get("范围") or item.get("分段"))
        if canonical == wanted or text_value(item.get("范围")) == text_value(raw_scope):
            return item, canonical or wanted
        aliases = item.get("别名") or item.get("旧范围") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        for alias in aliases:
            if normalize_scope(alias) == wanted:
                return item, canonical or wanted
    # 清单里可能直接用了同一原文。
    for item in items:
        if text_value(item.get("范围")) == text_value(raw_scope):
            return item, text_value(item.get("范围"))
    return None, None


def item_credentials(item: dict[str, Any]) -> list[dict[str, Any]]:
    creds = item.get("交工凭据") or item.get("凭据") or []
    creds = parse_json_lenient(creds)
    if isinstance(creds, dict):
        creds = [creds]
    result: list[dict[str, Any]] = []
    for cred in creds:
        if isinstance(cred, str) and cred.strip():
            # 字符串凭据是简写形式；回写时以字典形式补回清单。
            result.append({"凭据编号": cred.strip(), "状态": "有效", "_ephemeral": True})
        elif isinstance(cred, dict):
            # 直接返回清单内的原始字典引用，确认回写的核销标记才能随事务持久化。
            if not text_value(cred.get("凭据编号") or cred.get("编号")):
                continue
            cred.setdefault("凭据编号", text_value(cred.get("编号")))
            cred.setdefault("状态", "有效")
            result.append(cred)
    return result


def persist_credential_mark(item: dict[str, Any], credential: dict[str, Any], accept_code: str) -> None:
    """把凭据核销标记写回完工清单中的原始凭据对象（兼容字符串简写）。"""
    if credential.get("_ephemeral"):
        creds = item.setdefault("交工凭据", [])
        if isinstance(creds, list):
            creds.append({
                "凭据编号": text_value(credential.get("凭据编号")),
                "范围": item.get("范围"),
                "状态": "有效",
                "已用于验收": accept_code,
                "核销时间": today(),
            })
            credential.pop("_ephemeral", None)
    else:
        credential["状态"] = "有效"
        credential["已用于验收"] = accept_code
        credential["核销时间"] = today()


def credential_matches(cred: dict[str, Any], ref: str) -> bool:
    ref_norm = ref.strip()
    candidates = [
        text_value(cred.get("凭据编号")),
        text_value(cred.get("编号")),
        text_value(cred.get("凭据")),
    ]
    return ref_norm in candidates or ref_norm.casefold() in {c.casefold() for c in candidates if c}


def find_credential_across_scopes(
    items: list[dict[str, Any]], ref: str, *, exclude_scope: str | None = None
) -> tuple[str, dict[str, Any]] | None:
    """在其它分段上查找同一凭据，用于识别“拿北幅证据办南幅”。"""
    for item in items:
        scope = normalize_scope(item.get("范围") or item.get("分段")) or text_value(item.get("范围"))
        if exclude_scope and scope == exclude_scope:
            continue
        for cred in item_credentials(item):
            if credential_matches(cred, ref):
                return scope or "未知范围", cred
    return None


# ---------------------------------------------------------------------------
# 核对
# ---------------------------------------------------------------------------

def validate_delivery(
    plan: dict[str, Any], raw_scope: Any, raw_evidence: Any = None
) -> dict[str, Any]:
    """核对“方案 → 交工范围 → 施工状态 → 交工凭据”整条证据链。

    成功返回 ``{scope, item, credential}``；失败抛 :class:`CompletionError`。
    """
    code = text_value(plan.get(PLAN_CODE_FIELD)) or "未知方案"
    item, scope = find_scope_item(plan, raw_scope)
    if item is None:
        available = "、".join(scope_names(get_checklist(plan))) or "清单未登记分段"
        raise CompletionError(
            f"养护方案「{code}」的完工清单中找不到交工范围「{text_value(raw_scope) or '空'}」"
            f"（可核对范围：{available}）"
        )

    creds = item_credentials(item)
    evidence_ref = text_value(raw_evidence)
    cred: dict[str, Any] | None = None

    if evidence_ref:
        # 先核对凭据归属：拿其它分段（如北幅）的证据办本分段（如南幅）必须
        # 给出明确的“范围不匹配”回执，而不是笼统的未完工。
        cred = next((c for c in creds if credential_matches(c, evidence_ref)), None)
        if cred is None:
            cross = find_credential_across_scopes(get_checklist(plan), evidence_ref, exclude_scope=scope)
            if cross is not None:
                other_scope, _ = cross
                raise CompletionError(
                    f"交工凭据「{evidence_ref}」属于「{other_scope}」范围，仅支撑该范围交工；"
                    f"不能用{other_scope}的证据把「{scope}」标成通过"
                )
            raise CompletionError(
                f"交工凭据「{evidence_ref}」无法在方案「{code}」的「{scope}」完工清单中核对"
            )
        if text_value(cred.get("状态")) in VOID_CREDENTIAL_STATUS:
            raise CompletionError(f"交工凭据「{evidence_ref}」状态为{cred.get('状态')}，不是有效交工证据")
        cred_scope = normalize_scope(cred.get("范围")) if cred.get("范围") else None
        if cred_scope and scope and cred_scope != scope:
            raise CompletionError(
                f"交工凭据「{text_value(cred.get('凭据编号'))}」登记范围为「{cred.get('范围')}」，"
                f"与申请验收范围「{scope}」不一致"
            )

    construction = text_value(item.get("施工状态"))
    if construction not in DONE_CONSTRUCTION:
        raise CompletionError(
            f"「{scope}」施工状态为「{construction or '未填报'}」，尚未完工，"
            f"不能办理交工验收，也不能借用其它分段的交工证据"
        )

    if not evidence_ref:
        valid_unused = [
            c for c in creds
            if text_value(c.get("状态")) not in VOID_CREDENTIAL_STATUS
            and not text_value(c.get("已用于验收"))
        ]
        if not creds:
            raise CompletionError(
                f"「{scope}」虽已完工，但完工清单中没有可核对的交工凭据，不能确认验收"
            )
        if not valid_unused:
            used = text_value(creds[0].get("已用于验收"))
            raise CompletionError(
                f"「{scope}」的交工凭据均已用于既有验收（如 {used or '已有确认单'}），"
                f"同一交工只认一次已确认"
            )
        cred = valid_unused[0]

    return {"scope": scope, "item": item, "credential": cred}


def find_reclaim(
    plan: dict[str, Any], raw_scope: Any, raw_evidence: Any = None
) -> dict[str, Any] | None:
    """查找方案上针对某范围 / 凭据的有效重新领办记录。"""
    scope = normalize_scope(raw_scope)
    evidence = text_value(raw_evidence)
    records = plan.get("重新领办") or []
    if isinstance(records, dict):
        records = [records]
    for rec in records:
        if not isinstance(rec, dict) or text_value(rec.get("状态")) == "已撤回":
            continue
        rec_scope = normalize_scope(rec.get("范围") or rec.get("交工范围"))
        if scope and rec_scope and rec_scope != scope:
            continue
        if evidence and text_value(rec.get("凭据编号")) and text_value(rec.get("凭据编号")) != evidence:
            continue
        return rec
    item, item_scope = find_scope_item(plan, raw_scope)
    if item is not None and isinstance(item.get("重新领办"), dict):
        rec = item["重新领办"]
        if text_value(rec.get("状态")) != "已撤回":
            return rec
    return None


def validate_acceptance_confirm(accept: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """验收确认前的完整核对，返回回写所需上下文。"""
    code = text_value(plan.get(PLAN_CODE_FIELD)) or text_value(accept.get(ACCEPT_PLAN_FIELD))
    scope_raw = first_value(accept, SCOPE_ALIASES)
    evidence_raw = first_value(accept, EVIDENCE_ALIASES)

    # 方案已撤回是实际终态：独立办理路径下必须先凭证据重新领办。
    if text_value(plan.get("status")) == "已撤回" and find_reclaim(plan, scope_raw, evidence_raw) is None:
        scope_hint = f"「{normalize_scope(scope_raw) or '该分段'}」" if scope_raw else "相关分段"
        raise CompletionError(
            f"养护方案「{code}」已撤回并形成实际终态，本次验收不能直接确认；"
            f"{scope_hint}须凭已有交工证据重新领办后再办理验收"
        )

    if scope_raw:
        ctx = validate_delivery(plan, scope_raw, evidence_raw)
    elif get_checklist(plan):
        raise CompletionError(
            f"方案「{code}」已建立分段完工清单，验收单「{text_value(accept.get('验收编号'))}」"
            f"必须填写交工范围（如 北幅 / 南幅），才能核对真实交工范围"
        )
    else:
        # 未建立分段清单的方案：至少要求方案本身处于已确认的可执行状态。
        if text_value(plan.get("status")) not in ("已确认", "已受理", "办结中"):
            raise CompletionError(
                f"养护方案「{code}」当前状态为「{plan.get('status')}」，尚不具备验收前提"
            )
        ctx = {"scope": "整幅", "item": None, "credential": None}

    cred = ctx.get("credential")
    accept_code = text_value(accept.get("验收编号"))
    if cred is not None:
        used_by = text_value(cred.get("已用于验收"))
        if used_by and used_by != accept_code:
            raise CompletionError(
                f"交工凭据「{text_value(cred.get('凭据编号'))}」已用于验收「{used_by}」，"
                f"并发办理只认一次已确认的交工"
            )
    item = ctx.get("item")
    if item is not None and text_value(item.get("验收状态")) == "已确认":
        bound = text_value(item.get("验收编号"))
        if bound and bound != accept_code:
            raise CompletionError(
                f"「{ctx['scope']}」已有生效验收「{bound}」，同一交工范围只认一次已确认"
            )
    return ctx


# ---------------------------------------------------------------------------
# 确认与回写
# ---------------------------------------------------------------------------

def writeback_confirmed(
    plan: dict[str, Any], accept: dict[str, Any], ctx: dict[str, Any]
) -> None:
    """把已确认验收结果回写到养护方案完工清单（保留原范围原文）。"""
    scope = ctx["scope"]
    item = ctx.get("item")
    cred = ctx.get("credential")
    accept_code = text_value(accept.get("验收编号"))
    scope_text = first_value(accept, SCOPE_ALIASES) or scope

    if item is not None:
        item["施工状态"] = text_value(item.get("施工状态")) or "已完工"
        item["验收状态"] = "已确认"
        item["验收编号"] = accept_code
        item["验收范围"] = scope_text
        item["验收日期"] = text_value(accept.get("验收日期")) or today()
        item["验收结论"] = text_value(accept.get("验收结论")) or "验收合格"
        item["回写时间"] = today()
        if cred is not None:
            persist_credential_mark(item, cred, accept_code)
        history = item.setdefault("验收记录", [])
        if isinstance(history, list) and not any(
            isinstance(h, dict) and text_value(h.get("验收编号")) == accept_code for h in history
        ):
            history.append(
                {
                    "验收编号": accept_code,
                    "交工范围": scope_text,
                    "验收结论": text_value(accept.get("验收结论")),
                    "验收日期": text_value(accept.get("验收日期")) or today(),
                    "交工凭据": text_value(cred.get("凭据编号")) if cred else first_value(accept, EVIDENCE_ALIASES),
                    "状态": "已确认",
                    "回写来源": "完工验收确认",
                }
            )

    plan["最近验收回写"] = {
        "验收编号": accept_code,
        "方案编号": text_value(plan.get(PLAN_CODE_FIELD)),
        "交工范围": scope_text,
        "规范范围": scope,
        "交工凭据": text_value(cred.get("凭据编号")) if cred else first_value(accept, EVIDENCE_ALIASES),
        "回写时间": today(),
    }


def confirm_acceptance(accept: dict[str, Any], plan: dict[str, Any]) -> dict[str, Any]:
    """核对 → 置为已确认 → 回写完工清单（调用方须处于事务内）。"""
    ctx = validate_acceptance_confirm(accept, plan)
    accept["status"] = "已确认"
    accept["pending"] = False
    accept["abnormal"] = False
    accept["有效回执"] = (
        f"验收确认通过：方案「{text_value(plan.get(PLAN_CODE_FIELD))}」"
        f"{ctx['scope']} 范围与交工凭据核对一致，结果已回写养护方案完工清单"
    )
    writeback_confirmed(plan, accept, ctx)
    return ctx


# ---------------------------------------------------------------------------
# 回读与养护交接视图
# ---------------------------------------------------------------------------

def _linked_acceptances(accept_rows: list[dict[str, Any]], code: str) -> list[dict[str, Any]]:
    return [
        row for row in accept_rows
        if text_value(row.get(ACCEPT_PLAN_FIELD)) == code
    ]


def build_handover(plan: dict[str, Any], accept_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """从养护方案回读施工 / 验收各自状态，形成养护交接视图。"""
    code = text_value(plan.get(PLAN_CODE_FIELD))
    items = get_checklist(plan)
    linked = _linked_acceptances(accept_rows, code)

    scope_views: list[dict[str, Any]] = []
    transferable: list[dict[str, Any]] = []

    for item in items:
        scope = normalize_scope(item.get("范围") or item.get("分段")) or text_value(item.get("范围"))
        creds = item_credentials(item)
        history = item.get("历史验收") if isinstance(item.get("历史验收"), list) else []
        records = item.get("验收记录") if isinstance(item.get("验收记录"), list) else []

        # 关联验收单中按范围映射到本分段的已签资料（含历史旧范围）。
        docs: list[dict[str, Any]] = []
        for doc in [*history, *records]:
            if isinstance(doc, dict):
                docs.append(doc)
        for acc in linked:
            if text_value(acc.get("status")) != "已确认":
                continue
            acc_scope = normalize_scope(first_value(acc, SCOPE_ALIASES))
            if acc_scope and scope and acc_scope != scope:
                continue
            if any(
                isinstance(d, dict) and text_value(d.get("验收编号")) == text_value(acc.get("验收编号"))
                for d in docs
            ):
                continue
            docs.append(
                {
                    "验收编号": text_value(acc.get("验收编号")),
                    "交工范围": first_value(acc, SCOPE_ALIASES) or scope,
                    "验收结论": text_value(acc.get("验收结论")),
                    "验收日期": text_value(acc.get("验收日期")),
                    "交工凭据": first_value(acc, EVIDENCE_ALIASES),
                    "状态": "已确认",
                    "资料来源": "完工验收列表",
                }
            )

        effective_docs = [d for d in docs if text_value(d.get("状态")) in ("已确认", "")]
        current_confirmed = (
            text_value(item.get("验收状态")) == "已确认" and text_value(item.get("验收编号"))
        )
        has_evidence = bool(creds) or any(text_value(d.get("交工凭据")) for d in effective_docs)
        can_transfer = bool(current_confirmed or effective_docs) and has_evidence

        cred_view = [
            {
                "凭据编号": text_value(c.get("凭据编号")),
                "范围原文": text_value(c.get("范围")),
                "规范范围": normalize_scope(c.get("范围")) or scope,
                "状态": text_value(c.get("状态")) or "有效",
                "可核对": True,
                "已用于验收": text_value(c.get("已用于验收")),
                "说明": text_value(c.get("说明")),
            }
            for c in creds
        ]
        if can_transfer:
            for doc in effective_docs:
                transferable.append(
                    {
                        "范围": scope,
                        "验收编号": text_value(doc.get("验收编号")),
                        "原交工范围": text_value(doc.get("交工范围")) or scope,
                        "交工凭据": text_value(doc.get("交工凭据"))
                        or next(
                            (text_value(c.get("凭据编号")) for c in creds
                             if text_value(c.get("已用于验收")) == text_value(doc.get("验收编号"))),
                            ""
                        ),
                        "验收日期": text_value(doc.get("验收日期")),
                        "是否历史旧范围": normalize_scope(doc.get("交工范围")) != text_value(item.get("范围")),
                    }
                )

        if current_confirmed:
            accept_state = "已确认（本次分段回写）"
        elif effective_docs:
            old_scopes = {text_value(d.get("交工范围")) for d in effective_docs}
            accept_state = f"已确认（历史资料：{'、'.join(sorted(s for s in old_scopes if s))}）"
        elif text_value(item.get("验收状态")):
            accept_state = text_value(item.get("验收状态"))
        else:
            accept_state = "未验收"

        scope_views.append(
            {
                "范围": scope,
                "清单原文范围": text_value(item.get("范围") or item.get("分段")),
                "施工状态": text_value(item.get("施工状态")) or "未填报",
                "验收状态": accept_state,
                "可立即移交": can_transfer,
                "交工凭据": cred_view,
                "已生效验收": [
                    {
                        "验收编号": text_value(d.get("验收编号")),
                        "原交工范围": text_value(d.get("交工范围")) or scope,
                        "交工凭据": text_value(d.get("交工凭据")),
                        "验收日期": text_value(d.get("验收日期")),
                        "资料版本": text_value(d.get("资料版本")) or ("历史已签" if d in history else "本次"),
                    }
                    for d in effective_docs
                ],
                "重新领办": item.get("重新领办"),
                "备注": text_value(item.get("备注") or item.get("说明")),
            }
        )

    north = next((v for v in scope_views if v["范围"] == "北幅"), None)
    south = next((v for v in scope_views if v["范围"] == "南幅"), None)
    reclaims = plan.get("重新领办") or []

    latest_batch = None
    try:
        batches = store.rows("closure_batch")
        for batch in batches:
            if text_value(batch.get("关联方案")) == code:
                latest_batch = {
                    "批次编号": text_value(batch.get("批次编号")),
                    "状态": text_value(batch.get("status")),
                    "办结结果": batch.get("办结结果"),
                    "办结时间": text_value(batch.get("办结时间")),
                }
    except Exception:  # 批次模块尚未有数据时不影响交接视图
        latest_batch = None

    plan_terminal = text_value(plan.get("status")) == "已撤回"
    north_ready = bool(north and north["可立即移交"])
    if north_ready:
        conclusion = (
            f"方案「{code}」北幅持有可核对的已确认交工凭据，可立即办理养护交接移交；"
            f"南幅施工/验收未完成，没有完工结果，不得沿用北幅凭据。"
        )
    elif plan_terminal:
        conclusion = (
            f"方案「{code}」撤回已形成实际终态；北幅交工证据仍可核对，"
            f"须凭已有交工证据重新领办后再办理验收移交；南幅没有完工结果。"
        )
    else:
        conclusion = f"方案「{code}」各分段状态已回读；按完工清单核对后办理养护交接。"

    return {
        "found": True,
        "方案编号": code,
        "方案状态": text_value(plan.get("status")),
        "撤回终态": plan_terminal,
        "是否持有北幅可立即移交凭据": north_ready,
        "可立即移交凭据": transferable,
        "北幅": north,
        "南幅": south,
        "分段状态": scope_views,
        "重新领办": reclaims if isinstance(reclaims, list) else [reclaims],
        "最近办结批次": latest_batch,
        "关联验收单": [
            {
                "id": a.get("id"),
                "验收编号": text_value(a.get("验收编号")),
                "状态": text_value(a.get("status")),
                "交工范围": first_value(a, SCOPE_ALIASES),
                "交工凭据": first_value(a, EVIDENCE_ALIASES),
            }
            for a in linked
        ],
        "结论": conclusion,
    }


def handover_view_for_code(code: str) -> dict[str, Any]:
    plan = find_plan(store.rows("repair"), code)
    if plan is None:
        return {
            "found": False,
            "方案编号": text_value(code),
            "是否持有北幅可立即移交凭据": False,
            "结论": f"养护方案「{code}」不存在，无法回读施工与验收状态",
        }
    return build_handover(plan, store.rows("accept"))


def plan_readback(code: str) -> dict[str, Any] | None:
    plan = find_plan(store.rows("repair"), code)
    if plan is None:
        return None
    accepts = store.rows("accept")
    handover = build_handover(plan, accepts)
    return {
        "方案编号": text_value(plan.get(PLAN_CODE_FIELD)),
        "方案状态": text_value(plan.get("status")),
        "负责人": text_value(plan.get("负责人")),
        "施工状态": {v["范围"]: v["施工状态"] for v in handover["分段状态"]},
        "验收状态": {v["范围"]: v["验收状态"] for v in handover["分段状态"]},
        "完工清单": get_checklist(plan),
        "关联验收单": handover["关联验收单"],
        "重新领办": handover["重新领办"],
        "最近验收回写": plan.get("最近验收回写"),
    }


# ---------------------------------------------------------------------------
# 重新领办（撤回终态分支：凭留存证据重新领办北幅）
# ---------------------------------------------------------------------------

def reclaim_scope(
    plan_code: str,
    raw_scope: Any,
    raw_evidence: Any = None,
    assignee: str = "",
) -> dict[str, Any]:
    with store.edit("repair"):
        plan = find_plan(store.rows("repair"), plan_code)
        if plan is None:
            raise CompletionError(f"养护方案「{text_value(plan_code)}」不存在，无法重新领办")
        item, scope = find_scope_item(plan, raw_scope)
        if item is None:
            available = "、".join(scope_names(get_checklist(plan))) or "无"
            raise CompletionError(
                f"找不到重新领办范围「{text_value(raw_scope)}」（可核对范围：{available}）"
            )
        creds = item_credentials(item)
        evidence_ref = text_value(raw_evidence)
        cred = next((c for c in creds if credential_matches(c, evidence_ref)), None) if evidence_ref else (
            creds[0] if creds else None
        )
        if cred is None:
            raise CompletionError(
                f"重新领办必须凭「{scope}」已有且可核对的交工凭据；未找到凭据「{evidence_ref}」"
            )
        record = {
            "领办编号": f"LB-{text_value(plan.get(PLAN_CODE_FIELD))}-{scope}-{today().replace('-', '')}",
            "方案编号": text_value(plan.get(PLAN_CODE_FIELD)),
            "范围": scope,
            "凭据编号": text_value(cred.get("凭据编号")),
            "领办人": text_value(assignee) or text_value(plan.get("负责人")) or "养护交接工程师",
            "状态": "已领办",
            "领办时间": today(),
            "说明": "方案撤回形成终态后，凭已有交工证据重新领办该分段",
        }
        reclaims = plan.setdefault("重新领办", [])
        if isinstance(reclaims, list):
            reclaims.append(record)
        item["重新领办"] = record
        return record


# ---------------------------------------------------------------------------
# 办结批次
# ---------------------------------------------------------------------------

def normalize_batch_item(raw: Any) -> dict[str, Any]:
    """把批次明细里的多种写法归一为内部事项。"""
    if not isinstance(raw, dict):
        return {"原始内容": raw, "kind": "unknown", "受理状态": "已受理"}
    action = first_value(raw, ("动作", "action", "操作"))
    kind_hint = first_value(raw, ("事项类型", "类型", "kind", "业务类型"))
    module = first_value(raw, ("模块", "module", "资源模块"))
    blob = f"{action} {kind_hint} {module}"

    if module == "repair" or "撤回" in blob or ("方案" in blob and "验收" not in blob and module != "accept"):
        kind = "withdraw"
    elif module == "accept" or "验收" in blob or raw.get("验收编号") or raw.get("验收id"):
        kind = "accept"
    else:
        kind = "accept" if (raw.get("验收编号") or raw.get("accept_id")) else "withdraw"

    entry_id = raw.get("记录id") or raw.get("entry_id") or raw.get("id") or raw.get("记录ID")
    try:
        entry_id = int(entry_id) if entry_id not in (None, "") else None
    except (TypeError, ValueError):
        entry_id = None

    return {
        "kind": kind,
        "动作": action or ("撤回记录" if kind == "withdraw" else "验收确认"),
        "记录id": entry_id,
        "验收编号": first_value(raw, ("验收编号", "accept_code", "编号")),
        "方案编号": first_value(raw, ("方案编号", "养护方案", "plan_code")),
        "交工范围": first_value(raw, SCOPE_ALIASES),
        "交工凭据": first_value(raw, EVIDENCE_ALIASES),
        "负责人": first_value(raw, ("负责人", "经办人", "申请人")),
        "受理状态": text_value(raw.get("受理状态") or raw.get("状态")) or "已受理",
        "办结状态": text_value(raw.get("办结状态")) or "待办结",
        "说明": text_value(raw.get("说明") or raw.get("备注")),
    }


def _resolve_accept_item(item: dict[str, Any], accept_rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    if item.get("记录id") is not None:
        found = next((r for r in accept_rows if int(r.get("id", -1)) == item["记录id"]), None)
        if found:
            return found
    code = item.get("验收编号")
    if code:
        return next((r for r in accept_rows if text_value(r.get("验收编号")) == code), None)
    return None


def finalize_batch(entry_id: int | None = None, batch_code: str | None = None) -> tuple[dict[str, Any] | None, str]:
    """提交办结：单事务原子生效批次内全部事项，失败整体回滚。"""
    try:
        with store.transaction() as tx:  # noqa: F841 - 行数据统一经 store.rows 读取
            batches = store.rows("closure_batch")
            if entry_id is not None:
                batch = next((b for b in batches if int(b.get("id", -1)) == entry_id), None)
            else:
                batch = next(
                    (b for b in batches if text_value(b.get("批次编号")) == text_value(batch_code)),
                    None,
                )
            if batch is None:
                return None, "办结批次不存在或已归档"
            if text_value(batch.get("status")) == "已办结":
                return batch, (
                    f"办结批次「{batch.get('批次编号')}」已办结，重复提交按幂等结果返回，"
                    f"不重复确认交工"
                )

            raw_items = batch.get("明细") or batch.get("items") or []
            raw_items = parse_json_lenient(raw_items)
            if not isinstance(raw_items, list) or not raw_items:
                raise CompletionError("批次中没有已受理的明细事项，无法提交办结")

            plan_rows = store.rows("repair")
            accept_rows = store.rows("accept")
            batch_plan_code = text_value(batch.get("关联方案"))

            items = [normalize_batch_item(raw) for raw in raw_items]
            withdraws: list[tuple[dict[str, Any], dict[str, Any]]] = []
            accepts: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
            results: list[dict[str, Any]] = []

            # ---- 受理快照核对：任一事项不成立则整批回滚，保持“已受理未生效” ----
            for index, item in enumerate(items, start=1):
                if item["kind"] == "withdraw":
                    code = item.get("方案编号") or batch_plan_code
                    plan = find_plan(plan_rows, code)
                    if plan is None:
                        raise CompletionError(
                            f"批次第 {index} 笔撤回事项关联的养护方案「{code}」不存在"
                        )
                    if text_value(plan.get("status")) == "已撤回":
                        item["办结状态"] = "已生效"
                        item["说明"] = "方案在此前已形成撤回终态，终态保持不变"
                        results.append(_item_result(item, "方案撤回", plan))
                    else:
                        withdraws.append((item, plan))
                else:
                    accept = _resolve_accept_item(item, accept_rows)
                    if accept is None:
                        raise CompletionError(
                            f"批次第 {index} 笔验收事项找不到对应验收记录"
                            f"（编号 {item.get('验收编号') or item.get('记录id') or '未指定'}）"
                        )
                    if text_value(accept.get("status")) == "已确认":
                        item["办结状态"] = "幂等跳过"
                        item["说明"] = "该验收此前已确认，并发办理只认一次已确认的交工"
                        results.append(_item_result(item, "验收确认", accept))
                        continue
                    code = first_value(accept, (ACCEPT_PLAN_FIELD,)) or item.get("方案编号") or batch_plan_code
                    plan = find_plan(plan_rows, code)
                    if plan is None:
                        raise CompletionError(
                            f"批次第 {index} 笔验收「{text_value(accept.get('验收编号'))}」"
                            f"关联的养护方案「{code}」不存在，不能产生有效验收结论"
                        )
                    # 批次内撤回与验收同批：核对时方案仍为受理前状态，分段证据链
                    # 独立成立即可随批次分段办结；撤回在验收回写之后统一置终态。
                    ctx = validate_acceptance_confirm(accept, plan)
                    accepts.append((item, accept, plan))
                    item["_ctx"] = ctx

            # ---- 原子生效：先分段验收确认并回写清单，再落方案撤回终态 ----
            confirmed_scopes: list[str] = []
            for item, accept, plan in accepts:
                ctx = item.pop("_ctx")
                confirm_acceptance(accept, plan)
                item["办结状态"] = "已生效"
                item["生效验收编号"] = text_value(accept.get("验收编号"))
                item["说明"] = (
                    f"「{ctx['scope']}」交工范围与凭据核对一致，验收已确认并回写完工清单"
                )
                confirmed_scopes.append(ctx["scope"])
                results.append(_item_result(item, "验收确认", accept))

            withdrawn_codes: list[str] = []
            involved_codes = {batch_plan_code} if batch_plan_code else set()
            for item, accept, plan in accepts:
                involved_codes.add(text_value(plan.get(PLAN_CODE_FIELD)))
            for item, plan in withdraws:
                plan["status"] = "已撤回"
                plan["pending"] = False
                plan["abnormal"] = True
                plan["撤回时间"] = today()
                item["办结状态"] = "已生效"
                item["说明"] = "方案撤回已形成实际终态；已核对的分段交工证据与验收结果保留可查"
                withdrawn_codes.append(text_value(plan.get(PLAN_CODE_FIELD)))
                involved_codes.add(text_value(plan.get(PLAN_CODE_FIELD)))
                results.append(_item_result(item, "方案撤回", plan))

            batch["明细"] = [{k: v for k, v in item.items() if not k.startswith("_")} for item in items]
            batch["status"] = "已办结"
            batch["pending"] = False
            batch["abnormal"] = False
            batch["办结时间"] = today()
            summary = {
                "验收生效范围": confirmed_scopes,
                "撤回方案": withdrawn_codes,
                "事项结果": results,
            }
            batch["办结结果"] = summary
            parts = [f"办结批次「{batch.get('批次编号')}」已提交办结"]
            if confirmed_scopes:
                parts.append(f"分段验收已确认并回写完工清单：{'、'.join(confirmed_scopes)}")
            if withdrawn_codes:
                parts.append(f"方案撤回已形成终态：{'、'.join(withdrawn_codes)}")
            unfinished: list[str] = []
            for plan in plan_rows:
                code = text_value(plan.get(PLAN_CODE_FIELD))
                if code not in involved_codes:
                    continue
                for scope_item in get_checklist(plan):
                    scope_name = normalize_scope(scope_item.get("范围") or scope_item.get("分段")) or ""
                    done_construction = text_value(scope_item.get("施工状态")) in DONE_CONSTRUCTION
                    accepted = text_value(scope_item.get("验收状态")) == "已确认"
                    if scope_name and not (done_construction and accepted):
                        unfinished.append(f"{code}·{scope_name}")
            if unfinished:
                parts.append("未完工范围保持无完工结果：" + "、".join(dict.fromkeys(unfinished)))
            message = "；".join(parts) + "。"
            return batch, message
    except CompletionError as exc:
        return None, exc.message


def _item_result(item: dict[str, Any], label: str, record: dict[str, Any]) -> dict[str, Any]:
    return {
        "事项": label,
        "类型": item.get("kind"),
        "验收编号": item.get("验收编号") or text_value(record.get("验收编号")),
        "方案编号": item.get("方案编号") or text_value(record.get(PLAN_CODE_FIELD) or record.get(ACCEPT_PLAN_FIELD)),
        "交工范围": item.get("交工范围"),
        "办结状态": item.get("办结状态"),
        "说明": item.get("说明"),
    }
