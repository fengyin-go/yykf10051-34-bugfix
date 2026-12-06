"""业务路由汇总：通用资源路由按模块 key 分派，分段办结路由提供领域化入口。"""
from __future__ import annotations

from app.routers import completion, resource

# completion 的具体路径先注册，避免被 /api/{module} 动态路由抢先匹配。
ROUTERS = [completion, resource]
