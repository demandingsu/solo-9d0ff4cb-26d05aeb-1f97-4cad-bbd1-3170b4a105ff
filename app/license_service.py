"""用图许可登记与加印开单业务逻辑。

核心不变量
----------
1. 许可的 ``usage_count`` 是其所列图号**共用**的额度池；许可剩余余额 =
   ``usage_count - SUM(license_allocations.amount)``（按许可跨所有图汇总）。
2. 开单在单个 ``BEGIN IMMEDIATE`` 写事务内完成“按生效时余额规划 → 写单据 →
   写全部扣额明细 → 提交”；并发开单在 SQLite 写锁上串行，后到者读到的是
   前者已提交的最新余额，因此不会超扣。
3. 规划不可行时只做只读核算并回滚（本连接无任何写入），返回 409
   ``ORDER_NOT_FEASIBLE`` 与逐图/逐许可原因；原余额与既有单据不受影响。
4. 每张单的完整回单（逐图 → 逐许可扣额 + 扣后余额）以 JSON 落
   ``print_orders.receipt_json``，凭单号 ``ord_xxx`` 可随时查回同一份回单。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .allocation import AllocationInfeasible, Pool, plan_allocations
from .db import dumps_json, loads_json, new_id, now_iso
from .license_schemas import LicenseCreate, OrderCreate
from .schemas import APIError


# ---------------------------------------------------------------------------
# 序列化 / 读取
# ---------------------------------------------------------------------------

def _license_base(row: sqlite3.Row, image_numbers: list[str], used: int) -> dict[str, Any]:
    quota = int(row["usage_count"])
    return {
        "id": row["id"],
        "license_no": row["license_no"],
        "registrar": row["registrar"],
        "image_numbers": image_numbers,
        "usage_count": quota,
        "used_count": int(used),
        "remaining_count": quota - int(used),
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _memberships(conn: sqlite3.Connection, license_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT image_number FROM license_images WHERE license_id = ? "
        "ORDER BY sort_order, rowid",
        (license_id,),
    ).fetchall()
    return [r["image_number"] for r in rows]


def _used_map(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT license_id, COALESCE(SUM(amount), 0) AS used "
        "FROM license_allocations GROUP BY license_id"
    ).fetchall()
    return {r["license_id"]: int(r["used"]) for r in rows}


def get_license_or_404(conn: sqlite3.Connection, license_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM image_licenses WHERE id = ?", (license_id,)).fetchone()
    if row is None:
        raise APIError(404, "LICENSE_NOT_FOUND", f"用图许可不存在: {license_id}")
    return row


def license_detail(conn: sqlite3.Connection, license_id: str) -> dict[str, Any]:
    row = get_license_or_404(conn, license_id)
    images = _memberships(conn, license_id)
    used = _used_map(conn).get(license_id, 0)
    view = _license_base(row, images, used)
    alloc_rows = conn.execute(
        """
        SELECT a.id AS allocation_id, a.order_id, a.image_number, a.amount,
               a.created_at AS allocated_at,
               o.print_record_no, o.copies AS order_copies, o.status AS order_status
        FROM license_allocations a
        JOIN print_orders o ON o.id = a.order_id
        WHERE a.license_id = ?
        ORDER BY a.created_at, a.rowid
        """,
        (license_id,),
    ).fetchall()
    view["allocations"] = [dict(r) for r in alloc_rows]
    view["order_count"] = len({r["order_id"] for r in alloc_rows})
    return view


def list_licenses(conn: sqlite3.Connection, image_number: str | None = None) -> dict[str, Any]:
    used_map = _used_map(conn)
    if image_number:
        rows = conn.execute(
            """
            SELECT l.* FROM image_licenses l
            JOIN license_images li ON li.license_id = l.id
            WHERE li.image_number = ?
            ORDER BY l.created_at, l.rowid
            """,
            (image_number.strip(),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM image_licenses ORDER BY created_at, rowid"
        ).fetchall()
    items = []
    for r in rows:
        items.append(_license_base(r, _memberships(conn, r["id"]), used_map.get(r["id"], 0)))
    return {"items": items, "count": len(items)}


def image_balances(conn: sqlite3.Connection) -> dict[str, Any]:
    """按图号汇总：每幅图被哪些许可覆盖、各许可剩余多少（注意共享池耦合）。"""
    used_map = _used_map(conn)
    lic_rows = conn.execute("SELECT * FROM image_licenses ORDER BY created_at, rowid").fetchall()
    licenses = [
        _license_base(r, _memberships(conn, r["id"]), used_map.get(r["id"], 0)) for r in lic_rows
    ]
    by_image: dict[str, list[dict[str, Any]]] = {}
    for lic in licenses:
        for img in lic["image_numbers"]:
            by_image.setdefault(img, []).append(
                {
                    "license_id": lic["id"],
                    "license_no": lic["license_no"],
                    "remaining": lic["remaining_count"],
                    "usage_count": lic["usage_count"],
                }
            )
    images = [
        {
            "image_number": img,
            "covering_licenses": covers,
            "aggregate_remaining": sum(c["remaining"] for c in covers),
            # 注意：aggregate 是各许可池余额的简单相加；共享池跨图占用时，
            # 真正能否凑足要以开单时的联合最大流核准为准。
            "pool_shared": True,
        }
        for img, covers in sorted(by_image.items())
    ]
    return {"images": images, "licenses": licenses}


# ---------------------------------------------------------------------------
# 登记许可
# ---------------------------------------------------------------------------

def create_license(conn: sqlite3.Connection, payload: LicenseCreate) -> dict[str, Any]:
    license_id = new_id("lic")
    ts = now_iso()
    conn.execute(
        """
        INSERT INTO image_licenses
            (id, license_no, registrar, usage_count, note, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            license_id,
            payload.license_no,
            payload.registrar,
            payload.usage_count,
            payload.note,
            ts,
        ),
    )
    conn.executemany(
        "INSERT INTO license_images (license_id, image_number, sort_order) VALUES (?, ?, ?)",
        [(license_id, img, i) for i, img in enumerate(payload.image_numbers)],
    )
    conn.commit()
    return license_detail(conn, license_id)


