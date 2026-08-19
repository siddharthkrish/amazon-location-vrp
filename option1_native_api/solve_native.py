"""Option 1 -- Amazon Location Service APIs only, no external solver.

What the service gives you and what it does not:

  OptimizeWaypoints answers "given this set of stops and one vehicle, what is the
  best order to visit them in?" That is a travelling-salesman solve. It has no
  parameter for a maximum trip duration, no vehicle count, and no capacity, so it
  will always return one single trip containing every stop you passed in --
  however long that trip turns out to be.

So the max-travel-time constraint and the split into multiple trips have to be
decided by your own code, with OptimizeWaypoints used as the oracle that prices
each candidate set of stops. Two strategies are implemented here.

  exact  -- price every possible subset of delivery points (2^n - 1 calls), then
            pick the cheapest partition into within-limit trips by dynamic
            programming. Genuinely optimal, and genuinely exponential.
  sweep  -- order stops by bearing around the depot, fill a trip until the limit
            is hit, start another. A handful of calls, no optimality guarantee.

The gap between those two is the honest answer to "can Amazon Location natively
compute optimal multi-trip clustering": you can get the optimum out of it for a
handful of stops by brute force, but not at fleet scale.
"""

from __future__ import annotations

import itertools
import math
import sys
import time
from pathlib import Path
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.als_client import RoutesClient, waypoint
from common.config import Config
from common.locations import DELIVERIES, DEPOT, Stop
from common.model import Solution, Trip, hms

DEPOT_END_ID = "DEPOT_END"  # distinct from the origin id so Connections stay unambiguous


def _trip_from_response(response: dict, stop_ids: list[str]) -> Trip:
    """Turn an OptimizeWaypoints response into a Trip."""
    breakdown = response["TimeBreakdown"]
    sequence = [
        "DEPOT" if w["Id"] in ("DEPOT", DEPOT_END_ID) else w["Id"]
        for w in response["OptimizedWaypoints"]
    ]
    # A returned sequence always starts at the origin; append the depot return if
    # the response modelled it only as the Destination.
    if sequence[-1] != "DEPOT":
        sequence.append("DEPOT")
    return Trip(
        sequence=sequence,
        travel_s=int(breakdown["TravelDuration"]),
        service_s=int(breakdown["ServiceDuration"]),
        distance_m=int(response["Distance"]),
    )


def price_subset(
    client: RoutesClient,
    cfg: Config,
    stop_ids: tuple[str, ...],
    *,
    stops_by_id: dict[str, Stop] | None = None,
    depot: Stop = DEPOT,
) -> Trip:
    """One OptimizeWaypoints call: best depot -> stops -> depot trip for this set."""
    if stops_by_id is None:
        stops_by_id = {stop.id: stop for stop in DELIVERIES}
    response = client.optimize_waypoints(
        origin=depot.as_position(),
        waypoints=[waypoint(stops_by_id[i], cfg.service_duration_s) for i in stop_ids],
        destination=depot.as_position(),
        origin_id="DEPOT",
        destination_id=DEPOT_END_ID,
    )
    return _trip_from_response(response, list(stop_ids))


# --------------------------------------------------------------------------
# Strategy A: exact, via subset pricing + set-partition DP
# --------------------------------------------------------------------------


def solve_exact(
    cfg: Config,
    deliveries: Sequence[Stop] = DELIVERIES,
    depot: Stop = DEPOT,
) -> Solution:
    started = time.perf_counter()
    client = RoutesClient(cfg)
    ids = [s.id for s in deliveries]
    stops_by_id = {stop.id: stop for stop in deliveries}
    n = len(ids)

    # Step 1 -- the question the brief asks first: does one trip suffice?
    single = price_subset(
        client, cfg, tuple(ids), stops_by_id=stops_by_id, depot=depot
    )
    single_fits = single.total_s <= cfg.max_trip_duration_s

    notes = [
        f"single-trip check: {' -> '.join(single.sequence)} takes "
        f"{hms(single.total_s)} vs the {hms(cfg.max_trip_duration_s)} limit -> "
        f"{'fits, no split needed' if single_fits else 'does not fit, must split'}"
    ]

    if single_fits:
        return Solution(
            approach="Option 1 (ALS only) -- exact",
            trips=[single],
            api_calls=client.calls.summary(),
            api_call_count=client.calls.total,
            notes=notes,
            optimality="optimal (single trip is feasible; OptimizeWaypoints sequenced it)",
            wall_clock_s=time.perf_counter() - started,
        )

    # Step 2 -- price every non-empty subset. Each is one API call.
    cost: dict[int, Trip] = {}
    for size in range(1, n + 1):
        for combo in itertools.combinations(range(n), size):
            mask = sum(1 << i for i in combo)
            if size == n:
                trip = single
            else:
                trip = price_subset(
                    client,
                    cfg,
                    tuple(ids[i] for i in combo),
                    stops_by_id=stops_by_id,
                    depot=depot,
                )
            if trip.total_s <= cfg.max_trip_duration_s:
                cost[mask] = trip

    unreachable = [
        ids[i] for i in range(n) if (1 << i) not in cost
    ]
    if unreachable:
        raise RuntimeError(
            f"no feasible trip exists for {unreachable} on its own -- the "
            f"{hms(cfg.max_trip_duration_s)} limit cannot be met for these stops"
        )

    # Step 3 -- exact set partitioning over bitmasks and vehicle counts.
    full = (1 << n) - 1
    best: dict[tuple[int, int], float] = {(0, 0): 0.0}
    choice: dict[tuple[int, int], int] = {}
    for vehicle_count in range(1, cfg.max_vehicles + 1):
        for mask in range(1, full + 1):
            lowest = mask & -mask
            remaining = mask ^ lowest
            best_cost, best_part = math.inf, None
            sub = remaining
            while True:
                part = sub | lowest
                trip = cost.get(part)
                previous = best.get((mask ^ part, vehicle_count - 1))
                if trip is not None and previous is not None:
                    candidate = (
                        trip.total_s + cfg.vehicle_fixed_cost_s + previous
                    )
                    if candidate < best_cost:
                        best_cost, best_part = candidate, part
                if sub == 0:
                    break
                sub = (sub - 1) & remaining
            if best_part is not None:
                best[(mask, vehicle_count)] = best_cost
                choice[(mask, vehicle_count)] = best_part

    feasible_counts = [
        count for count in range(1, cfg.max_vehicles + 1)
        if (full, count) in best
    ]
    if not feasible_counts:
        raise RuntimeError(
            f"no partition of the stops satisfies the travel-time limit with "
            f"at most {cfg.max_vehicles} vehicle(s)"
        )

    vehicle_count = min(feasible_counts, key=lambda count: best[(full, count)])
    trips, mask = [], full
    while mask:
        part = choice[(mask, vehicle_count)]
        trips.append(cost[part])
        mask ^= part
        vehicle_count -= 1
    trips.sort(key=lambda t: t.sequence)

    subsets_priced = (1 << n) - 1
    notes += [
        f"priced all {subsets_priced} non-empty subsets of {n} stops with one "
        f"OptimizeWaypoints call each, then partitioned exactly",
        f"{len(cost)} of those {subsets_priced} subsets fit inside the "
        f"{hms(cfg.max_trip_duration_s)} limit",
        "this is O(2^n) API calls: 31 at 5 stops, ~1M at 20 stops, "
        "~1.1e15 at 50 -- it does not survive contact with a real fleet",
    ]
    return Solution(
        approach="Option 1 (ALS only) -- exact",
        trips=trips,
        api_calls=client.calls.summary(),
        api_call_count=client.calls.total,
        notes=notes,
        optimality="optimal for this objective (exhaustive subset pricing + exact partition DP)",
        wall_clock_s=time.perf_counter() - started,
    )


