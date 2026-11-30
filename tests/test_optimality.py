"""用穷举对拍验证改配搜索的最优性与优先序。

构造随机小实例（不超过 4 张单、每单不超过 4 种组合、最多 8 门旧课），
把每种组合的成员集合喂给搜索内核，和穷举结果逐项对比：
保留数最大、保留向量按签发顺序字典序最大。
"""

from __future__ import annotations

import itertools
import random

from app.service import _solve_rebase


def brute_force(order: list[str], masks: dict[str, list[int]]):
    best = None
    for choice in itertools.product(*[masks[eid] + [None] for eid in order]):
        used = 0
        kept: list[bool] = []
        for mask in choice:
            if mask is None:
                kept.append(False)
                continue
            if used & mask:
                break
            used |= mask
            kept.append(True)
        else:
            score = (sum(kept), tuple(kept))
            if best is None or score > best:
                best = score
    return best


def test_solver_matches_brute_force():
    rng = random.Random(20241129)
    for _ in range(400):
        legacy = [f"L{i}" for i in range(rng.randint(2, 8))]
        n_ex = rng.randint(1, 4)
        order = [f"EX-{i:06d}" for i in range(1, n_ex + 1)]
        idx = {lid: i for i, lid in enumerate(legacy)}

        candidates: dict[str, list[int]] = {}
        for eid in order:
            k = rng.randint(0, 4)
            opts: list[int] = []
            for _ in range(k):
                members = rng.sample(legacy, rng.randint(1, 2))
                mask = sum(1 << idx[m] for m in members)
                if mask not in opts:
                    opts.append(mask)
            candidates[eid] = opts
        current = {eid: (candidates[eid][0] if candidates[eid] else None)
                   for eid in order}

        count, assigned = _solve_rebase(order, candidates, candidates, current)
        expected = brute_force(order, candidates)
        assert count == expected[0], (order, candidates)
        assert (count, tuple(g is not None for g in
                             (assigned[eid] for eid in order))) == expected

        used = 0
        for eid in order:
            g = assigned[eid]
            if g is None:
                continue
            assert g in candidates[eid], "分配了候选之外的组合"
            assert not (used & g), "分配的等效组合互相冲突"
            used |= g


def test_solver_prefers_earlier_issue_order():
    order = ["EX-000001", "EX-000002"]
    candidates = {"EX-000001": [1], "EX-000002": [1]}
    count, assigned = _solve_rebase(order, candidates, candidates,
                                    {"EX-000001": 1, "EX-000002": 1})
    assert count == 1
    assert assigned["EX-000001"] == 1
    assert assigned["EX-000002"] is None


def test_solver_maximizes_count_before_order():
    """先签的单独占某门旧课，但保留两单的解法存在时必须保两单。"""
    order = ["EX-000001", "EX-000002"]
    # EX1: L0; EX2: L0 或 L1
    candidates = {"EX-000001": [0b01], "EX-000002": [0b01, 0b10]}
    count, assigned = _solve_rebase(order, candidates, candidates, {})
    assert count == 2
    assert assigned == {"EX-000001": 0b01, "EX-000002": 0b10}
