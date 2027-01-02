"""Call, exchange and cost estimates made before a run."""

from math import isfinite

from .search import Tree


def preview(cfg, measured=None):
    tree = Tree(cfg)
    record = cfg.record()
    count = len(tree.leaves)
    times = cfg.milestones()
    slots = {m: len(levels) * count * (cfg.k - 1) for m, levels in times.items()}
    # With unbounded rounds the run ends on its budget, so the number of worker calls is unknown.
    bounded = isfinite(cfg.rounds)
    # The progress schedule exchanges when a round shows the need, so nobody knows how often.
    clocked = cfg.schedule != "progress"
    calls = dict(
        root=int(bool(tree.nodes)),
        group=max(0, len(tree.nodes) - 1),
        worker=count * cfg.rounds if bounded else None,
        receiver=0
        if cfg.exchange != "orchestrator"
        else count * (min(len(times), cfg.rounds - 1) if bounded else len(times))
        if clocked
        else None,
    )
    if cfg.recon:
        calls["recon"] = 1
    if cfg.method == "adaptive":
        calls["redirect"] = cfg.max_redirects
    estimates = {}
    costs = {}
    for role, number in calls.items():
        if number == 0:
            continue
        row = (measured or {}).get(role)
        known = number is not None and row and row["calls"]
        estimates[role] = round(number * row["tokens"] / row["calls"], 2) if known else None
        if cfg.prices and known:
            costs[role] = number * sum(cfg.prices[key] * row[key] for key in cfg.prices) / row["calls"]
    return dict(
        profile=cfg.profile_name,
        method=cfg.method,
        directions=cfg.directions,
        exchange=cfg.exchange if times or not clocked else None,
        k=cfg.k,
        depth=cfg.depth,
        tracks=count,
        rounds=record["rounds"],
        calls=calls,
        slots=slots,
        possible_exchange_batches=count * len(times) if clocked else None,
        budget={name: record[name] for name in ("tokens", "wall", "evaluations", "cost")},
        round={name: record[name] for name in ("round_steps", "call_timeout", "patience", "drafts")},
        expected_tokens_by_role=estimates,
        expected_cost=sum(costs.values()) if cfg.prices and costs.keys() == estimates.keys() else "unknown",
        expected_tokens=sum(estimates.values()) if None not in estimates.values() else "unknown",
    )
