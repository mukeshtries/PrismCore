"""Greedy: always fill the open route with the lowest cost per unit."""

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


data, args = read()
supply, demand = list(data["supply"]), list(data["demand"])
fixed, unit = data["fixed_cost"], data["variable_cost"]
flow = [[0] * len(demand) for _ in supply]
while any(supply):
    _, i, j = min(
        (unit[i][j] + fixed[i][j] / min(supply[i], demand[j]), i, j)
        for i in range(len(supply))
        for j in range(len(demand))
        if supply[i] and demand[j]
    )
    amount = min(supply[i], demand[j])
    flow[i][j] = amount
    supply[i] -= amount
    demand[j] -= amount
used = [[int(x > 0) for x in row] for row in flow]
cost = sum(unit[i][j] * x + fixed[i][j] for i, row in enumerate(flow) for j, x in enumerate(row) if x > 0)
write(args, dict(objective_value=cost, flow=flow, arcs_used=used))