# ---------------------------------------------------------------------------
# 开单（核心事务）
# ---------------------------------------------------------------------------

def _load_pools(conn: sqlite3.Connection) -> list[Pool]:
    """读取全部许可及其当前已用额度，按创建顺序编号作为确定性规划次序。"""
    used_map = _used_map(conn)
    rows = conn.execute("SELECT * FROM image_licenses ORDER BY created_at, rowid").fetchall()
    pools: list[Pool] = []
    for seq, r in enumerate(rows):
        pools.append(
            Pool(
                license_id=r["id"],
                quota=int(r["usage_count"]),
                used=used_map.get(r["id"], 0),
                images=tuple(_memberships(conn, r["id"])),
                seq=seq,
            )
        )
    return pools


def _receipt_from_order_row(row: sqlite3.Row) -> dict[str, Any]:
    receipt = loads_json(row["receipt_json"], {})
    # 以列为准补全单号等冗余字段，保证凭单号查到的回单完整。
    receipt.setdefault("order_id", row["id"])
    receipt.setdefault("order_no", row["id"])
    receipt.setdefault("print_record_no", row["print_record_no"])
    receipt.setdefault("image_numbers", loads_json(row["image_numbers"], []))
    receipt.setdefault("copies", row["copies"])
    receipt.setdefault("creator", row["creator"])
    receipt.setdefault("note", row["note"])
    receipt.setdefault("status", row["status"])
    receipt.setdefault("created_at", row["created_at"])
    return receipt


