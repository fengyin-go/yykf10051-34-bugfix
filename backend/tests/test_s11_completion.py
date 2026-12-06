"""S11 回归：无效养护方案下的完工确认、分段交工核对、办结批次与并发唯一性。

本文件使用独立临时 SQLite 仓库并替换服务模块引用的 store 单例，
不会污染其它测试或仓库 runtime 数据库。
"""
from __future__ import annotations

import threading

import pytest

from app import store as store_module
from app.services import SERVICES, completion
from app.services import accept as accept_module
from app.services import base as base_module
from app.services import completion as completion_module
from app.services import batch as batch_module
from app.store import Store


@pytest.fixture()
def isolated_store(tmp_path, monkeypatch):
    db_path = tmp_path / "s11-isolated.sqlite3"
    monkeypatch.setenv("WORKBENCH_DB", str(db_path))
    fresh = Store()
    monkeypatch.setattr(store_module, "store", fresh)
    monkeypatch.setattr(base_module, "store", fresh)
    monkeypatch.setattr(accept_module, "store", fresh)
    monkeypatch.setattr(completion_module, "store", fresh)
    # batch 模块本身不直接持有 store（经 completion / base 访问），允许不存在该属性。
    monkeypatch.setattr(batch_module, "store", fresh, raising=False)
    return fresh


@pytest.fixture()
def services(isolated_store):
    return {
        "accept": SERVICES["accept"],
        "repair": SERVICES["repair"],
        "batch": SERVICES["closure_batch"],
    }


class TestInvalidPlan:
    def test_ys401_with_nonexistent_plan_rejected(self, services):
        acc = services["accept"]
        with pytest.raises(completion.CompletionError) as exc:
            acc.create_entry({
                "验收编号": "YS-401",
                "养护方案": "不存在-1",
                "验收日期": "2026-12-06",
                "验收结论": "通过",
                "负责人": "检查员",
            })
        assert "不存在-1" in exc.value.message
        assert not [a for a in isolated_store_rows("accept") if a.get("验收编号") == "YS-401"]

    def test_legacy_fake_plan_confirm_blocked(self, services):
        acc = services["accept"]
        # 种子 ACCE-0001 关联的是占位文本，不是真实方案编号
        entry, message = acc.run_action(1, "验收确认")
        assert entry is None
        assert "不存在" in message
        assert acc.get_entry(1)["status"] != "已确认"


def isolated_store_rows(module: str):
    from app.store import store as current_store

    return current_store.rows(module)


