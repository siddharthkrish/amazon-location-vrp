"""Option 2 -- CalculateRouteMatrix for the road data, OR-Tools for the decisions.

This is the recommended shape. It separates the two halves of the problem:

  Amazon Location Service answers the road-network question. One
  CalculateRouteMatrix call returns real, traffic-aware, travel-mode-aware
  driving times for every pair of points. That is the part you cannot compute
  yourself, and the part straight-line distance gets badly wrong.

  OR-Tools answers the combinatorial question. Given the matrix, it decides how
  many trips to run, which stops go on which trip, and in what order -- subject
  to the maximum trip duration, and to whatever else you add later (capacity,
  time windows, driver shifts, skills, pickup-and-delivery pairs).

Cost and scaling: one API call of (n+1)^2 cells regardless of how hard the
combinatorics are, and the solver runs locally in milliseconds to seconds. That
is the property Option 1 lacks.

Optionally re-checks each resulting trip against OptimizeWaypoints, which is a
useful way to confirm the matrix-driven sequence agrees with the service's own.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from common.als_client import RoutesClient, positions_of
from common.config import Config
from common.locations import ALL_STOPS, DELIVERIES
from common.model import Solution, Trip, hms

DEPOT_INDEX = 0


def fetch_matrix(client: RoutesClient) -> tuple[list[list[int]], list[list[int]]]:
    """One call -> full duration (s) and distance (m) matrices over depot + stops."""
    response = client.calculate_route_matrix(positions_of(ALL_STOPS))
    rows = response["RouteMatrix"]
    durations = [[int(cell["Duration"]) for cell in row] for row in rows]
    distances = [[int(cell["Distance"]) for cell in row] for row in rows]
    return durations, distances


def solve(cfg: Config, verify_with_optimize_waypoints: bool = True) -> Solution:
    started = time.perf_counter()
    client = RoutesClient(cfg)
    durations, distances = fetch_matrix(client)

    n = len(ALL_STOPS)
    service = [0] + [cfg.service_duration_s] * (n - 1)  # depot has no service time

    manager = pywrapcp.RoutingIndexManager(n, cfg.max_vehicles, DEPOT_INDEX)
    routing = pywrapcp.RoutingModel(manager)

    def transit(from_index: int, to_index: int) -> int:
        """Driving time plus the service time incurred at the stop being left."""
        i = manager.IndexToNode(from_index)
        j = manager.IndexToNode(to_index)
        return durations[i][j] + service[i]

    transit_cb = routing.RegisterTransitCallback(transit)
    routing.SetArcCostEvaluatorOfAllVehicles(transit_cb)

    # The constraint under evaluation. With the start cumul fixed at zero, the
    # cumulative value on arrival back at the depot is the whole trip duration,
    # so the dimension capacity *is* the maximum travel time per trip.
    routing.AddDimension(
        transit_cb,
        0,  # no waiting allowed; raise this to permit idling for time windows
        cfg.max_trip_duration_s,
        True,
        "Time",
    )

    # Charge for each vehicle used so the solver prefers fewer, fuller trips and
    # leaves spare vehicles unused rather than splitting work pointlessly.
    routing.SetFixedCostOfAllVehicles(cfg.vehicle_fixed_cost_s)

    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    params.local_search_metaheuristic = (
        routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    )
    params.time_limit.FromSeconds(cfg.solver_time_limit_s)

    assignment = routing.SolveWithParameters(params)
    if assignment is None:
        raise RuntimeError(
            f"no assignment of {len(DELIVERIES)} stops to at most "
            f"{cfg.max_vehicles} vehicles satisfies a "
            f"{hms(cfg.max_trip_duration_s)} trip limit -- raise max_vehicles, "
            f"raise the limit, or accept dropped visits via AddDisjunction"
        )

    trips: list[Trip] = []
    for vehicle in range(cfg.max_vehicles):
        index = routing.Start(vehicle)
        if routing.IsEnd(assignment.Value(routing.NextVar(index))):
            continue  # vehicle unused
        nodes, travel_s, distance_m = [], 0, 0
        while not routing.IsEnd(index):
            node = manager.IndexToNode(index)
            nodes.append(node)
            next_index = assignment.Value(routing.NextVar(index))
            next_node = manager.IndexToNode(next_index)
            travel_s += durations[node][next_node]
            distance_m += distances[node][next_node]
            index = next_index
        nodes.append(DEPOT_INDEX)
        trips.append(
            Trip(
                sequence=[ALL_STOPS[i].id for i in nodes],
                travel_s=travel_s,
                service_s=sum(service[i] for i in nodes),
                distance_m=distance_m,
            )
        )

    notes = [
        f"one CalculateRouteMatrix call covered all {n}x{n} pairs; "
        f"the solver then ran entirely locally",
        "max travel time is expressed as the capacity of an OR-Tools time "
        "dimension, which is where capacity, time windows and shift limits "
        "would also go",
    ]

    if verify_with_optimize_waypoints:
        notes.append(
            f"the solve itself needed exactly 1 API call; the {len(trips)} "
            f"OptimizeWaypoints calls below are an optional cross-check and are "
            f"not required in production"
        )
        notes.append(_verify(client, cfg, trips))

    return Solution(
        approach="Option 2 (CalculateRouteMatrix + OR-Tools)",
        trips=trips,
        api_calls=client.calls.summary(),
        api_call_count=client.calls.total,
        notes=notes,
        optimality=(
            "best found within the search time limit; OR-Tools proves nothing here, "
            "but guided local search is at or near optimal on instances this size"
        ),
        wall_clock_s=time.perf_counter() - started,
    )


def _verify(client: RoutesClient, cfg: Config, trips: list[Trip]) -> str:
    """Ask OptimizeWaypoints to sequence each trip and compare against the solver."""
    from option1_native_api.solve_native import price_subset

    agreements = []
    for i, trip in enumerate(trips, 1):
        stop_ids = tuple(trip.delivery_ids)
        service_view = price_subset(client, cfg, stop_ids)
        same = service_view.sequence == trip.sequence or service_view.sequence == (
            trip.sequence[::-1]
        )
        delta = service_view.total_s - trip.total_s
        agreements.append(
            f"trip {i}: OptimizeWaypoints says {' -> '.join(service_view.sequence)} "
            f"at {hms(service_view.total_s)} "
            f"({'same sequence' if same else 'different sequence'}, "
            f"{delta:+d}s vs the solver)"
        )
    return "cross-check against the service's own sequencer -- " + "; ".join(agreements)


def main() -> None:
    offline = "--live" not in sys.argv
    cfg = Config(offline=offline)
    if offline:
        print("[offline simulation -- pass --live to call Amazon Location]\n")
    print(solve(cfg).render(cfg.max_trip_duration_s))


if __name__ == "__main__":
    main()