def create_order(conn: sqlite3.Connection, payload: OrderCreate) -> dict[str, Any]:
    images = list(payload.image_numbers)  # 已由 schema 去空、去重、strip
    copies = payload.copies

    # 立即取写锁：与其它开单事务串行化。busy_timeout 让并发请求排队等待，
    # 而不是立刻 SQLITE_BUSY；锁内读到的余额即“生效时的余额”。
    # 本连接仅用于本次请求；切到 autocommit 模式由我们显式控制事务，
    # 避免 sqlite3 遗留隔离级别的隐式 BEGIN 与 BEGIN IMMEDIATE 冲突。
    conn.isolation_level = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        pools = _load_pools(conn)
        try:
            deductions = plan_allocations(images, copies, pools)
        except AllocationInfeasible as exc:
            conn.rollback()
            raise APIError(
                409,
                "ORDER_NOT_FEASIBLE",
                "现有用图许可无法为该页所有图一起凑足加印额度，开单未成立。",
                exc.details,
            )

        order_id = new_id("ord")
        ts = now_iso()
        pool_by_id = {p.license_id: p for p in pools}
        license_meta = {
            r["id"]: r
            for r in conn.execute("SELECT * FROM image_licenses").fetchall()
        }

        # 组装回单：逐图写明从哪份许可扣多少。
        by_image: list[dict[str, Any]] = []
        flat_deductions: list[dict[str, Any]] = []
        alloc_rows: list[tuple[Any, ...]] = []
        for img in images:
            img_deds = [d for d in deductions if d.image_number == img]
            img_deds.sort(key=lambda d: pool_by_id[d.license_id].seq)
            ded_views = []
            for d in img_deds:
                alloc_id = new_id("alc")
                lic_row = license_meta[d.license_id]
                ded_view = {
                    "allocation_id": alloc_id,
                    "license_id": d.license_id,
                    "license_no": lic_row["license_no"],
                    "image_number": img,
                    "amount": d.amount,
                    "created_at": ts,
                }
                ded_views.append(
                    {"license_id": d.license_id, "license_no": lic_row["license_no"], "amount": d.amount}
                )
                flat_deductions.append(ded_view)
                alloc_rows.append((alloc_id, order_id, d.license_id, img, d.amount, ts))
            by_image.append(
                {
                    "image_number": img,
                    "required": copies,
                    "allocated": sum(d["amount"] for d in ded_views),
                    "deductions": ded_views,
                }
            )

        touched = sorted({d.license_id for d in deductions}, key=lambda lid: pool_by_id[lid].seq)
        licenses_after = []
        for lid in touched:
            p = pool_by_id[lid]
            deducted = sum(d.amount for d in deductions if d.license_id == lid)
            used_after = p.used + deducted
            licenses_after.append(
                {
                    "license_id": lid,
                    "license_no": license_meta[lid]["license_no"],
                    "usage_count": p.quota,
                    "used_before": p.used,
                    "deducted_in_this_order": deducted,
                    "used_after": used_after,
                    "remaining_after": p.quota - used_after,
                }
            )

        receipt = {
            "order_id": order_id,
            "order_no": order_id,
            "print_record_no": payload.print_record_no,
            "image_numbers": images,
            "copies": copies,
            "required_per_image": copies,
            "status": "issued",
            "creator": payload.creator,
            "note": payload.note,
            "created_at": ts,
            "allocation_strategy": "deterministic_max_flow_dinic",
            "summary": {
                "image_count": len(images),
                "required_units": len(images) * copies,
                "allocation_rows": len(deductions),
                "licenses_used": len(touched),
                "total_deducted_units": sum(d.amount for d in deductions),
            },
            "by_image": by_image,
            "deductions": flat_deductions,
            "licenses_after": licenses_after,
        }

        conn.execute(
            """
            INSERT INTO print_orders
                (id, print_record_no, image_numbers, copies, creator, note,
                 status, receipt_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'issued', ?, ?)
            """,
            (
                order_id,
                payload.print_record_no,
                dumps_json(images),
                copies,
                payload.creator,
                payload.note,
                dumps_json(receipt),
                ts,
            ),
        )
        conn.executemany(
            """
            INSERT INTO license_allocations
                (id, order_id, license_id, image_number, amount, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            alloc_rows,
        )
        conn.commit()
    except APIError:
        raise
    except Exception:
        conn.rollback()
        raise

    row = conn.execute("SELECT * FROM print_orders WHERE id = ?", (order_id,)).fetchone()
    return _receipt_from_order_row(row)


def get_order(conn: sqlite3.Connection, order_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM print_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise APIError(404, "ORDER_NOT_FOUND", f"加印单/单号不存在: {order_id}")
    return _receipt_from_order_row(row)


def list_orders(conn: sqlite3.Connection, print_record_no: str | None = None) -> dict[str, Any]:
    if print_record_no:
        rows = conn.execute(
            "SELECT * FROM print_orders WHERE print_record_no = ? ORDER BY created_at, rowid DESC",
            (print_record_no.strip(),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM print_orders ORDER BY created_at DESC, rowid DESC"
        ).fetchall()
    items = []
    for r in rows:
        images = loads_json(r["image_numbers"], [])
        alloc_count = conn.execute(
            "SELECT COUNT(*) AS n FROM license_allocations WHERE order_id = ?", (r["id"],)
        ).fetchone()["n"]
        items.append(
            {
                "order_id": r["id"],
                "order_no": r["id"],
                "print_record_no": r["print_record_no"],
                "image_numbers": images,
                "image_count": len(images),
                "copies": r["copies"],
                "required_units": len(images) * r["copies"],
                "allocation_rows": alloc_count,
                "status": r["status"],
                "creator": r["creator"],
                "note": r["note"],
                "created_at": r["created_at"],
            }
        )
    return {"items": items, "count": len(items)}
