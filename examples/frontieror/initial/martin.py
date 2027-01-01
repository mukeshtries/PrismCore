"""Port visits in order of their earliest start. Each takes the cheapest free berth."""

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
costs, beta = data["cost_parameters"], data["handling_time_deviation_factor_beta_per_meter"]
quay = {port["id"]: port["quay_length_meters"] for port in data["ports"]}
pace, miles = data["travel_time_hours_per_nm_by_speed"], data["distances_nautical_miles"]
busy = {port: [] for port in quay}  # Occupied rectangles: left, right, start, end.
for group in data["external_ships"]:
    port = group["port_id"]
    for ship in group["ships"]:
        left, start = ship["berthing_position"], ship["start_time_hours"]
        busy[port].append((left, left + ship["length_meters"], start, start + ship["handling_time_hours"]))


def berth(visit, length, arrival):
    """The cheapest berth for one visit: cost, position, start, handling time."""
    port, ideal = visit["port_id"], visit["ideal_berthing_position"]
    choices = [ideal, 0, quay[port] - length]
    choices += [x for left, right, _, _ in busy[port] for x in (right, left - length)]
    best = None
    for x in choices:
        if not 0 <= x <= quay[port] - length:
            continue
        handling = visit["min_handling_time_hours"] * (1 + beta * abs(x - ideal))
        start = max(arrival, visit["earliest_start_time_hours"])
        blocks = sorted((r for r in busy[port] if r[0] < x + length and x < r[1]), key=lambda r: r[2])
        for _, _, begin, end in blocks:
            if begin < start + handling and start < end:
                start = end
        finish = start + handling
        cost = costs["waiting_cost_usd_per_hour"] * (start - arrival)
        cost += costs["handling_cost_usd_per_hour"] * handling
        cost += costs["delay_cost_usd_per_hour"] * max(0, finish - visit["expected_finish_time_hours"])
        cost += costs["lft_penalty_usd"] * max(0, finish - visit["latest_finish_time_hours"])
        if best is None or cost < best[0]:
            best = cost, x, start, handling
    return best


ships = {ship["id"]: ship for ship in data["ships"]}
plans = {name: dict(ship_id=name, port_visits=[], speed_selections=[]) for name in ships}
order = [
    (visit["earliest_start_time_hours"], name, n)
    for name, ship in ships.items()
    for n, visit in enumerate(ship["port_visits"])
]
total, ready = 0, {}  # When each ship left its last berth.
for earliest, name, n in sorted(order, key=lambda row: (row[0], row[2])):
    ship, plan = ships[name], plans[name]
    visit, length = ship["port_visits"][n], ship["length_meters"]
    if n == 0:
        # The first arrival is free, so the ship arrives when its berth is ready.
        cost, x, start, handling = berth(visit, length, earliest)
        cost -= costs["waiting_cost_usd_per_hour"] * (start - earliest)
        arrival = start
    else:
        distance = miles[f"{ship['port_visits'][n - 1]['port_id']}_{visit['port_id']}"]
        options = []
        for speed, hours in pace.items():
            arrival = ready[name] + hours * distance
            fuel = ship["fuel_consumption_per_nm_by_speed"][speed] * distance
            found = berth(visit, length, arrival)
            price = found[0] + costs["fuel_price_usd_per_tonne"] * fuel
            options.append((price, *found[1:], arrival, speed))
        cost, x, start, handling, arrival, speed = min(options)
        plan["speed_selections"].append(dict(from_call=n, to_call=n + 1, speed_knots=float(speed)))
    total, finish = total + cost, start + handling
    ready[name] = finish
    busy[visit["port_id"]].append((x, x + length, start, finish))
    plan["port_visits"].append(
        dict(
            port_call_index=n + 1,
            port_id=visit["port_id"],
            berthing_position=x,
            start_time=start,
            handling_time=handling,
            arrival_time=arrival,
            delay=max(0, finish - visit["expected_finish_time_hours"]),
            lft_violation=max(0, finish - visit["latest_finish_time_hours"]),
            position_deviation=abs(x - visit["ideal_berthing_position"]),
        )
    )
write(args, dict(objective_value=total, ships=list(plans.values())))
