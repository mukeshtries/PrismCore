"""Call, exchange and cost estimates made before a run."""

from .search import Tree


def preview(cfg, measured=None):
    tree = Tree(cfg)
    count = len(tree.leaves)
    times = cfg.milestones()
    slots = {m: len(levels) * count * (cfg.k - 1) for m, levels in times.items()}
    calls = dict(
        root=int(bool(tree.nodes)),
        group=max(0, len(tree.nodes) - 1),
        worker=count * cfg.rounds,
        receiver=count * min(len(times), cfg.rounds - 1),
    )
    estimates = {}
    costs = {}
    for role, number in calls.items():
        if not number:
            continue
        row = (measured or {}).get(role)
        estimates[role] = round(number * row["tokens"] / row["calls"], 2) if row and row["calls"] else None
        if cfg.prices and row and row["calls"]:
            costs[role] = number * sum(cfg.prices[key] * row[key] for key in cfg.prices) / row["calls"]
    return dict(
        profile=cfg.profile_name,
        k=cfg.k,
        depth=cfg.depth,
        tracks=count,
        rounds=cfg.rounds,
        calls=calls,
        slots=slots,
        possible_exchange_batches=count * len(times),
        budget=dict(tokens=cfg.tokens, wall=cfg.wall, evaluations=cfg.evaluations, cost=cfg.cost),
        expected_tokens_by_role=estimates,
        expected_cost=sum(costs.values()) if cfg.prices and costs.keys() == estimates.keys() else "unknown",
        expected_tokens=sum(estimates.values()) if None not in estimates.values() else "unknown",
    )
