from __future__ import annotations

import unittest

from common.als_client import RoutesClient
from common.config import Config
from common.locations import DELIVERIES, DEPOT, Stop
from option1_native_api.solve_native import solve_exact, solve_sweep
from option2_matrix_solver.solve_matrix_ortools import (
    fetch_matrix,
    matrix_request_count,
    solve as solve_matrix,
)


class MatrixClient:
    def __init__(self) -> None:
        self.requests: list[tuple[int, int]] = []

    def calculate_route_matrix(
        self,
        origins: list[list[float]],
        destinations: list[list[float]],
    ) -> dict:
        self.requests.append((len(origins), len(destinations)))
        return {
            "RouteMatrix": [
                [
                    {
                        "Duration": int(origin[0]) * 1_000 + int(destination[0]),
                        "Distance": int(origin[0]) * 2_000 + int(destination[0]),
                    }
                    for destination in destinations
                ]
                for origin in origins
            ]
        }


class RequestClient:
    def __init__(self) -> None:
        self.request: dict | None = None

    def calculate_route_matrix(self, **request) -> dict:
        self.request = request
        return {
            "RouteMatrix": [[{"Duration": 0, "Distance": 0}]],
            "ErrorCount": 0,
        }


class VrpTests(unittest.TestCase):
    def config(self, **overrides) -> Config:
        values = {
            "offline": True,
            "solver_time_limit_s": 1,
        }
        values.update(overrides)
        return Config(**values)

    def assert_serves_every_delivery_once(self, solution) -> None:
        served = [
            stop_id
            for trip in solution.trips
            for stop_id in trip.delivery_ids
        ]
        self.assertEqual(sorted(served), sorted(stop.id for stop in DELIVERIES))
        self.assertEqual(len(served), len(set(served)))
        for trip in solution.trips:
            self.assertEqual(trip.sequence[0], DEPOT.id)
            self.assertEqual(trip.sequence[-1], DEPOT.id)

    def test_all_solvers_serve_each_delivery_once(self) -> None:
        cfg = self.config()
        solutions = [
            solve_exact(cfg, DELIVERIES, DEPOT),
            solve_sweep(cfg, DELIVERIES, DEPOT),
            solve_matrix(
                cfg,
                verify_with_optimize_waypoints=False,
                deliveries=DELIVERIES,
                depot=DEPOT,
            ),
        ]
        for solution in solutions:
            with self.subTest(solution=solution.approach):
                self.assert_serves_every_delivery_once(solution)
                self.assertLessEqual(len(solution.trips), cfg.max_vehicles)
                self.assertTrue(solution.feasible_under(cfg.max_trip_duration_s))

    def test_all_solvers_enforce_max_vehicles(self) -> None:
        cfg = self.config(max_vehicles=1)
        solvers = [
            lambda: solve_exact(cfg, DELIVERIES, DEPOT),
            lambda: solve_sweep(cfg, DELIVERIES, DEPOT),
            lambda: solve_matrix(
                cfg,
                verify_with_optimize_waypoints=False,
                deliveries=DELIVERIES,
                depot=DEPOT,
            ),
        ]
        for solver in solvers:
            with self.subTest(solver=solver):
                with self.assertRaisesRegex(RuntimeError, "vehicle"):
                    solver()

    def test_api_call_counts_match_actual_requests(self) -> None:
        cfg = self.config()
        exact = solve_exact(cfg, DELIVERIES, DEPOT)
        sweep = solve_sweep(cfg, DELIVERIES, DEPOT)
        matrix = solve_matrix(
            cfg,
            verify_with_optimize_waypoints=False,
            deliveries=DELIVERIES,
            depot=DEPOT,
        )

        self.assertEqual(exact.api_call_count, 2 ** len(DELIVERIES) - 1)
        self.assertEqual(sweep.api_call_count, 7)
        self.assertEqual(matrix.api_call_count, matrix_request_count(len(DELIVERIES) + 1))

    def test_fetch_matrix_tiles_and_reassembles_every_cell(self) -> None:
        stops = [
            Stop(str(index), f"Stop {index}", (float(index), 0.0))
            for index in range(151)
        ]
        client = MatrixClient()

        durations, distances = fetch_matrix(client, stops)  # type: ignore[arg-type]

        self.assertEqual(client.requests, [(150, 150), (150, 1), (1, 150), (1, 1)])
        self.assertEqual(durations[149][150], 149_150)
        self.assertEqual(durations[150][149], 150_149)
        self.assertEqual(distances[150][150], 300_150)

    def test_route_matrix_default_boundary_matches_service_limit(self) -> None:
        client = RoutesClient(self.config())
        request_client = RequestClient()
        client.config.offline = False
        client._client = request_client

        client.calculate_route_matrix([[0.0, 0.0]])

        auto_circle = request_client.request["RoutingBoundary"]["Geometry"][
            "AutoCircle"
        ]
        self.assertEqual(auto_circle["Margin"], 10_000)
        self.assertEqual(auto_circle["MaxRadius"], 190_000)
        self.assertEqual(auto_circle["Margin"] + auto_circle["MaxRadius"], 200_000)

    def test_route_matrix_rejects_boundary_over_service_limit(self) -> None:
        client = RoutesClient(self.config())

        with self.assertRaisesRegex(ValueError, "must be at most 200,000 m"):
            client.calculate_route_matrix(
                [[0.0, 0.0]],
                margin_m=10_000,
                max_radius_m=200_000,
            )


if __name__ == "__main__":
    unittest.main()