# --------------------------------------------------------------------------
# Strategy B: sweep heuristic, a realistic ALS-only production shape
# --------------------------------------------------------------------------


def _bearing_from_depot(stop: Stop, depot: Stop) -> float:
    return math.atan2(stop.lat - depot.lat, stop.lon - depot.lon)


def solve_sweep(
    cfg: Config,
    deliveries: Sequence[Stop] = DELIVERIES,
    depot: Stop = DEPOT,
) -> Solution:
    """Cluster by bearing around the depot, let OptimizeWaypoints sequence and price."""
    started = time.perf_counter()
    client = RoutesClient(cfg)
    stops_by_id = {stop.id: stop for stop in deliveries}

    single = price_subset(
        client,
        cfg,
        tuple(s.id for s in deliveries),
        stops_by_id=stops_by_id,
        depot=depot,
    )
    if single.total_s <= cfg.max_trip_duration_s:
        return Solution(
            approach="Option 1 (ALS only) -- sweep heuristic",
            trips=[single],
            api_calls=client.calls.summary(),
            api_call_count=client.calls.total,
            notes=[f"one trip fits in {hms(cfg.max_trip_duration_s)}"],
            optimality="optimal (single feasible trip)",
            wall_clock_s=time.perf_counter() - started,
        )

    ordered = sorted(deliveries, key=lambda stop: _bearing_from_depot(stop, depot))
    trips: list[Trip] = []
    current: list[str] = []
    current_trip: Trip | None = None

    for stop in ordered:
        candidate = current + [stop.id]
        priced = price_subset(
            client,
            cfg,
            tuple(candidate),
            stops_by_id=stops_by_id,
            depot=depot,
        )
        if priced.total_s <= cfg.max_trip_duration_s:
            current, current_trip = candidate, priced
        else:
            if not current:
                raise RuntimeError(
                    f"{stop.id} alone exceeds the {hms(cfg.max_trip_duration_s)} limit"
                )
            trips.append(current_trip)  # type: ignore[arg-type]
            if len(trips) >= cfg.max_vehicles:
                raise RuntimeError(
                    f"the sweep heuristic needs more than "
                    f"{cfg.max_vehicles} vehicle(s) to satisfy the "
                    f"{hms(cfg.max_trip_duration_s)} trip limit"
                )
            current, current_trip = [stop.id], price_subset(
                client,
                cfg,
                (stop.id,),
                stops_by_id=stops_by_id,
                depot=depot,
            )
            if current_trip.total_s > cfg.max_trip_duration_s:
                raise RuntimeError(f"{stop.id} alone exceeds the limit")
    if current_trip is not None:
        trips.append(current_trip)

    return Solution(
        approach="Option 1 (ALS only) -- sweep heuristic",
        trips=trips,
        api_calls=client.calls.summary(),
        api_call_count=client.calls.total,
        notes=[
            "stops grouped by compass bearing from the depot, then each candidate "
            "group sequenced and priced by OptimizeWaypoints",
            "linear in the number of stops, so this does scale -- but nothing here "
            "guarantees the trip count or the total time is the minimum",
        ],
        optimality="heuristic, no guarantee",
        wall_clock_s=time.perf_counter() - started,
    )


def main() -> None:
    offline = "--live" not in sys.argv
    cfg = Config(offline=offline)
    if offline:
        print("[offline simulation -- pass --live to call Amazon Location]\n")

    for solve in (solve_exact, solve_sweep):
        print(solve(cfg).render(cfg.max_trip_duration_s))
        print()


if __name__ == "__main__":
    main()
