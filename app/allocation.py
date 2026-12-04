"""用图许可额度规划：共享额度池下的跨许可凑额（确定性最大流）。

业务语义（题目口径）
--------------------
* 一份用图许可登记若干 ``图号`` 与一个 ``用图次数``；该次数是**这些图共用**的
  额度池：同一份许可对其覆盖的所有图的扣额之和不得超过该次数。
* 一张加印单列出本页图号 ``image_numbers`` 与加印份数 ``copies``；
  每印一份、每幅图各用一次额度，所以每张图都恰好需要 ``copies`` 个单位。
* 同一幅图的额度可以由多份覆盖它的许可凑出；只要所有图能**一起**凑足，
  单据即可开出。
* 存在多种扣法时，本模块给出一个**确定性**方案：Dinic 按固定邻接顺序增广，
  相同输入（许可次序由创建时间/rowid 决定）必然得到相同扣法。

可行性判定等价于二分图最大流（整数容量 ⇒ 整数扣额）::

    源 S -> 图 i（容量 copies）
    图 i -> 许可 l（容量 copies，仅当 l 覆盖图 i）
    许可 l -> 汇 T（容量 b_l = 该许可生效时的剩余额度）

最大流 == image_count * copies 当且仅当存在合法扣法；随后从残量网络还原
每条“图→许可”边上的实际流量，即为回单中的逐图逐许可扣额。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Pool:
    """一份许可在规划时刻的额度快照。"""

    license_id: str
    quota: int
    used: int
    images: tuple[str, ...]
    seq: int = 0  # 确定性次序：调用方按 created_at, rowid 编号

    @property
    def remaining(self) -> int:
        return self.quota - self.used


@dataclass(frozen=True)
class Deduction:
    """一条扣额：对图 ``image_number`` 从许可 ``license_id`` 扣 ``amount``。"""

    license_id: str
    image_number: str
    amount: int


class AllocationInfeasible(Exception):
    """所有图无法在共享额度池内一起凑足；``details`` 直接用作错误信封 details。"""

    def __init__(self, details: dict[str, Any]) -> None:
        super().__init__(details.get("message", "license quota allocation infeasible"))
        self.details = details


class _Dinic:
    """紧凑的 Dinic 最大流；边表示为 ``[to, rev, residual_cap, original_cap]``。"""

    def __init__(self, n: int) -> None:
        self.n = n
        self.g: list[list[list[int]]] = [[] for _ in range(n)]
        self.level = [-1] * n
        self.it = [0] * n

    def add_edge(self, u: int, v: int, cap: int) -> list[int]:
        g = self.g
        forward = [v, len(g[v]), cap, cap]
        backward = [u, len(g[u]), 0, 0]
        g[u].append(forward)
        g[v].append(backward)
        return forward

    def bfs(self, s: int, t: int) -> bool:
        self.level = [-1] * self.n
        self.level[s] = 0
        queue: list[int] = [s]
        head = 0
        while head < len(queue):
            v = queue[head]
            head += 1
            for e in self.g[v]:
                if e[2] > 0 and self.level[e[0]] < 0:
                    self.level[e[0]] = self.level[v] + 1
                    queue.append(e[0])
        return self.level[t] >= 0

    def dfs(self, v: int, t: int, pushed: int) -> int:
        if v == t:
            return pushed
        g = self.g
        while self.it[v] < len(g[v]):
            e = g[v][self.it[v]]
            if e[2] > 0 and self.level[e[0]] == self.level[v] + 1:
                tr = self.dfs(e[0], t, min(pushed, e[2]))
                if tr > 0:
                    e[2] -= tr
                    g[e[0]][e[1]][2] += tr
                    return tr
            self.it[v] += 1
        return 0

    def max_flow(self, s: int, t: int) -> int:
        total = 0
        inf = 10**18
        while self.bfs(s, t):
            self.it = [0] * self.n
            while True:
                pushed = self.dfs(s, t, inf)
                if pushed == 0:
                    break
                total += pushed
        return total


def _diagnose(
    images: list[str],
    copies: int,
    active: list[Pool],
    dinic: _Dinic,
    s: int,
    t: int,
    source_edges: list[list[int]],
    sink_edges: dict[str, list[int]],
    flow: int,
) -> dict[str, Any]:
    """从失败的最大流/残量网络整理可读的凑额诊断。"""
    m = len(images)
    need = m * copies

    # 残量网络可达集：用于定位被打满的约束。
    seen = {s}
    stack = [s]
    while stack:
        v = stack.pop()
        for e in dinic.g[v]:
            if e[2] > 0 and e[0] not in seen:
                seen.add(e[0])
                stack.append(e[0])

    unmet_images: list[dict[str, Any]] = []
    for i, edge in enumerate(source_edges):
        flow_i = edge[3] - edge[2]
        shortage = copies - flow_i
        if shortage > 0:
            unmet_images.append(
                {"image_number": images[i], "required": copies, "allocated_in_attempt": flow_i, "shortage": shortage}
            )

    exhausted_licenses: list[dict[str, Any]] = []
    for pool in active:
        edge = sink_edges[pool.license_id]
        if edge[2] == 0:  # 许可→汇的容量（剩余额度）已被部分流打满
            exhausted_licenses.append(
                {"license_id": pool.license_id, "remaining_before_order": pool.remaining}
            )

    image_status: list[dict[str, Any]] = []
    for img in images:
        covering = [p for p in active if img in p.images]
        aggregate = sum(p.remaining for p in covering)
        image_status.append(
            {
                "image_number": img,
                "required": copies,
                "covering_licenses": [
                    {"license_id": p.license_id, "remaining": p.remaining} for p in covering
                ],
                "aggregate_remaining_across_licenses": aggregate,
                "direct_shortage_if_pool_independent": max(0, copies - aggregate),
            }
        )

    total_remaining = sum(p.remaining for p in active)
    message = (
        f"加印 {copies} 份、本页 {m} 幅图共需 {need} 个额度单位；"
        f"相关许可的共用余额合计 {total_remaining} 个单位，"
        f"在“许可额度由其覆盖的图共用”的约束下最多只能同时凑出 {flow} 个单位，"
        "无法为所有图一起凑足，本单未开、余额未动。"
    )
    if unmet_images:
        names = "、".join(f"{u['image_number']}（缺 {u['shortage']}）" for u in unmet_images)
        message += f" 未凑足的图：{names}。"

    return {
        "reason": "INSUFFICIENT_LICENSE_QUOTA",
        "message": message,
        "copies": copies,
        "image_count": m,
        "required_units": need,
        "max_achievable_units": flow,
        "total_remaining_units": total_remaining,
        "unmet_images": unmet_images,
        "image_status": image_status,
        "exhausted_licenses": exhausted_licenses,
        "note": "各许可的用图次数为其所列图号共用的额度池，跨图占用会互相影响。",
    }


def plan_allocations(
    image_numbers: list[str],
    copies: int,
    pools: list[Pool],
) -> list[Deduction]:
    """返回一份确定且合法的扣额方案；不可行时抛 :class:`AllocationInfeasible`。

    参数顺序即确定性来源：``image_numbers`` 按本页图号清单顺序；``pools`` 应已按
    ``(seq, license_id)`` 排好（服务层按许可创建顺序编号）。
    """
    images = list(image_numbers)
    if not images:
        raise AllocationInfeasible(
            {
                "reason": "EMPTY_IMAGE_LIST",
                "message": "开单必须给出该页至少一个图号。",
                "required_units": 0,
            }
        )
    if copies <= 0:
        raise AllocationInfeasible(
            {
                "reason": "INVALID_COPIES",
                "message": f"加印份数必须为正整数，收到 {copies}。",
                "copies": copies,
            }
        )

    image_index = {img: i for i, img in enumerate(images)}
    ordered_pools = sorted(pools, key=lambda p: (p.seq, p.license_id))
    active = [p for p in ordered_pools if any(img in image_index for img in p.images)]

    m = len(images)
    p_count = len(active)
    source = 0
    lic_base = 1 + m
    sink = lic_base + p_count
    dinic = _Dinic(sink + 1)

    source_edges: list[list[int]] = []
    for i in range(m):
        source_edges.append(dinic.add_edge(source, 1 + i, copies))

    # 记录每条 图→许可 边，供还原流量。
    link_records: list[tuple[int, str, list[int]]] = []
    sink_edges: dict[str, list[int]] = {}
    for j, pool in enumerate(active):
        lic_node = lic_base + j
        for img in pool.images:
            i = image_index.get(img)
            if i is None:
                continue
            edge = dinic.add_edge(1 + i, lic_node, copies)
            link_records.append((i, pool.license_id, edge))
        sink_edges[pool.license_id] = dinic.add_edge(lic_node, sink, max(0, pool.remaining))

    flow = dinic.max_flow(source, sink)
    need = m * copies
    if flow < need:
        raise AllocationInfeasible(
            _diagnose(images, copies, active, dinic, source, sink, source_edges, sink_edges, flow)
        )

    pool_rank = {pool.license_id: j for j, pool in enumerate(active)}
    deductions: list[Deduction] = []
    for i, license_id, edge in link_records:
        amount = edge[3] - edge[2]  # 原始容量 - 剩余容量 = 实际流量
        if amount > 0:
            deductions.append(
                Deduction(license_id=license_id, image_number=images[i], amount=amount)
            )
    deductions.sort(key=lambda d: (image_index[d.image_number], pool_rank[d.license_id]))
    return deductions


def check_plan(
    images: list[str],
    copies: int,
    pools: list[Pool],
    deductions: list[Deduction],
) -> list[str]:
    """独立校验一份方案是否满足全部约束；返回违规说明列表（空列表=合法）。

    供自测/脚本做不变量核对，不参与开单主流程。
    """
    problems: list[str] = []
    by_image: dict[str, int] = {img: 0 for img in images}
    by_license: dict[str, int] = {p.license_id: 0 for p in pools}
    covers: dict[str, set[str]] = {p.license_id: set(p.images) for p in pools}
    for d in deductions:
        if d.amount <= 0:
            problems.append(f"扣额必须为正: {d}")
            continue
        if d.image_number not in by_image:
            problems.append(f"扣额引用了本单之外的图号: {d.image_number}")
        else:
            by_image[d.image_number] += d.amount
        if d.license_id not in by_license:
            problems.append(f"扣额引用了不存在的许可: {d.license_id}")
        elif d.image_number not in covers[d.license_id]:
            problems.append(f"许可 {d.license_id} 不覆盖图号 {d.image_number}")
        else:
            by_license[d.license_id] += d.amount
    for img, total in by_image.items():
        if total != copies:
            problems.append(f"图 {img} 凑额 {total} != 需求 {copies}")
    for pool in pools:
        used_after = pool.used + by_license.get(pool.license_id, 0)
        if used_after > pool.quota:
            problems.append(
                f"许可 {pool.license_id} 扣后占用 {used_after} 超过额度 {pool.quota}"
            )
    return problems
