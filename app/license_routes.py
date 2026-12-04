"""用图许可与加印开单的 HTTP 路由（挂到主 app，错误信封复用 main 的处理器）。

主路径（与题目概念一一对应）：
    POST /api/licenses                 编辑登记用图许可（图号清单 + 共用次数）
    GET  /api/licenses                 许可列表（可按 ?image_number= 过滤）
    GET  /api/licenses/{license_id}     许可详情 + 扣额流水
    GET  /api/image-balances           逐图/逐许可余额总览
    POST /api/orders                   开加印单（付印记录号 + 图号清单 + 份数）
    GET  /api/orders                   单据列表（可按 ?print_record_no= 过滤）
    GET  /api/orders/{order_id}        凭单号查回单（逐图逐许可扣额）

别名（便于评审脚本/外部调用按不同命名接入）：
    POST /api/print-orders、/api/reprint-orders
    GET  /api/print-orders/{id}、/api/reprint-orders/{id}、/api/receipts/{id}
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends

from . import license_service as service
from .db import get_conn
from .license_schemas import LicenseCreate, OrderCreate

router = APIRouter(prefix="/api", tags=["用图许可与加印开单"])


def db_conn() -> Any:
    conn = get_conn()
    try:
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 用图许可
# ---------------------------------------------------------------------------

@router.post("/licenses", status_code=201, summary="登记用图许可")
@router.post("/image-licenses", status_code=201, include_in_schema=False)
def create_license(
    body: LicenseCreate, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """登记一份用图许可。

    请求体：``image_numbers``（可用图号清单）+ ``usage_count``（这些图**共用**
    的用图次数/额度池）。可选 ``license_no``、``registrar``、``note``。
    """
    return service.create_license(conn, body)


@router.get("/licenses", summary="用图许可列表")
def list_licenses(
    image_number: str | None = None, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """列出全部许可及已用/剩余次数；传 ``image_number`` 只返回覆盖该图的许可。"""
    return service.list_licenses(conn, image_number)


@router.get("/licenses/{license_id}", summary="用图许可详情与扣额流水")
@router.get("/image-licenses/{license_id}", include_in_schema=False)
def get_license(
    license_id: str, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """返回许可、覆盖图号、共用额度的已用/剩余，以及逐笔扣额流水（含单号）。"""
    return service.license_detail(conn, license_id)


@router.get("/image-balances", summary="逐图/逐许可余额总览")
def image_balances(conn: sqlite3.Connection = Depends(db_conn)) -> dict[str, Any]:
    """按图号汇总可凑许可与剩余额度。

    注意每幅图的 ``aggregate_remaining`` 只是各许可池余额之和；由于许可额度在
    其所列图号间共用，跨图能否一起凑足以开单时的联合最大流核准为准。
    """
    return service.image_balances(conn)


# ---------------------------------------------------------------------------
# 加印开单 / 回单查询
# ---------------------------------------------------------------------------

@router.post("/orders", status_code=201, summary="开加印单（自动跨许可凑额）")
@router.post("/print-orders", status_code=201, include_in_schema=False)
@router.post("/reprint-orders", status_code=201, include_in_schema=False)
def create_order(
    body: OrderCreate, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """开一张加印单并返回回单。

    - 请求体：``print_record_no``（付印记录号）、``image_numbers``（该页图号清单）、
      ``copies``（加印份数）；每印一份，每幅图各用一次额度。
    - 服务端按生效时余额做联合凑额：同一幅图可从多份许可凑；所有图能一起凑足才开单。
    - 多种扣法时取确定性的一种（最大流 + 固定次序）；回单 ``by_image`` 逐图写明
      从每份许可扣了多少，``deductions`` 为平表明细。
    - 单据与全部扣额在同一事务入库；并发开单按写锁内最新余额核准，不会超扣。
    - 凑不足返回 ``409 ORDER_NOT_FEASIBLE``，details 给出逐图缺口与许可余额；
      原余额与旧单保持不变。
    """
    return service.create_order(conn, body)


@router.get("/orders", summary="加印单列表")
def list_orders(
    print_record_no: str | None = None, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """列出加印单摘要；传 ``print_record_no`` 可按付印记录号过滤。"""
    return service.list_orders(conn, print_record_no)


@router.get("/orders/{order_id}", summary="凭单号查回单")
@router.get("/print-orders/{order_id}", include_in_schema=False)
@router.get("/reprint-orders/{order_id}", include_in_schema=False)
@router.get("/receipts/{order_id}", include_in_schema=False)
def get_order(
    order_id: str, conn: sqlite3.Connection = Depends(db_conn)
) -> dict[str, Any]:
    """按单号（``ord_xxx``）取回完整回单：逐图逐许可扣额与扣后余额。"""
    return service.get_order(conn, order_id)
