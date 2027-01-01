"""Produce each demand as late as possible, and move what does not fit to an earlier period.

The order of the items has a small random part. The cheapest valid plan of 200 is kept.
"""

import argparse
import json
import random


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


data, args = read()
items, periods = range(data["num_items"]), range(data["num_periods"])
capable, capacity = data["machine_capabilities"], data["capacity"]
stock = list(data.get("initial_inventory") or [0] * len(items))


def key(i, m):
    return f"item_{i + 1}_machine_{m}"


def attempt(noise):
    """One plan: the amount of each item, machine and period. None if some demand does not fit."""
    need, room, made = [list(row) for row in data["demand"]], [list(row) for row in capacity], {}
    for i in items:
        # The initial stock covers the first demands.
        left = stock[i]
        for t in periods:
            covered = min(left, need[i][t])
            need[i][t], left = need[i][t] - covered, left - covered
    for t in reversed(periods):
        hours = {i: need[i][t] * min(data["production_time"][key(i, m)] for m in capable[i]) for i in items}
        for i in sorted(items, key=lambda i: -hours[i] * noise.uniform(0.5, 1)):
            options = []
            for m in capable[i]:
                pace, time = (
                    data["production_time"][key(i, m)],
                    room[m - 1][t] - data["setup_time"][key(i, m)],
                )
                amount = min(need[i][t], time / pace)
                if amount > 1e-6:
                    options.append(((time - amount * pace) / capacity[m - 1][t], m, amount))
            if options:
                # The machine that keeps the most room.
                _, m, amount = max(options)
                room[m - 1][t] -= data["setup_time"][key(i, m)] + amount * data["production_time"][key(i, m)]
                need[i][t] -= amount
                made[i, m, t] = amount
            if need[i][t] > 1e-6 and t == 0:
                return None
            if t:
                need[i][t - 1] += need[i][t]
    return made


def report(made):
    """The solution in the benchmark's format, with its true cost."""
    production, setups, inventory, cost = {}, {}, {}, 0
    for i in items:
        level = stock[i]
        for t in periods:
            for m in capable[i]:
                name, amount = f"item{i + 1}_machine{m}_period{t + 1}", made.get((i, m, t), 0)
                production[f"X_{name}"], setups[f"Y_{name}"] = amount, int(amount > 0)
                cost += amount * data["production_cost"][key(i, m)]
                cost += (amount > 0) * data["setup_cost"][key(i, m)]
                level += amount
            level = max(0, level - data["demand"][i][t])
            inventory[f"I_item{i + 1}_period{t + 1}"] = level
            cost += level * data["holding_cost"][i]
    return dict(objective_value=cost, production=production, inventory=inventory, setups=setups)


noise = random.Random(0)
plans = [report(made) for made in (attempt(noise) for _ in range(200)) if made is not None]
if plans:
    write(args, min(plans, key=lambda plan: plan["objective_value"]))
