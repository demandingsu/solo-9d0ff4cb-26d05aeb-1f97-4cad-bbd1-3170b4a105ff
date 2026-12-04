"""用图许可 + 加印开单 API 测试（TestClient + 临时 SQLite）。

运行（项目根目录）：
    python -m pytest tests/test_licenses.py -q
全量：
    python -m pytest tests/ -q

覆盖：
- 许可登记/校验/列表/详情/404 与字段、路径别名；
- 交叉许可联合凑额（含“朴素逐图贪心会错、最大流正确”的构造）；
- 同一图从多份许可凑、确定性扣法；
- 凑不足 409 的原因结构，且余额/旧单原样保留；
- 凭单号回单查询、列表过滤、余额总览；
- 规划器与暴力枚举参考实现对随机小实例的一致性；
- 单据与扣额同事务落库（直接查 SQLite 核对）。
真实多线程并发争用见 tests/test_license_concurrency.py（起真实 uvicorn 子进程）。
"""

from __future__ import annotations

import itertools
import os
import random
import sqlite3
import tempfile
import uuid

# 必须在导入 app 之前指定独立数据库，避免污染 data/proofread.db。
_TMP_DIR = tempfile.mkdtemp(prefix="license-test-")
os.environ["DB_PATH"] = os.path.join(_TMP_DIR, "license_test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.allocation import Pool, plan_allocations  # noqa: E402
from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402

init_db()  # 显式建表（本模块可能先于/后于其它测试模块被收集）


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def post(client, path, payload):
    return client.post(path, json=payload)


def make_license(client, images, usage_count, **extra):
    payload = {"image_numbers": images, "usage_count": usage_count}
    payload.update(extra)
    r = post(client, "/api/licenses", payload)
    assert r.status_code == 201, r.text
    return r.json()


def make_order(client, record, images, copies, **extra):
    payload = {"print_record_no": record, "image_numbers": images, "copies": copies}
    payload.update(extra)
    return post(client, "/api/orders", payload)


def assert_receipt_invariants(client, receipt):
    """对回单做独立不变量核对（不依赖服务端算法）。"""
    assert receipt["status"] == "issued"
    copies = receipt["copies"]
    lic_cache: dict[str, dict] = {}
    for img_block in receipt["by_image"]:
        assert img_block["required"] == copies
        assert img_block["allocated"] == copies
        total = 0
        for d in img_block["deductions"]:
            assert d["amount"] > 0
            total += d["amount"]
            lic = lic_cache.setdefault(
                d["license_id"],
                client.get(f"/api/licenses/{d['license_id']}").json(),
            )
            assert img_block["image_number"] in lic["image_numbers"]
        assert total == copies
    # 平表明细与 by_image 一致
    flat_sum = sum(d["amount"] for d in receipt["deductions"])
    assert flat_sum == len(receipt["image_numbers"]) * copies
    # 扣后余额非负且与 licenses_after 自洽
    for block in receipt["licenses_after"]:
        assert block["remaining_after"] == block["usage_count"] - block["used_after"]
        assert block["used_after"] == block["used_before"] + block["deducted_in_this_order"]
        assert block["remaining_after"] >= 0


# ---------------------------------------------------------------------------
# 许可登记与校验
# ---------------------------------------------------------------------------

def test_license_registration_and_views(client):
    lic = make_license(
        client,
        ["IMG-A", "IMG-B"],
        6,
        license_no="LIC-2026-001",
        registrar="编辑·林",
        note="P03 交叉授权",
    )
    assert lic["id"].startswith("lic_")
    assert lic["license_no"] == "LIC-2026-001"
    assert lic["registrar"] == "编辑·林"
    assert lic["image_numbers"] == ["IMG-A", "IMG-B"]
    assert lic["usage_count"] == 6
    assert lic["used_count"] == 0 and lic["remaining_count"] == 6

    lst = client.get("/api/licenses").json()
    assert any(x["id"] == lic["id"] for x in lst["items"])
    assert lst["count"] >= 1

    filtered = client.get("/api/licenses", params={"image_number": "IMG-A"}).json()
    assert [x["id"] for x in filtered["items"]] == [lic["id"]]
    assert client.get("/api/licenses", params={"image_number": "IMG-NOPE"}).json()["items"] == []

    detail = client.get(f"/api/licenses/{lic['id']}")
    assert detail.status_code == 200
    assert detail.json()["allocations"] == [] and detail.json()["order_count"] == 0

    assert client.get("/api/licenses/lic_missing").status_code == 404
    assert client.get("/api/licenses/lic_missing").json()["error"]["code"] == "LICENSE_NOT_FOUND"


def test_license_validation_errors(client):
    assert post(client, "/api/licenses", {"image_numbers": ["A"], "usage_count": 0}).status_code == 422
    assert post(client, "/api/licenses", {"image_numbers": ["A"], "usage_count": -3}).status_code == 422
    assert post(client, "/api/licenses", {"usage_count": 5}).status_code == 422
    assert post(client, "/api/licenses", {"image_numbers": [], "usage_count": 5}).status_code == 422
    assert post(client, "/api/licenses", {"image_numbers": ["A", "  "], "usage_count": 5}).status_code == 422
    dup = post(client, "/api/licenses", {"image_numbers": ["A", "A"], "usage_count": 5})
    assert dup.status_code == 422  # 重复图号


def test_alias_field_names_and_route_aliases(client):
    # 别名请求字段：image_ids / quota / print_record_id / reprint_copies
    r = post(
        client,
        "/api/licenses",
        {"license_code": "LIC-ALIAS-1", "editor": "别名编辑", "image_ids": ["AL1", "AL2"], "quota": 3},
    )
    assert r.status_code == 201, r.text
    lic = r.json()
    assert lic["license_no"] == "LIC-ALIAS-1" and lic["registrar"] == "别名编辑"
    assert lic["image_numbers"] == ["AL1", "AL2"] and lic["usage_count"] == 3

    # 许可路径别名 /api/image-licenses（POST 与 GET 详情）
    r_alias_lic = post(
        client,
        "/api/image-licenses",
        {"license_no": "LIC-ALIAS-1B", "image_numbers": ["AL1B"], "usage_count": 1},
    )
    assert r_alias_lic.status_code == 201, r_alias_lic.text
    aliased_id = r_alias_lic.json()["id"]
    assert client.get(f"/api/image-licenses/{aliased_id}").status_code == 200

    r = post(
        client,
        "/api/print-orders",
        {"print_record_id": "PR-ALIAS-1", "image_ids": ["AL1", "AL2"], "reprint_copies": 1},
    )
    assert r.status_code == 201, r.text
    order = r.json()
    assert order["print_record_no"] == "PR-ALIAS-1" and order["copies"] == 1

    # 回单别名路径
    assert client.get(f"/api/receipts/{order['order_id']}").status_code == 200
    assert client.get(f"/api/print-orders/{order['order_id']}").status_code == 200
    assert client.get(f"/api/reprint-orders/{order['order_id']}").status_code == 200

    # 另一个开单别名 + 规范路径查询（用独立图号，避免与上一单共用池余额冲突）
    make_license(client, ["AL3"], 5, license_no="LIC-ALIAS-3")
    r2 = post(
        client,
        "/api/reprint-orders",
        {"record_no": "PR-ALIAS-2", "images": ["AL3"], "quantity": 2},
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["copies"] == 2
    got = client.get(f"/api/orders/{r2.json()['order_id']}")
    assert got.status_code == 200 and got.json()["copies"] == 2


# ---------------------------------------------------------------------------
# 交叉许可凑额
# ---------------------------------------------------------------------------

def test_cross_license_forced_split_naive_greedy_trap(client):
    """经典构造：L1={X,Y} 池 1，L2={Y} 池 1；单按请求顺序先占 L1 会错。

    正确联合规划：X 只能由 L1 供 → X←L1(1)；Y 由 L2 供 → Y←L2(1)。
    故意把清单顺序写成 [Y, X]，验证服务端做的是联合可行性而非逐图贪心。
    """
    run = uuid.uuid4().hex[:8]
    x, y = f"TRAP-X-{run}", f"TRAP-Y-{run}"
    l1 = make_license(client, [x, y], 1, license_no=f"TRAP-L1-{run}")
    l2 = make_license(client, [y], 1, license_no=f"TRAP-L2-{run}")

    r = make_order(client, f"PR-TRAP-{run}", [y, x], 1)
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert_receipt_invariants(client, receipt)

    by_image = {b["image_number"]: b for b in receipt["by_image"]}
    assert by_image[y]["deductions"] == [
        {"license_id": l2["id"], "license_no": f"TRAP-L2-{run}", "amount": 1}
    ]
    assert by_image[x]["deductions"] == [
        {"license_id": l1["id"], "license_no": f"TRAP-L1-{run}", "amount": 1}
    ]
    assert receipt["summary"] == {
        "image_count": 2,
        "required_units": 2,
        "allocation_rows": 2,
        "licenses_used": 2,
        "total_deducted_units": 2,
    }

    # 凭单号可查，且与开单回单逐字一致（同一份持久化回单）
    got = client.get(f"/api/orders/{receipt['order_id']}")
    assert got.status_code == 200
    assert got.json() == receipt
    assert client.get("/api/orders/ord_missing").status_code == 404


def test_one_image_aggregated_from_three_licenses_deterministic(client):
    run = uuid.uuid4().hex[:8]
    z = f"SPLIT-Z-{run}"
    la = make_license(client, [z], 2, license_no=f"SPLIT-A-{run}")
    lb = make_license(client, [z], 3, license_no=f"SPLIT-B-{run}")
    lc = make_license(client, [z], 4, license_no=f"SPLIT-C-{run}")

    r = make_order(client, f"PR-SPLIT-{run}", [z], 7)
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert_receipt_invariants(client, receipt)
    deds = receipt["by_image"][0]["deductions"]
    # 固定许可次序下的确定性扣法：2 + 3 + 2
    assert [(d["license_id"], d["amount"]) for d in deds] == [
        (la["id"], 2),
        (lb["id"], 3),
        (lc["id"], 2),
    ]
    after = {b["license_id"]: b for b in receipt["licenses_after"]}
    assert after[la["id"]]["remaining_after"] == 0
    assert after[lb["id"]]["remaining_after"] == 0
    assert after[lc["id"]]["remaining_after"] == 2


def test_joint_cross_license_plan_and_persistence(client):
    """三份交叉许可 + 三图两版：核验回单、API 余额与 SQLite 明细三方一致。"""
    run = uuid.uuid4().hex[:8]
    a, b, c = f"JC-A-{run}", f"JC-B-{run}", f"JC-C-{run}"
    l1 = make_license(client, [a, b], 4, license_no=f"JC-L1-{run}")
    l2 = make_license(client, [b, c], 3, license_no=f"JC-L2-{run}")
    l3 = make_license(client, [c, f"JC-D-{run}"], 2, license_no=f"JC-L3-{run}")

    r = make_order(client, f"PR-JC-{run}", [a, b, c], 2)
    assert r.status_code == 201, r.text
    receipt = r.json()
    assert_receipt_invariants(client, receipt)

    # 直接核对数据库：单据 1 行、扣额行与回单一致、总额正确
    db = sqlite3.connect(os.environ["DB_PATH"])
    db.row_factory = sqlite3.Row
    order_row = db.execute(
        "SELECT * FROM print_orders WHERE id = ?", (receipt["order_id"],)
    ).fetchone()
    assert order_row is not None and order_row["print_record_no"] == f"PR-JC-{run}"
    alloc_rows = db.execute(
        "SELECT license_id, image_number, amount FROM license_allocations WHERE order_id = ?",
        (receipt["order_id"],),
    ).fetchall()
    db_total = sum(r_["amount"] for r_ in alloc_rows)
    assert db_total == 6
    assert {(r_["license_id"], r_["image_number"], r_["amount"]) for r_ in alloc_rows} == {
        (d["license_id"], d["image_number"], d["amount"]) for d in receipt["deductions"]
    }
    # 余额由明细求和，不超额度
    for lic_id, quota in [(l1["id"], 4), (l2["id"], 3), (l3["id"], 2)]:
        used = db.execute(
            "SELECT COALESCE(SUM(amount),0) AS u FROM license_allocations WHERE license_id=?",
            (lic_id,),
        ).fetchone()["u"]
        assert used <= quota
    db.close()

    # 余额总览端点（取开单后的最新余额）
    balances = client.get("/api/image-balances").json()
    img_map = {x["image_number"]: x for x in balances["images"]}
    l1_after = client.get(f"/api/licenses/{l1['id']}").json()
    assert img_map[a]["aggregate_remaining"] == l1_after["remaining_count"]  # 只有 L1 覆盖 A
    assert l1_after["remaining_count"] == 0  # A2+B2 正好打满 L1 的池 4
    assert len(img_map[b]["covering_licenses"]) == 2


# ---------------------------------------------------------------------------
# 开不成：原因 + 余额/旧单保留
# ---------------------------------------------------------------------------

def test_infeasible_order_explains_and_preserves_state(client):
    run = uuid.uuid4().hex[:8]
    a, b = f"NF-A-{run}", f"NF-B-{run}"
    lic = make_license(client, [a, b], 3, license_no=f"NF-L1-{run}")

    # 先成功开一单：A、B 各 2 份 → 共 4 单位 > 池 3？不行，先开 copies=1（用 2）
    ok = make_order(client, f"PR-NF-OK-{run}", [a, b], 1)
    assert ok.status_code == 201, ok.text
    ok_receipt = ok.json()

    detail = client.get(f"/api/licenses/{lic['id']}").json()
    assert detail["used_count"] == 2 and detail["remaining_count"] == 1

    # 再开 copies=2：每图需 2，共 4；池只剩 1 → 409 且原因结构化
    bad = make_order(client, f"PR-NF-BAD-{run}", [a, b], 2)
    assert bad.status_code == 409
    err = bad.json()["error"]
    assert err["code"] == "ORDER_NOT_FEASIBLE"
    details = err["details"]
    assert details["reason"] == "INSUFFICIENT_LICENSE_QUOTA"
    assert details["required_units"] == 4
    assert details["total_remaining_units"] == 1
    assert len(details["image_status"]) == 2
    assert any(u["image_number"] == a for u in details["unmet_images"])
    assert any(e["license_id"] == lic["id"] for e in details["exhausted_licenses"])
    assert "无法" in err["message"]

    # 原余额不变
    detail2 = client.get(f"/api/licenses/{lic['id']}").json()
    assert detail2["used_count"] == 2 and detail2["remaining_count"] == 1
    # 旧单照常可查，失败单没有入库
    assert client.get(f"/api/orders/{ok_receipt['order_id']}").status_code == 200
    orders = client.get("/api/orders", params={"print_record_no": f"PR-NF-BAD-{run}"}).json()
    assert orders["count"] == 0
    orders_ok = client.get("/api/orders", params={"print_record_no": f"PR-NF-OK-{run}"}).json()
    assert orders_ok["count"] == 1 and orders_ok["items"][0]["order_id"] == ok_receipt["order_id"]


def test_uncovered_image_rejected(client):
    run = uuid.uuid4().hex[:8]
    make_license(client, [f"COVERED-{run}"], 5)
    r = make_order(client, f"PR-NOCOV-{run}", [f"GHOST-{run}"], 1)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "ORDER_NOT_FEASIBLE"
    assert r.json()["error"]["details"]["image_status"][0]["covering_licenses"] == []


def test_order_validation(client):
    assert make_order(client, "PR-X", ["A"], 0).status_code == 422
    assert make_order(client, "PR-X", ["A"], -1).status_code == 422
    assert make_order(client, "PR-X", [], 1).status_code == 422
    assert make_order(client, "", ["A"], 1).status_code == 422
    assert make_order(client, "PR-X", ["A", "A"], 1).status_code == 422


# ---------------------------------------------------------------------------
# 规划器 vs 暴力枚举参考实现（随机小实例）
# ---------------------------------------------------------------------------

def _brute_feasible(images, copies, pools):
    """枚举所有 图→许可 扣额，判断是否存在合法方案；返回任一方案或 None。"""
    edges = [(p, img) for p in pools for img in images if img in p.images]
    ranges = [range(0, min(copies, p.remaining) + 1) for p, _ in edges]
    for combo in itertools.product(*ranges):
        alloc = {e: amt for e, amt in zip(edges, combo)}
        ok = True
        for img in images:
            if sum(amt for (p, i), amt in alloc.items() if i == img) != copies:
                ok = False
                break
        if not ok:
            continue
        for p in pools:
            if sum(amt for (pp, _), amt in alloc.items() if pp is p) > p.remaining:
                ok = False
                break
        if ok:
            return alloc
    return None


def test_solver_matches_brute_force_random():
    rng = random.Random(20261204)
    for case in range(300):
        m = rng.randint(1, 3)
        images = [f"img{i}" for i in range(m)]
        copies = rng.randint(1, 2)
        nlic = rng.randint(1, 3)
        pools = []
        for seq in range(nlic):
            covered = tuple(img for img in images if rng.random() < 0.7) or (images[0],)
            quota = rng.randint(1, 4)
            used = rng.randint(0, quota)  # 已用部分使剩余 = quota-used
            pools.append(Pool(f"lic{case}_{seq}", quota, used, covered, seq))
        brute = _brute_feasible(images, copies, pools)
        try:
            plan = plan_allocations(images, copies, pools)
            solver_feasible = True
        except Exception as exc:  # AllocationInfeasible
            solver_feasible = False
            plan = None
            assert type(exc).__name__ == "AllocationInfeasible"
        assert solver_feasible == (brute is not None), (case, images, copies, pools)
        if solver_feasible:
            from app.allocation import check_plan

            problems = check_plan(images, copies, pools, plan)
            assert problems == [], (case, problems, plan)
            # 确定性：同输入两次规划完全一致
            again = plan_allocations(images, copies, pools)
            assert [(d.license_id, d.image_number, d.amount) for d in again] == [
                (d.license_id, d.image_number, d.amount) for d in plan
            ]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
