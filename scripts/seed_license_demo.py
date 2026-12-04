#!/usr/bin/env python3
"""为 /docs 的“用图许可 + 加印开单”演示播种一套交叉许可数据。

只登记 4 份相互交叉的用图许可（不替你开单），然后打印可直接粘进 Swagger
或 curl 的开单请求体与预期看点。开单、跨许可凑额、失败留因、凭单号查询、
并发争用的全自动断言见 scripts/demo_license_flow.py。

用法：
    python3 scripts/seed_license_demo.py                 # 默认 http://127.0.0.1:8000
    BASE_URL=http://localhost:8000 python3 scripts/seed_license_demo.py
    python3 scripts/seed_license_demo.py http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE_URL = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")

# 图录第 P03 页（山水册页）上的 4 幅图。
P = "TL-P03"
IMGS = [f"{P}-01", f"{P}-02", f"{P}-03", f"{P}-04"]

# 四份许可两两交叉，且每份的次数是其所列图号“共用”的额度池：
#   A: 01+02 共用 6
#   B: 02+03 共用 4
#   C: 03+04 共用 3
#   D: 04 专用 2
LICENSES = [
    ("LIC-2026-1108-A", "编辑·林", [IMGS[0], IMGS[1]], 6, "P03 页图 01/02 交叉授权（共用 6 次）"),
    ("LIC-2026-1108-B", "编辑·林", [IMGS[1], IMGS[2]], 4, "P03 页图 02/03 交叉授权（共用 4 次）"),
    ("LIC-2026-1108-C", "编辑·周", [IMGS[2], IMGS[3]], 3, "P03 页图 03/04 交叉授权（共用 3 次）"),
    ("LIC-2026-1108-D", "编辑·周", [IMGS[3]], 2, "P03 页图 04 专用授权（2 次）"),
]


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"_raw": raw}


def main() -> int:
    status, health = call("GET", "/health")
    if status != 200:
        print(f"连不上 {BASE_URL}（/health={status}）。请先启动服务：docker compose up --build 或 uvicorn ...")
        return 1
    print(f"服务健康：{health.get('status')} @ {BASE_URL}，交互文档 {BASE_URL}/docs")
    print("=" * 88)
    print("登记 4 份交叉用图许可（usage_count 为所列图号共用的额度池）")
    print("=" * 88)
    ids: dict[str, str] = {}
    for no, registrar, images, count, note in LICENSES:
        status, lic = call(
            "POST",
            "/api/licenses",
            {
                "license_no": no,
                "registrar": registrar,
                "image_numbers": images,
                "usage_count": count,
                "note": note,
            },
        )
        if status != 201:
            print(f"  ❌ {no} 登记失败: {status} {json.dumps(lic, ensure_ascii=False)[:300]}")
            return 1
        ids[no] = lic["id"]
        print(
            f"  ✅ {no}  id={lic['id']}  图号={images}  共用次数={count}  "
            f"剩余={lic['remaining_count']}"
        )

    success_body = {
        "print_record_no": "PR-2026-1108-P03",
        "image_numbers": [IMGS[0], IMGS[1], IMGS[2]],
        "copies": 2,
        "creator": "编辑·林",
        "note": "P03 山水册页加印 2 份（交叉许可凑额演示）",
    }
    fail_body = {
        "print_record_no": "PR-2026-1108-P03-TOO-MANY",
        "image_numbers": IMGS,
        "copies": 4,
        "creator": "编辑·林",
        "note": "故意超凑：4 图 × 4 份需 16 单位，许可池合计仅 15",
    }
    trap_body = {
        "print_record_no": "PR-2026-1108-P03-TRAP",
        "image_numbers": [IMGS[1], IMGS[0]],
        "copies": 1,
        "creator": "编辑·林",
        "note": "清单顺序故意把 02 放前；观察联合规划仍正确（01 只能走 A）",
    }

    print("\n" + "=" * 88)
    print("在 http://localhost:8000/docs 的 “用图许可与加印开单” 分组按下面试：")
    print("=" * 88)
    print(
        f"""
1) 看余额总览：GET /api/image-balances
   或 GET /api/licenses?image_number={IMGS[1]}（只看覆盖图 02 的 A、B 两份许可）

2) 开一张能凑足的交叉单：POST /api/orders
   请求体（可直接粘贴）：
{json.dumps(success_body, ensure_ascii=False, indent=2)}
   预期 201：回单 by_image 逐图列出从哪份许可扣多少；
   每图 allocated=2；licenses_after 给出扣后剩余；记下 order_id（单号 ord_xxx）。

3) 凭单号查回单：GET /api/orders/{{上一步 order_id}}
   （别名 GET /api/receipts/{{order_id}} 也可）

4) 故意开一张凑不足的单：POST /api/orders
{json.dumps(fail_body, ensure_ascii=False, indent=2)}
   预期 409 ORDER_NOT_FEASIBLE：details.image_status 逐图列覆盖许可与余额、
   unmet_images 列缺口；此时 GET /api/licenses 可见余额一分未动、旧单仍在。

5) 观察“联合规划而非逐图贪心”：POST /api/orders
{json.dumps(trap_body, ensure_ascii=False, indent=2)}
   图 {IMGS[0]} 只被许可 A 覆盖 → 它的 1 次必从 A 扣；
   图 {IMGS[1]} 可由 A/B 凑，确定性方案会给出一份合法扣法（多次重放结果一致）。

6) 并发争用自测（20 单抢 5 次额度）：
   python3 scripts/demo_license_flow.py
   （该脚本会自建独立数据并对真实 HTTP 服务做全部断言，含并发开单）
"""
    )
    print("提示：本脚本可重复执行（每次会新增一套许可 id）；想重置演示库：")
    print("      docker compose down && rm -rf ./data && docker compose up --build -d")
    print("      （裸跑则删除 DB_PATH 指向的 sqlite 文件后重启 uvicorn）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
