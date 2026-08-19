"""Where the two options diverge: cost and feasibility as the fleet grows.

Runs the matrix + solver approach over synthetic stop sets of increasing size and
reports what each approach would cost at that size. Offline only -- the point is
the call counts and the solver's wall clock, not the drive times.

    python scaling_demo.py
"""

from __future__ import annotations

import math
import random
import time

from common import locations
from common.config import Config
from common.locations import Stop
from common.model import hms

# Matrix cell quota per CalculateRouteMatrix request. Bounded requests (a
# RoutingBoundary geometry, as this sample uses) allow far more cells than
# `Unbounded: true`. Confirm the current figure for your region against the
# Amazon Location Service quotas page before sizing on it.
MATRIX_CELL_LIMIT = 22_500  # 150 x 150


def synthetic_stops(n: int, seed: int = 7) -> list[Stop]:
    """n delivery points scattered around the depot, deterministic per n."""
    rng = random.Random(seed)
    stops = []
    for i in range(n):
        # ~0.35 degrees is roughly a 40 km box: dense enough to be a real
        # metro-area delivery day.
        lon = locations.DEPOT.lon + rng.uniform(-0.35, 0.35)
        lat = locations.DEPOT.lat + rng.uniform(-0.25, 0.25)
        stops.append(Stop(f"S{i:03d}", f"Stop {i}", (lon, lat)))
    return stops


def matrix_requests(n_points: int) -> int:
    """Requests needed to cover an n x n matrix, tiled to the cell quota."""
    cells = n_points * n_points
    if cells <= MATRIX_CELL_LIMIT:
        return 1
    # Tile into square blocks that fit the quota.
    block = int(math.isqrt(MATRIX_CELL_LIMIT))
    tiles = math.ceil(n_points / block)
    return tiles * tiles


def main() -> None:
    print("=" * 92)
    print("Scaling: API calls and solve time as the stop count grows")
    print("=" * 92)
    print("Option 1 exact prices every subset, so its call count is 2^n - 1.")
    print("Option 2 needs one matrix request until the cell quota forces tiling.")
    print()

    header = (
        f"{'stops':>6}{'opt1 exact calls':>20}{'opt1 sweep calls':>18}"
        f"{'opt2 calls':>12}{'opt2 solve':>12}{'trips':>7}{'longest':>10}"
    )
    print(header)
    print("-" * len(header))

    from option2_matrix_solver import solve_matrix_ortools as opt2

    for n in (5, 8, 10, 15, 25, 50, 100, 200):
        locations.DELIVERIES = synthetic_stops(n)
        locations.ALL_STOPS = [locations.DEPOT] + locations.DELIVERIES
        locations.BY_ID = {s.id: s for s in locations.ALL_STOPS}
        opt2.ALL_STOPS = locations.ALL_STOPS
        opt2.DELIVERIES = locations.DELIVERIES

        # Offer plenty of vehicles and let the per-vehicle fixed cost decide how
        # many actually get used. Under-provisioning here just makes the model
        # infeasible, which says nothing about routing quality.
        cfg = Config(
            offline=True,
            max_vehicles=max(3, math.ceil(n * 0.6)),
            solver_time_limit_s=2 if n <= 50 else 5,
        )
        started = time.perf_counter()
        try:
            solution = opt2.solve(cfg, verify_with_optimize_waypoints=False)
            trips = str(len(solution.trips))
            longest = hms(solution.longest_trip_s)
            calls2 = str(solution.api_call_count)
        except Exception as exc:
            trips, longest, calls2 = "-", "infeasible", str(matrix_requests(n + 1))
            print(f"       (n={n}: {exc})")
        elapsed = time.perf_counter() - started

        exact_calls = 2**n - 1
        exact_str = f"{exact_calls:,}" if exact_calls < 10**7 else f"{exact_calls:.2e}"
        print(
            f"{n:>6}{exact_str:>20}{n + 1:>18}"
            f"{calls2:>12}{elapsed:>11.2f}s{trips:>7}{longest:>10}"
        )

    print()
    print("Reading this table:")
    print("  - Option 1 exact is unusable past roughly 12 stops. At 25 stops it is")
    print("    33 million billable OptimizeWaypoints calls for one day's plan.")
    print("  - Option 1 sweep stays cheap but gives up any optimality claim, and it")
    print("    cannot express capacity, time windows or shift rules at all.")
    print("  - Option 2 holds at one request until the matrix cell quota is reached,")
    print(f"    around {int(math.isqrt(MATRIX_CELL_LIMIT))} points, then tiles linearly in area.")
    print("  - Option 2 solve time is set by the search budget you choose, not by")
    print("    the API, so cost and latency stay under your control.")


if __name__ == "__main__":
    main()
