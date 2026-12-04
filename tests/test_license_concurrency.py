"""并发争用余额测试：起真实 uvicorn 子进程 + 多线程同时开单。

这是题目明确要求的“并发开单按生效时的余额核准，单据和扣额一起入库”的
实证测试，不走 TestClient，而是与交付部署完全相同的启动命令：

    python -m uvicorn app.main:app --host 127.0.0.1 --port <free>

场景：
A. 一幅图 Q 只有一份额度 5 的许可，20 个开单（各 1 份）同时打入
   → 恰好 5 单成功、15 单 409；许可 used=5/remaining=0；成功单全部可查。
B. 在 A 之后再为 Q 登记两份额度各 3 的许可（共 6 个新余额），10 单并发
   → 恰好 6 单成功、4 单失败；两份许可各被扣满 3，无超扣、无 5xx。

运行：python -m pytest tests/test_license_concurrency.py -q
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(method: str, url: str, body: dict | None = None, timeout: float = 20.0):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            return e.code, {"_raw": raw}


@pytest.fixture(scope="module")
def server():
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    workdir = tempfile.mkdtemp(prefix="license-conc-")
    db_path = os.path.join(workdir, "conc.db")
    log_path = os.path.join(workdir, "uvicorn.log")
    log_f = open(log_path, "wb")  # noqa: SIM115
    env = os.environ.copy()
    env["DB_PATH"] = db_path
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT),
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.time() + 45
        ready = False
        last_err = ""
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                status, _ = _http("GET", f"{base}/health", timeout=2)
                if status == 200:
                    ready = True
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)
            time.sleep(0.3)
        if not ready:
            log_f.flush()
            tail = Path(log_path).read_text(errors="replace")[-4000:]
            pytest.fail(f"uvicorn 未就绪（{last_err}）。日志尾部:\n{tail}")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_f.close()


def _burst(base: str, record_prefix: str, image: str, n: int, copies: int = 1):
    barrier = threading.Barrier(n)

    def one(i: int):
        barrier.wait()  # 尽量让所有请求同一时刻发出
        return _http(
            "POST",
            f"{base}/api/orders",
            {
                "print_record_no": f"{record_prefix}-{i:02d}",
                "image_numbers": [image],
                "copies": copies,
                "creator": "concurrency-test",
            },
        )

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(one, range(n)))


def test_concurrent_orders_single_pool_contention(server):
    base = server
    status, lic = _http(
        "POST", base + "/api/licenses",
        {"license_no": "CONC-Q-ONLY", "image_numbers": ["Q"], "usage_count": 5},
    )
    assert status == 201, lic
    lic_id = lic["id"]

    results = _burst(base, "CONC-A", "Q", n=20)
    statuses = [s for s, _ in results]
    assert set(statuses) <= {201, 409}, statuses
    ok = [b for s, b in results if s == 201]
    denied = [b for s, b in results if s == 409]
    assert len(ok) == 5, f"成功单数 {len(ok)} != 5；状态分布 { {s: statuses.count(s) for s in set(statuses)} }"
    assert len(denied) == 15
    assert all(b.get("error", {}).get("code") == "ORDER_NOT_FEASIBLE" for b in denied)

    status, detail = _http("GET", f"{base}/api/licenses/{lic_id}")
    assert status == 200
    assert detail["used_count"] == 5 and detail["remaining_count"] == 0

    status, balances = _http("GET", base + "/api/image-balances")
    q = next(img for img in balances["images"] if img["image_number"] == "Q")
    assert q["aggregate_remaining"] == 0

    status, orders = _http("GET", base + "/api/orders")
    conc_a = [o for o in orders["items"] if o["print_record_no"].startswith("CONC-A-")]
    assert len(conc_a) == 5
    # 每张成功回单都可凭单号查回，且扣额恰好 1
    for o in conc_a:
        st, receipt = _http("GET", f"{base}/api/orders/{o['order_id']}")
        assert st == 200
        assert receipt["by_image"][0]["allocated"] == 1
        assert sum(d["amount"] for d in receipt["deductions"]) == 1


def test_concurrent_orders_two_overlapping_pools(server):
    base = server
    _, l2 = _http(
        "POST", base + "/api/licenses",
        {"license_no": "CONC-Q-POOL2", "image_numbers": ["Q"], "usage_count": 3},
    )
    _, l3 = _http(
        "POST", base + "/api/licenses",
        {"license_no": "CONC-Q-POOL3", "image_numbers": ["Q"], "usage_count": 3},
    )

    results = _burst(base, "CONC-B", "Q", n=10)
    statuses = [s for s, _ in results]
    assert set(statuses) <= {201, 409}, statuses
    ok_count = sum(1 for s, _ in results if s == 201)
    assert ok_count == 6, f"两池共 6 余额，期望 6 单成功，实际 {ok_count}；分布 { {s: statuses.count(s) for s in set(statuses)} }"

    for lic_id, expected_used in [(l2["id"], 3), (l3["id"], 3)]:
        st, detail = _http("GET", f"{base}/api/licenses/{lic_id}")
        assert st == 200
        assert detail["used_count"] == expected_used, detail
        assert detail["remaining_count"] == 0

    _, orders = _http("GET", base + "/api/orders")
    conc_b = [o for o in orders["items"] if o["print_record_no"].startswith("CONC-B-")]
    assert len(conc_b) == 6
    # 全部扣额明细总额 = 6（与两池总额一致，无超扣）
    total_alloc = 0
    for o in conc_b:
        _, receipt = _http("GET", f"{base}/api/orders/{o['order_id']}")
        total_alloc += sum(d["amount"] for d in receipt["deductions"])
    assert total_alloc == 6
