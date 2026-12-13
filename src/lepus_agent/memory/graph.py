"""Personalized PageRank on an already authorized local subgraph."""

from collections.abc import Mapping
from math import isfinite


def pagerank(
    seeds: Mapping[int, float],
    edges: Mapping[int, Mapping[int, float]],
    *,
    damping: float = 0.8,
    iterations: int = 64,
    tolerance: float = 1e-5,
) -> dict[int, float] | None:
    """Return a probability distribution, or None if the iteration limit was hit."""
    if not seeds:
        return {}
    if not 0 <= damping < 1:
        raise ValueError("damping 必须在 [0,1) 范围内")
    nodes = dict.fromkeys(seeds)
    transition = {}
    for src, neighbors in edges.items():
        nodes[src] = None
        nodes.update(dict.fromkeys(neighbors))
        total = sum(neighbors.values())
        if any(not isfinite(w) or w <= 0 for w in neighbors.values()):
            raise ValueError("关系权重必须是正数")
        transition[src] = [(dst, w / total) for dst, w in neighbors.items()]
    if any(not isfinite(w) or w <= 0 for w in seeds.values()):
        raise ValueError("种子权重必须是正数")
    total = sum(seeds.values())
    restart = {n: seeds.get(n, 0) / total for n in nodes}
    p = restart
    dangling = [n for n in nodes if not transition.get(n)]
    for _ in range(iterations):
        reset = 1 - damping + damping * sum(p[n] for n in dangling)
        updated = {n: reset * r for n, r in restart.items()}
        for src, neighbors in transition.items():
            for dst, probability in neighbors:
                updated[dst] += damping * p[src] * probability
        if sum(abs(updated[n] - p[n]) for n in nodes) < tolerance:
            return updated
        p = updated
    return None