class TestSegmentedDelivery:
    def test_seed_world_and_legacy_old_scope(self, services):
        handover = completion.handover_view_for_code("WX-480")
        assert handover["found"] is True
        assert handover["是否持有北幅可立即移交凭据"] is True
        north = handover["北幅"]
        assert north["范围"] == "北幅"
        assert north["施工状态"] == "已完工"
        assert any(d["验收编号"] == "YS-2025-B-07" and d["原交工范围"] == "北半幅"
                   for d in north["已生效验收"])
        south = handover["南幅"]
        assert south["施工状态"] == "施工中"
        assert south["可立即移交"] is False

        old = next(a for a in isolated_store_rows("accept") if a["验收编号"] == "YS-2025-B-07")
        assert old["status"] == "已确认" and old["交工范围"] == "北半幅"

    def test_south_cannot_use_north_evidence(self, services):
        acc = services["accept"]
        with pytest.raises(completion.CompletionError) as exc:
            acc.create_entry({
                "验收编号": "YS-SOUTH", "养护方案": "WX-480",
                "交工范围": "南幅", "交工凭据": "JG-WX480-B-2026",
                "验收日期": "2026-12-06",
            })
        assert "北幅" in exc.value.message and "南幅" in exc.value.message

    def test_north_confirm_writeback_and_once_only(self, services):
        acc = services["accept"]
        entry, _ = acc.create_entry({
            "验收编号": "YS-NORTH-1", "养护方案": "WX-480",
            "交工范围": "北幅", "交工凭据": "JG-WX480-B-2026",
            "验收日期": "2026-12-06", "负责人": "王工程师",
        })
        confirmed, message = acc.run_action(entry["id"], "验收确认")
        assert confirmed["status"] == "已确认"
        assert "回写" in message

        plan = completion.find_plan(isolated_store_rows("repair"), "WX-480")
        north = next(i for i in completion.get_checklist(plan) if i["范围"] == "北幅")
        assert north["验收状态"] == "已确认"
        assert north["验收编号"] == "YS-NORTH-1"
        cred = next(c for c in north["交工凭据"] if c["凭据编号"] == "JG-WX480-B-2026")
        assert cred["已用于验收"] == "YS-NORTH-1"

        # 重复确认幂等
        again, msg = acc.run_action(entry["id"], "验收确认")
        assert again["status"] == "已确认" and "幂等" in msg

        # 同一凭据的第二张验收单不得再确认
        dup, _ = acc.create_entry({
            "验收编号": "YS-NORTH-DUP", "养护方案": "WX-480",
            "交工范围": "北幅", "交工凭据": "JG-WX480-B-2026",
            "验收日期": "2026-12-06",
        })
        blocked, block_msg = acc.run_action(dup["id"], "验收确认")
        assert blocked is None and "只认一次" in block_msg

        # 南幅始终没有完工结果
        handover = completion.handover_view_for_code("WX-480")
        assert handover["南幅"]["可立即移交"] is False


class TestClosureBatch:
    def _make_north_acceptance(self, acc, code="YS-BATCH-N"):
        entry, _ = acc.create_entry({
            "验收编号": code, "养护方案": "WX-480",
            "交工范围": "北幅", "交工凭据": "JG-WX480-B-2026",
            "验收日期": "2026-12-06", "负责人": "王工程师",
        })
        return entry

    def test_batch_accepted_then_finalized_atomically(self, services):
        acc, batch_svc = services["accept"], services["batch"]
        north = self._make_north_acceptance(acc)

        batch, missing = batch_svc.create_entry({
            "批次编号": "PC-S11-TEST", "关联方案": "WX-480",
            "明细": [
                {"事项类型": "方案撤回", "模块": "repair", "动作": "撤回记录",
                 "方案编号": "WX-480"},
                {"事项类型": "北幅验收", "模块": "accept", "动作": "验收确认",
                 "记录id": north["id"], "验收编号": north["验收编号"],
                 "交工范围": "北幅", "交工凭据": "JG-WX480-B-2026"},
            ],
        })
        assert not missing and batch["status"] == "已受理"
        assert all(i["受理状态"] == "已受理" for i in batch["明细"])

        # 受理阶段正式状态不变
        plan = completion.find_plan(isolated_store_rows("repair"), "WX-480")
        assert plan["status"] == "已确认"
        assert acc.get_entry(north["id"])["status"] == "草稿"

        done, message = batch_svc.run_action(batch["id"], "提交办结")
        assert done is not None and done["status"] == "已办结", message
        assert "北幅" in message and "WX-480" in message and "南幅" in message

        plan = completion.find_plan(isolated_store_rows("repair"), "WX-480")
        assert plan["status"] == "已撤回"
        assert acc.get_entry(north["id"])["status"] == "已确认"
        north_item = next(i for i in completion.get_checklist(plan) if i["范围"] == "北幅")
        assert north_item["验收编号"] == north["验收编号"]
        south_item = next(i for i in completion.get_checklist(plan) if i["范围"] == "南幅")
        assert south_item["验收状态"] == "未验收" and south_item["施工状态"] == "施工中"

        # 幂等
        again, msg = batch_svc.run_action(batch["id"], "提交办结")
        assert again["status"] == "已办结" and "幂等" in msg

        handover = completion.handover_view_for_code("WX-480")
        assert handover["撤回终态"] is True
        assert handover["是否持有北幅可立即移交凭据"] is True
        assert handover["最近办结批次"]["状态"] == "已办结"

    def test_batch_rolls_back_when_item_unresolvable(self, services):
        acc, batch_svc = services["accept"], services["batch"]
        # 批次引用不存在的验收记录：整批核对失败并回滚，方案不得被撤回、批次保持已受理。
        batch, _ = batch_svc.create_entry({
            "批次编号": "PC-ROLLBACK", "关联方案": "WX-480",
            "明细": [
                {"事项类型": "方案撤回", "模块": "repair", "方案编号": "WX-480"},
                {"事项类型": "南幅验收", "模块": "accept", "记录id": 999999},
            ],
        })
        done, message = batch_svc.run_action(batch["id"], "提交办结")
        assert done is None
        assert "找不到对应验收记录" in message
        # 整批回滚：方案未被撤回，批次仍停留在已受理
        plan = completion.find_plan(isolated_store_rows("repair"), "WX-480")
        assert plan["status"] == "已确认"
        assert batch_svc.get_entry(batch["id"])["status"] == "已受理"


