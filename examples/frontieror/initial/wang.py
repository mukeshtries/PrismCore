"""Route the largest commodities first, over vehicles that still have room. Then balance the vehicles."""

import argparse
import json


def read():
    cli = argparse.ArgumentParser()
    cli.add_argument("--instance_path", required=True)
    cli.add_argument("--solution_path", required=True)
    cli.add_argument("--time_limit", type=float, required=True)
    args = cli.parse_args()
    with open(args.instance_path) as file:
        return json.load(file), args


def write(args, solution):
    with open(args.solution_path, "w") as file:
        json.dump(solution, file)


def path(start, end, arcs, cost):
    """The cheapest path between two nodes, as a list of arcs (Bellman-Ford)."""
    best, last = {start: 0}, {}
    changed = True
    while changed:
        changed = False
        for a, b in arcs:
            if a in best and best[a] + cost[a, b] < best.get(b, float("inf")) - 1e-9:
                best[b], last[b] = best[a] + cost[a, b], a
                changed = True
    steps = []
    while end != start:
        steps.append((last[end], end))
        end = last[end]
    return steps[::-1]


data, args = read()
price = {(arc["from"], arc["to"]): arc["flow_cost"] for arc in data["arcs"]}
arcs, hops = list(price), dict.fromkeys(price, 1)
# One vehicle type is enough: the cheapest per unit of capacity.
fleet = min(data["fleet_types"], key=lambda kind: kind["fixed_cost"] / kind["capacity"])
room, fixed = fleet["capacity"], fleet["fixed_cost"]


def trucks(amount):
    return -(-amount // room)


flows, load = {}, dict.fromkeys(price, 0)
for item in sorted(data["commodities"], key=lambda item: -item["demand"]):
    size = item["demand"]
    extra = {arc: price[arc] * size + fixed * (trucks(load[arc] + size) - trucks(load[arc])) for arc in arcs}
    for a, b in path(item["origin"], item["destination"], arcs, extra):
        flows[f"x_{item['id']}_{a}_{b}"] = size
        load[a, b] += size
vehicles = {arc: trucks(amount) for arc, amount in load.items()}
# Send the vehicles that pile up at one node to the nearest node that lacks them.
surplus = dict.fromkeys(data["nodes"], 0)
for (a, b), count in vehicles.items():
    surplus[a] -= count
    surplus[b] += count
for start in data["nodes"]:
    while surplus[start] > 0:
        routes = [path(start, end, arcs, hops) for end in data["nodes"] if surplus[end] < 0]
        route = min(routes, key=len)
        count = min(surplus[start], -surplus[route[-1][1]])
        for arc in route:
            vehicles[arc] += count
        surplus[start] -= count
        surplus[route[-1][1]] += count
cost = sum(price[arc] * amount for arc, amount in load.items()) + fixed * sum(vehicles.values())
used = {f"y_{fleet['id']}_{a}_{b}": count for (a, b), count in vehicles.items() if count}
write(args, dict(objective_value=cost, flows=flows, vehicles=used))
