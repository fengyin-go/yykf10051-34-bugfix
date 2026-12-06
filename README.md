# 路面检测协作台

检测员协同记录路面裂缝、坑槽和车辙检测数据，分段评定路况等级并核对养护建议。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 路段划分 | `segment` | 路段 | 路段编号、起点桩号、终点桩号 |
| 裂缝记录 | `crack` | 裂缝 | 裂缝编号、裂缝类型、裂缝长度 |
| 坑槽标记 | `pothole` | 坑槽 | 坑槽编号、坑槽面积、坑槽深度 |
| 车辙测量 | `rut` | 车辙 | 车辙编号、车辙深度、车辙宽度 |
| 路况评级 | `grade` | 路况评级 | 评级编号、路段编号、评定等级 |
| 养护方案 | `repair` | 养护方案 | 方案编号、病害类型、处置措施 |
| 纹理检测 | `texture` | 纹理 | 纹理编号、构造深度、摩擦系数 |
| 弯沉检测 | `deflection` | 弯沉 | 弯沉编号、弯沉数值、加载轴重 |
| 芯样采集 | `core` | 芯样 | 芯样编号、采集位置、芯样直径 |
| 标线评估 | `marking` | 标线 | 标线编号、标线类型、逆反射值 |
| 排水设施 | `drainage` | 排水设施 | 设施编号、设施类型、堵塞程度 |
| 材料取样 | `material` | 材料取样 | 取样编号、材料类型、取样日期 |
| 接缝检查 | `joint` | 接缝 | 接缝编号、接缝类型、嵌缝料状态 |
| 日常巡查 | `patrol` | 巡查 | 巡查编号、巡查路线、巡查日期 |
| 抗滑检测 | `skid` | 抗滑检测 | 检测编号、摆式摩擦值、检测速度 |
| 平整度测量 | `roughness` | 平整度 | 测量编号、IRI值、测量长度 |
| 桥面检测 | `bridge` | 桥面 | 桥面编号、桥面铺装、伸缩缝状态 |
| 气候记录 | `climate` | 气候 | 记录日期、气温读数、降水量值 |
| 完工验收 | `accept` | 完工验收 | 验收编号、养护方案、验收日期 |
| 费用台账 | `budget` | 费用台账 | 台账编号、费用类别、发生金额 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 完工验收 × 养护方案分段办结（S11）

完工验收不再允许关联不存在的养护方案，也不允许用一个分段的交工凭据给另一个
未完工分段出结论。核对链全部落在 `app/services/completion.py`，由
`accept` / `closure_batch` 服务沿既有登记与动作调用链调用：

- 验收登记（`POST /api/accept`）与列表“验收确认”（`POST /api/accept/{id}/actions`）
  都会按 `养护方案`（方案编号）回查 `repair` 记录；方案不存在时统一返回
  `{ok:false,message}`，不产生有效验收回执，记录也不落库。
- 养护方案记录携带结构化 `完工清单`：每个分段有 `范围`（兼容历史旧范围
  `北半幅→北幅`）、`施工状态`、`交工凭据`（凭据编号/范围/状态/核销去向）
  与验收回写。验收单新增字段 `交工范围`、`交工凭据`；证据链要求“方案真实
  → 范围在清单内 → 该分段已完工 → 凭据属于该范围且有效”。北幅凭据办南幅
  会被明确拒绝。
- 验收确认在单个跨模块 SQLite 事务（`Store.transaction`）内完成验收单状态
  流转并把结果回写完工清单；同一凭据 / 同一在办范围只认一次已确认交工，
  重复确认同一验收单幂等。
- 办结批次模块 `closure_batch`（前端导航“办结批次”）：明细先受理为
  `已受理/待办结`，不改动正式状态；`POST /api/closure_batch/{id}/actions`
  提交 `提交办结` 后原子生效（先分段验收回写，再落方案撤回终态），任一事项
  不成立整批回滚。也可用语义化接口：
  - `GET /api/completion/plans/{方案编号}`：从方案回读施工/验收各自状态；
  - `GET /api/completion/handover/{方案编号}`：养护交接视图（北幅是否持有
    可立即移交凭据、撤回终态、重新领办、南幅无结果）；
  - `POST /api/completion/batches`、`POST /api/completion/batches/{id}/items`、
    `POST /api/completion/batches/{id}/finalize`；
  - `POST /api/completion/reclaim`：撤回先形成终态后，凭已有交工证据重新领办。
- 种子数据含场景 `WX-480`（北幅已完工、凭据 `JG-WX480-B-2026` 有效，
  南幅施工中）与历史已签验收 `YS-2025-B-07`（原交工范围 `北半幅`、旧凭据
  `JG-WX480-B-OLD`），旧范围资料仍可按原范围查回并映射到北幅核对。
- 回归测试见 `backend/tests/test_s11_completion.py`（隔离临时库，覆盖
  YS-401/不存在-1 拒收、南北范围隔离、回写与一次性、批次原子办结与回滚、
  撤回后重新领办、并发双确认只成一次）。