class TestWithdrawFirstAndReclaim:
    def test_withdrawn_plan_requires_reclaim_then_evidence_rule(self, services):
        acc, rep = services["accept"], services["repair"]
        plan = completion.find_plan(isolated_store_rows("repair"), "WX-480")
        withdrawn, msg = rep.run_action(plan["id"], "撤回记录")
        assert withdrawn["status"] == "已撤回", msg

        entry, _ = acc.create_entry({
            "验收编号": "YS-AFTER-WD", "养护方案": "WX-480",
            "交工范围": "北幅", "交工凭据": "JG-WX480-B-2026",
            "验收日期": "2026-12-06",
        })
        result, message = acc.run_action(entry["id"], "验收确认")
        assert result is None
        assert "重新领办" in message and "已撤回" in message

        record = completion.reclaim_scope("WX-480", "北幅", "JG-WX480-B-2026", "交接员")
        assert record["状态"] == "已领办"
        handover = completion.handover_view_for_code("WX-480")
        assert any(r["凭据编号"] == "JG-WX480-B-2026" for r in handover["重新领办"])
        assert handover["南幅"]["可立即移交"] is False


class TestConcurrency:
    def test_two_concurrent_confirms_same_credential_only_one_wins(self, services):
        acc, rep = services["accept"], services["repair"]
        rep.create_entry({
            "方案编号": "WX-CONC", "病害类型": "并发", "处置措施": "北幅完工",
            "负责人": "t", "完工清单": [{
                "范围": "北幅", "施工状态": "已完工",
                "交工凭据": [{"凭据编号": "JG-CONC", "范围": "北幅", "状态": "有效"}],
                "验收状态": "待验收", "历史验收": [],
            }],
        })
        first, _ = acc.create_entry({"验收编号": "YS-C1", "养护方案": "WX-CONC",
                                     "交工范围": "北幅", "交工凭据": "JG-CONC",
                                     "验收日期": "2026-12-06"})
        second, _ = acc.create_entry({"验收编号": "YS-C2", "养护方案": "WX-CONC",
                                      "交工范围": "北幅", "交工凭据": "JG-CONC",
                                      "验收日期": "2026-12-06"})
        outcomes: dict[str, tuple] = {}
        barrier = threading.Barrier(2)

        def worker(key, eid):
            barrier.wait()
            outcomes[key] = acc.run_action(eid, "验收确认")

        threads = [
            threading.Thread(target=worker, args=("a", first["id"])),
            threading.Thread(target=worker, args=("b", second["id"])),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        wins = [k for k, (entry, _msg) in outcomes.items() if entry is not None]
        assert len(wins) == 1, outcomes
        plan = completion.find_plan(isolated_store_rows("repair"), "WX-CONC")
        item = completion.get_checklist(plan)[0]
        assert item["验收状态"] == "已确认"
        assert item["验收编号"] in ("YS-C1", "YS-C2")
