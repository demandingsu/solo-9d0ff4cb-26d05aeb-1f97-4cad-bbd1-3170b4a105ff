#!/usr/bin/env python3
"""用图许可 + 加印开单 的端到端实测脚本（仅 Python 标准库）。

对已启动的 API（本地 uvicorn 或 docker compose 映射的 http://localhost:8000）
发真实 HTTP 请求，逐点断言：

  1. /health、/docs、/openapi.json 与新路径；
  2. 许可登记与 422 校验、字段/路径别名；
  3. 交叉许可联合凑额：确定性扣法的精确断言（含“朴素逐图贪心陷阱”）；
  4. 同一图从三份许可凑 7 份（2+3+2）；
  5. 凑不足 → 409 ORDER_NOT_FEASIBLE 且原因结构化；余额与旧单原样保留；
  6. 凭单号查回单，POST 响应与 GET 回单一致；
  7. 真实多线程并发争用：20 单抢 5 额度（恰好 5 成 15 败）、
     两份额度 3+3 的许可被 10 单并发争抢（恰好 6 成 4 败、无超扣）。

用法：
    python3 scripts/demo_license_flow.py                # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/demo_license_flow.py
    python3 scripts/demo_license_flow.py http://127.0.0.1:8000

退出码 0 表示全部断言通过。每次运行使用随机后缀，可重复执行、互不污染。
"""

from __future__ import annotations

import json
import sys
import threading
import urllib.error
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
RUN = uuid.uuid4().hex[:8]


class Checker:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  ✅ {name}")
        else:
            self.failed += 1
            print(f"  ❌ {name} {('—— ' + detail) if detail else ''}")


checks = Checker()


def call(method: str, path: str, body: dict | None = None, timeout: float = 30.0):
    url = f"{BASE_URL}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            if not raw:
                return resp.status, {}
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, {"_raw": raw}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return e.code, {"_raw": raw}


def create_license(images: list[str], count: int, no: str) -> dict:
    status, lic = call(
        "POST", "/api/licenses",
        {"license_no": no, "registrar": "实测编辑", "image_numbers": images, "usage_count": count},
    )
    checks.check(f"登记许可 {no} → 201", status == 201, f"status={status} body={json.dumps(lic, ensure_ascii=False)[:200]}")
    return lic


def create_order(record: str, images: list[str], copies: int, path: str = "/api/orders"):
    return call(
        "POST",
        path,
        {"print_record_no": record, "image_numbers": images, "copies": copies, "creator": "实测编辑"},
    )


def plan_map(receipt: dict) -> dict[str, list[tuple[str, int]]]:
    return {
        b["image_number"]: [(d["license_id"], d["amount"]) for d in b["deductions"]]
        for b in receipt["by_image"]
    }


def burst(record_prefix: str, image: str, n: int) -> list[int]:
    barrier = threading.Barrier(n)

    def one(i: int) -> int:
        barrier.wait()
        status, _ = create_order(f"{record_prefix}-{i:02d}", [image], 1)
        return status

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(one, range(n)))


