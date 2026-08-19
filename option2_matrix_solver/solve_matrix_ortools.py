"""Option 2 -- CalculateRouteMatrix for the road data, OR-Tools for the decisions.

This is the recommended shape. It separates the two halves of the problem:

  Amazon Location Service answers the road-network question. Tiled
  CalculateRouteMatrix calls return real, traffic-aware, travel-mode-aware
  driving times for every pair of points. That is the part you cannot compute
  yourself, and the part straight-line distance gets badly wrong.

  OR-Tools answers the combinatorial question. Given the matrix, it decides how
  many trips to run, which stops go on which trip, and in what order -- subject
  to the maximum trip duration, and to whatever else you add later (capacity,
  time windows, driver shifts, skills, pickup-and-delivery pairs).

Cost and scaling: one or more tiled matrix calls cover (n+1)^2 cells regardless
of how hard the combinatorics are, and the solver runs locally in milliseconds
to seconds. That is the property Option 1 lacks.

Optionally re-checks each resulting trip against OptimizeWaypoints, which is a
useful way to confirm the matrix-driven sequence agrees with the service's own.
"""

from __future__ import annotations

import math
import sys
import time
from pathlib import Path
from typing import Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from common.als_client import RoutesClient, positions_of
from common.config import Config
from common.locations import DELIVERIES, DEPOT, Stop
from common.model import Solution, Trip, hms

DEPOT_INDEX = 0
MATRIX_TILE_SIZE = 150


def matrix_request_count(n_points: int) -> int:
    """Number of square matrix requests needed for the configured tile size."""
    return math.ceil(n_points / MATRIX_TILE_SIZE) ** 2


def fetch_matrix(
    client: RoutesClient,
    stops: Sequence[Stop],
) -> tuple[list[list[int]], list[list[int]]]:
    """Fetch a full matrix in origin/destination tiles of at most 150x150."""
    positions = positions_of(stops)
    n = len(positions)
    durations = [[0] * n for _ in range(n)]
    distances = [[0] * n for _ in range(n)]

    for origin_start in range(0, n, MATRIX_TILE_SIZE):
        origins = positions[origin_start : origin_start + MATRIX_TILE_SIZE]
        for destination_start in range(0, n, MATRIX_TILE_SIZE):
            destinations = positions[
                destination_start : destination_start + MATRIX_TILE_SIZE
            ]
            response = client.calculate_route_matrix(origins, destinations)
            for row_offset, row in enumerate(response["RouteMatrix"]):
                for column_offset, cell in enumerate(row):
                    i = origin_start + row_offset
                    j = destination_start + column_offset
                    durations[i][j] = int(cell["Duration"])
                    distances[i][j] = int(cell["Distance"])
    return durations, distances


def solve(
    cfg: Config,
    verify_with_optimize_waypoints: bool = True,
    deliveries: Sequence[Stop] = DELIVERIES,
    depot: Stop = DEPOT,
) -> Solution:
    started = time.perf_counter()
    client = RoutesClient(cfg)
    all_stops = [depot, *deliveries]
    durations, distances = fetch_matrix(client, all_stops)

    n = len(all_stops)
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
            f"no assignment of {len(deliveries)} stops to at most "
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
                sequence=[all_stops[i].id for i in nodes],
                travel_s=travel_s,
                service_s=sum(service[i] for i in nodes),
                distance_m=distance_m,
            )
        )

    notes = [
        f"{client.calls.counts.get('CalculateRouteMatrix', 0)} "
        f"CalculateRouteMatrix request(s) covered all {n}x{n} pairs; "
        f"the solver then ran entirely locally",
        "max travel time is expressed as the capacity of an OR-Tools time "
        "dimension, which is where capacity, time windows and shift limits "
        "would also go",
    ]

    if verify_with_optimize_waypoints:
        matrix_requests = client.calls.counts.get("CalculateRouteMatrix", 0)
        notes.append(
            f"the solve itself needed {matrix_requests} matrix request(s); the "
            f"{len(trips)} "
            f"OptimizeWaypoints calls below are an optional cross-check and are "
            f"not required in production"
        )
        notes.append(_verify(client, cfg, trips, deliveries, depot))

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


def _verify(
    client: RoutesClient,
    cfg: Config,
    trips: list[Trip],
    deliveries: Sequence[Stop],
    depot: Stop,
) -> str:
    """Ask OptimizeWaypoints to sequence each trip and compare against the solver."""
    from option1_native_api.solve_native import price_subset

    stops_by_id = {stop.id: stop for stop in deliveries}
    agreements = []
    for i, trip in enumerate(trips, 1):
        stop_ids = tuple(trip.delivery_ids)
        service_view = price_subset(
            client,
            cfg,
            stop_ids,
            stops_by_id=stops_by_id,
            depot=depot,
        )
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