def main() -> int:
    print(f"目标服务：{BASE_URL}（本次运行后缀 {RUN}）")
    print("=" * 84)

    # ---- 0. 基础与文档 -----------------------------------------------------
    status, health = call("GET", "/health")
    checks.check("GET /health → 200 ok", status == 200 and health.get("status") == "ok", str(health))
    status, docs = call("GET", "/docs")
    checks.check("GET /docs → 200 且为 Swagger 页面",
                status == 200 and "swagger" in docs.get("_raw", "").lower(), f"status={status}")
    status, spec = call("GET", "/openapi.json")
    paths = set(spec.get("paths", {}))
    for p in ["/api/licenses", "/api/licenses/{license_id}", "/api/image-balances",
              "/api/orders", "/api/orders/{order_id}"]:
        checks.check(f"OpenAPI 含路径 {p}", status == 200 and p in paths)

    # ---- 1. 登记校验 -------------------------------------------------------
    s, _ = call("POST", "/api/licenses", {"image_numbers": ["X"], "usage_count": 0})
    checks.check("许可次数 0 → 422", s == 422, f"got {s}")
    s, _ = call("POST", "/api/licenses", {"image_numbers": ["A", "A"], "usage_count": 3})
    checks.check("许可重复图号 → 422", s == 422, f"got {s}")
    s, _ = create_order("PR-BAD-VAL", ["A"], 0)
    checks.check("开单份数 0 → 422", s == 422, f"got {s}")
    s, _ = create_order("PR-BAD-VAL2", [], 1)
    checks.check("开单空图号清单 → 422", s == 422, f"got {s}")

    # ---- 2. 交叉许可联合凑额（确定性精确扣法） ------------------------------
    print("\n[场景 A] 三份交叉许可 L1={A,B}×4 / L2={B,C}×3 / L3={C,D}×2，开 [A,B,C]×2")
    A, B, C, D = f"LF-A-{RUN}", f"LF-B-{RUN}", f"LF-C-{RUN}", f"LF-D-{RUN}"
    l1 = create_license([A, B], 4, f"LF-L1-{RUN}")
    l2 = create_license([B, C], 3, f"LF-L2-{RUN}")
    l3 = create_license([C, D], 2, f"LF-L3-{RUN}")

    s, receipt = create_order(f"PR-LF-OK-{RUN}", [A, B, C], 2)
    checks.check("交叉单开单 → 201", s == 201, f"status={s} {json.dumps(receipt, ensure_ascii=False)[:300]}")
    if s == 201:
        pm = plan_map(receipt)
        checks.check("每图凑足 2", all(b["allocated"] == 2 for b in receipt["by_image"]))
        checks.check(
            "确定性扣法：A←L1(2)、B←L1(2)、C←L2(2)",
            pm == {A: [(l1["id"], 2)], B: [(l1["id"], 2)], C: [(l2["id"], 2)]},
            f"actual={pm}",
        )
        checks.check("回单汇总单位数=6、明细 3 行、用 2 份许可",
                     receipt["summary"] == {
                         "image_count": 3, "required_units": 6, "allocation_rows": 3,
                         "licenses_used": 2, "total_deducted_units": 6},
                     str(receipt["summary"]))
        checks.check("扣后余额：L1=0、L2=1、L3 未动=2",
                     {x["license_id"]: x["remaining_after"] for x in receipt["licenses_after"]}
                     == {l1["id"]: 0, l2["id"]: 1})
        oid = receipt["order_id"]
        s2, got = call("GET", f"/api/orders/{oid}")
        checks.check("凭单号 GET 回单 → 200 且与开单回单一致", s2 == 200 and got == receipt)
        s3, _ = call("GET", f"/api/receipts/{oid}")
        checks.check("别名 GET /api/receipts/{id} → 200", s3 == 200)
        print("  回单逐图扣法：")
        for blk in receipt["by_image"]:
            print(f"    图 {blk['image_number']}: " +
                  ", ".join(f"{d['license_no'] or d['license_id']} 扣 {d['amount']}" for d in blk["deductions"]))

    # ---- 3. 朴素贪心陷阱：清单顺序 [Y,X]，正确解是 X←LT1、Y←LT2 -----------
    print("\n[场景 B] 贪心陷阱 LT1={X,Y}×1、LT2={Y}×1，清单故意 [Y,X]×1")
    X, Y = f"TRAP-X-{RUN}", f"TRAP-Y-{RUN}"
    lt1 = create_license([X, Y], 1, f"TRAP-L1-{RUN}")
    lt2 = create_license([Y], 1, f"TRAP-L2-{RUN}")
    s, trap = create_order(f"PR-TRAP-{RUN}", [Y, X], 1)
    checks.check("陷阱单开单 → 201（联合规划成功）", s == 201, f"status={s} body={json.dumps(trap, ensure_ascii=False)[:300]}")
    if s == 201:
        pm = plan_map(trap)
        checks.check("X 只能走 LT1 → X←LT1(1)", pm.get(X) == [(lt1["id"], 1)], str(pm))
        checks.check("Y 让给 LT2 → Y←LT2(1)（避免误占 LT1 导致 X 无额度）",
                     pm.get(Y) == [(lt2["id"], 1)], str(pm))

    # ---- 4. 同一图从三份许可凑 7：2+3+2 -----------------------------------
    print("\n[场景 C] 单图 Z 被三份许可覆盖，额度 2/3/4，开 7 份")
    Z = f"SPLIT-Z-{RUN}"
    sa = create_license([Z], 2, f"SPLIT-A-{RUN}")
    sb = create_license([Z], 3, f"SPLIT-B-{RUN}")
    sc = create_license([Z], 4, f"SPLIT-C-{RUN}")
    s, split = create_order(f"PR-SPLIT-{RUN}", [Z], 7)
    checks.check("三许可凑 7 开单 → 201", s == 201, f"status={s}")
    if s == 201:
        deds = [(d["license_id"], d["amount"]) for d in split["by_image"][0]["deductions"]]
        checks.check("确定性扣法 2+3+2", deds == [(sa["id"], 2), (sb["id"], 3), (sc["id"], 2)], str(deds))

    # ---- 5. 开不成：原因 + 状态保留 ----------------------------------------
    print("\n[场景 D] 凑不足 → 409，余额与旧单不变")
    s, bad = create_order(f"PR-BAD-{RUN}", [A, B, C, D], 10)
    checks.check("超凑单 → 409", s == 409, f"got {s}")
    err = bad.get("error", {})
    checks.check("错误码 ORDER_NOT_FEASIBLE", err.get("code") == "ORDER_NOT_FEASIBLE", str(err)[:200])
    det = err.get("details", {})
    checks.check("诊断含 required_units=40 与逐图 image_status",
                  det.get("required_units") == 40 and len(det.get("image_status", [])) == 4)
    checks.check("诊断给出未凑足图与打满许可", bool(det.get("unmet_images")) and bool(det.get("exhausted_licenses")))

    for lic, expect_used in [(l1, 4), (l2, 2), (l3, 0)]:
        st, detail = call("GET", f"/api/licenses/{lic['id']}")
        checks.check(f"失败后许可 {lic['license_no']} 已用仍为 {expect_used}",
                     st == 200 and detail["used_count"] == expect_used,
                     f"used={detail.get('used_count')}")
    s, old = call("GET", f"/api/orders/{receipt['order_id']}")
    checks.check("旧单仍可凭单号查回", s == 200 and old["order_id"] == receipt["order_id"])
    s, lst = call("GET", f"/api/orders?print_record_no={f'PR-BAD-{RUN}'}")
    checks.check("失败单未入库（按付印记录号过滤为 0）", s == 200 and lst["count"] == 0, str(lst)[:150])

    F = f"ONLY-F-{RUN}"
    lf = create_license([F], 2, f"ONLY-L-{RUN}")
    s, bad2 = create_order(f"PR-BAD2-{RUN}", [F], 3)
    checks.check("单许可余额 2 开 3 份 → 409 且缺口=1",
                 s == 409 and bad2["error"]["details"]["unmet_images"][0]["shortage"] == 1,
                 f"{s} {json.dumps(bad2, ensure_ascii=False)[:200]}")
    _, lf_after = call("GET", f"/api/licenses/{lf['id']}")
    checks.check("被拒后新许可余额原样（used=0）", lf_after["used_count"] == 0 and lf_after["remaining_count"] == 2)

    # ---- 6. 别名路由/字段 --------------------------------------------------
    AL = f"ALIAS-IMG-{RUN}"
    create_license([AL], 2, f"ALIAS-L-{RUN}")
    s, alias_order = call("POST", "/api/print-orders", {
        "print_record_id": f"PR-ALIAS-{RUN}", "image_ids": [AL], "reprint_copies": 2})
    checks.check("别名字段 + /api/print-orders → 201 且 copies=2",
                 s == 201 and alias_order.get("copies") == 2, f"{s}")
    s, _ = call("GET", f"/api/print-orders/{alias_order.get('order_id', 'x')}")
    checks.check("GET /api/print-orders/{id} 别名 → 200", s == 200)

    # ---- 7. 并发争用余额（真实线程打真实 HTTP） -----------------------------
    print("\n[场景 E] 并发 A：20 单同时抢 1 份图 Q 的 5 次额度")
    CQ = f"CONC-Q-{RUN}"
    cq = create_license([CQ], 5, f"CONC-Q-L-{RUN}")
    statuses_a = burst(f"PR-CA-{RUN}", CQ, 20)
    dist_a = Counter(statuses_a)
    checks.check("状态只出现 201/409（无 5xx）", set(dist_a) <= {201, 409}, str(dist_a))
    checks.check("恰好 5 单成功、15 单被拒", dist_a.get(201) == 5 and dist_a.get(409) == 15, str(dist_a))
    _, cq_detail = call("GET", f"/api/licenses/{cq['id']}")
    checks.check("并发后许可 used=5/remaining=0（按生效余额核准，无超扣）",
                 cq_detail["used_count"] == 5 and cq_detail["remaining_count"] == 0,
                 str({k: cq_detail.get(k) for k in ("used_count", "remaining_count")}))
    _, orders_all = call("GET", "/api/orders")
    ca_orders = [o for o in orders_all["items"] if o["print_record_no"].startswith(f"PR-CA-{RUN}-")]
    checks.check("并发成功单恰好 5 张且均可查回 1 单位扣额",
                 len(ca_orders) == 5 and all(
                     call("GET", f"/api/orders/{o['order_id']}")[1]["by_image"][0]["allocated"] == 1
                     for o in ca_orders))

    print("\n[场景 F] 并发 B：同一图两份许可各 3 额度，10 单并发")
    CQ2 = f"CONC-Q2-{RUN}"
    cb1 = create_license([CQ2], 3, f"CONC-Q2-L1-{RUN}")
    cb2 = create_license([CQ2], 3, f"CONC-Q2-L2-{RUN}")
    statuses_b = burst(f"PR-CB-{RUN}", CQ2, 10)
    dist_b = Counter(statuses_b)
    checks.check("状态只出现 201/409（无 5xx）", set(dist_b) <= {201, 409}, str(dist_b))
    checks.check("两池共 6 额度 → 恰好 6 成功、4 被拒",
                 dist_b.get(201) == 6 and dist_b.get(409) == 4, str(dist_b))
    for lic in (cb1, cb2):
        _, d = call("GET", f"/api/licenses/{lic['id']}")
        checks.check(f"许可 {lic['license_no']} 扣满 3 且不超",
                     d["used_count"] == 3 and d["remaining_count"] == 0,
                     str({k: d.get(k) for k in ("used_count", "remaining_count")}))
    _, orders_all2 = call("GET", "/api/orders")
    cb_orders = [o for o in orders_all2["items"] if o["print_record_no"].startswith(f"PR-CB-{RUN}-")]
    total_units = 0
    for o in cb_orders:
        _, r = call("GET", f"/api/orders/{o['order_id']}")
        total_units += sum(d["amount"] for d in r["deductions"])
    checks.check("6 张并发单扣额总额=6（与两池总额一致）", len(cb_orders) == 6 and total_units == 6,
                 f"orders={len(cb_orders)} units={total_units}")

    # ---- 8. 全局守恒：所有本脚本创建的许可都不超额度 ------------------------
    _, all_lic = call("GET", "/api/licenses")
    mine = [x for x in all_lic["items"] if RUN in (x["license_no"] or "")]
    checks.check(f"本运行 {len(mine)} 份许可全部 used <= usage_count",
                 all(x["used_count"] <= x["usage_count"] for x in mine))

    print("\n" + "=" * 84)
    print(f"实测断言：通过 {checks.passed}，失败 {checks.failed}（运行后缀 {RUN}）")
    print("=" * 84)
    return 0 if checks.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
