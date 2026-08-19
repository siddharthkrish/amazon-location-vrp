"""Multi-trip vehicle routing with Amazon Location Service -- a runnable demo.

Answers one question in front of an audience: can Amazon Location Service
natively split a day's deliveries into several trips, each under a maximum
travel time? The demo walks the answer in six steps, printing what the service
does and does not return at each one.

    uv run demo.py                     # offline simulation, no AWS calls, no spend
    uv run demo.py --pause             # same, pausing between steps for presenting
    uv run demo.py --scaling           # the cost curve as stop count grows
    uv run demo.py --live --profile p  # real Amazon Location calls (billable)

Nothing here is deployed. The solver runs on this machine; the only AWS
interaction is read-only Routes V2 API calls, and only with --live.
"""

from __future__ import annotations

import argparse
import math
import random
import sys
import time

from common import locations
from common.config import Config
from common.locations import DELIVERIES, DEPOT, Stop
from common.model import Solution, hms
from option1_native_api.solve_native import price_subset, solve_exact, solve_sweep
from option2_matrix_solver.solve_matrix_ortools import (
    matrix_request_count,
    solve as solve_matrix,
)

WIDTH = 78


# --------------------------------------------------------------------------
# Presentation helpers
# --------------------------------------------------------------------------


class Narrator:
    """Prints step headers and, with --pause, waits between them."""

    def __init__(self, pause: bool):
        self.pause = pause
        self.n = 0

    def step(self, title: str) -> None:
        if self.n and self.pause:
            try:
                input("\n[enter to continue]")
            except EOFError:  # piped stdin: just keep going
                self.pause = False
        if self.n:
            print()
        self.n += 1
        self.header(f"STEP {self.n}  {title}")

    def header(self, title: str) -> None:
        print("=" * WIDTH)
        print(title)
        print("=" * WIDTH)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--live",
        action="store_true",
        help="call Amazon Location Service instead of simulating locally (billable)",
    )
    p.add_argument("--profile", help="AWS profile to use with --live")
    p.add_argument("--region", default="us-east-1")
    p.add_argument("--pause", action="store_true", help="wait for enter between steps")
    p.add_argument(
        "--scaling",
        action="store_true",
        help="run only the scaling table (offline; the point is call counts)",
    )
    p.add_argument(
        "--max-trip-minutes", type=int, default=120, help="max duration of one trip"
    )
    p.add_argument("--service-minutes", type=int, default=15, help="dwell per stop")
    p.add_argument("--max-vehicles", type=int, default=4)
    p.add_argument(
        "--travel-mode", default="Car", choices=["Car", "Pedestrian", "Scooter", "Truck"]
    )
    p.add_argument(
        "--skip-exact",
        action="store_true",
        help="skip the exponential ALS-only strategy (advisable above ~10 stops)",
    )
    return p.parse_args()


# --------------------------------------------------------------------------
# Step 1 -- the scenario
# --------------------------------------------------------------------------


def show_scenario(
    cfg: Config,
    live: bool,
    deliveries: list[Stop] = DELIVERIES,
    depot: Stop = DEPOT,
) -> None:
    mode = f"LIVE against {cfg.region}" if live else "OFFLINE simulation (no AWS calls)"
    print(f"mode              : {mode}")
    if not live:
        print("                    travel times are a local approximation, not real "
              "drive times")
    print(f"depot             : {depot.name} ({depot.lat:.4f}, {depot.lon:.4f})")
    print(f"delivery points   : {len(deliveries)}")
    for s in deliveries:
        print(f"                    {s.id}  {s.name}  ({s.lat:.4f}, {s.lon:.4f})")
    print(f"travel mode       : {cfg.travel_mode}, "
          f"{'traffic-aware' if cfg.use_traffic else 'free-flow'}, "
          f"departing {cfg.departure_time}")
    print(f"max trip duration : {hms(cfg.max_trip_duration_s)} (travel + on-site)")
    print(f"service per stop  : {hms(cfg.service_duration_s)}")
    print(f"vehicles available: up to {cfg.max_vehicles}")
    print()
    print("The question: can Amazon Location Service plan this itself?")


# --------------------------------------------------------------------------
# Step 2 -- what the service does natively
# --------------------------------------------------------------------------

OPTIMIZE_WAYPOINTS_PARAMETERS = (
    "Origin, OriginOptions, Destination, DestinationOptions, Waypoints, "
    "TravelMode, TravelModeOptions, OptimizeSequencingFor, DepartureTime, "
    "Traffic, Avoid, Exclude, Clustering, Driver, Key"
)


def show_native_attempt(
    cfg: Config,
    deliveries: list[Stop] = DELIVERIES,
    depot: Stop = DEPOT,
) -> None:
    """One OptimizeWaypoints call over every stop -- the honest first attempt."""
    print("Hand all the stops to OptimizeWaypoints and see what comes back.")
    print()
    from common.als_client import RoutesClient

    client = RoutesClient(cfg)
    trip = price_subset(
        client,
        cfg,
        tuple(s.id for s in deliveries),
        stops_by_id={stop.id: stop for stop in deliveries},
        depot=depot,
    )

    print(f"  returned : {' -> '.join(trip.sequence)}")
    print(f"  duration : {hms(trip.total_s)} "
          f"({hms(trip.travel_s)} driving + {hms(trip.service_s)} on site)")
    print(f"  limit    : {hms(cfg.max_trip_duration_s)}")
    over = trip.total_s - cfg.max_trip_duration_s
    if over > 0:
        print(f"  verdict  : ONE trip, {hms(over)} OVER the limit")
    else:
        print("  verdict  : one trip, within the limit -- the cap is not binding here")
    print()
    print("The sequence is optimal, and that is the part worth keeping: this is a")
    print("real travelling-salesman solve on the live road network, with per-stop")
    print("service times, access hours, appointments, precedence, driver work and")
    print("rest rules, truck profiles and traffic all supported.")
    print()
    print("What it will not do is split the work. The full parameter list is:")
    print()
    for line in _wrap(OPTIMIZE_WAYPOINTS_PARAMETERS, WIDTH - 4):
        print(f"    {line}")
    print()
    print("No max trip duration. No vehicle count. No capacity. Given n stops it")
    print("returns one trip containing all n, however long that takes.")
    print()
    print("One trap worth naming out loud: `Clustering` does NOT create trips. It")
    print("groups nearby waypoints so they are visited consecutively *within the")
    print("single returned route*, reported as a ClusterIndex. It is a route-shaping")
    print("hint, not fleet assignment.")
    print()
    print("So: Amazon Location Service is an excellent routing engine and is not a")
    print("fleet optimizer. The clustering decision is yours. Steps 3 and 4 are the")
    print("two ways to make it.")


def _wrap(text: str, width: int) -> list[str]:
    words, lines, current = text.split(), [], ""
    for word in words:
        if current and len(current) + 1 + len(word) > width:
            lines.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines


# --------------------------------------------------------------------------
# Steps 3 and 4 -- the two ways to make the clustering decision
# --------------------------------------------------------------------------


def run_strategies(
    cfg: Config, strategies: list[tuple[str, object]]
) -> list[Solution]:
    results: list[Solution] = []
    for label, fn in strategies:
        try:
            solution = fn(cfg)  # type: ignore[operator]
        except Exception as exc:  # keep going so one failure still yields a comparison
            print(f"!! {label} failed: {exc}\n")
            continue
        results.append(solution)
        print(solution.render(cfg.max_trip_duration_s))
        print()
    return results


# --------------------------------------------------------------------------
# Step 5 -- side by side
# --------------------------------------------------------------------------


def comparison_table(results: list[Solution], cfg: Config) -> None:
    header = f"{'approach':<44}{'trips':>6}{'total':>10}{'longest':>10}{'calls':>7}"
    print(header)
    print("-" * len(header))
    for r in results:
        print(
            f"{r.approach:<44}{len(r.trips):>6}"
            f"{hms(r.total_duration_s):>10}{hms(r.longest_trip_s):>10}"
            f"{r.api_call_count:>7}"
        )
    print()

    best = min(results, key=lambda r: (len(r.trips), r.total_duration_s))
    print(f"lowest cost solution found: {best.approach}")
    for i, trip in enumerate(best.trips, 1):
        print(f"  Trip {i}: {trip.describe()}")
    print()

    exact = next((r for r in results if r.optimality.startswith("optimal")), None)
    matrix = next((r for r in results if "OR-Tools" in r.approach), None)
    if exact and matrix:
        gap = matrix.total_duration_s - exact.total_duration_s
        verdict = (
            "matches the proven optimum"
            if gap == 0
            else f"{hms(abs(gap))} {'worse' if gap > 0 else 'better'} than the "
            f"exhaustive ALS-only result"
        )
        print(f"OR-Tools result vs proven optimum: {verdict}")
        print(f"  exhaustive ALS-only used : {exact.api_calls}")
        print(f"  matrix + solver used     : {matrix.api_calls}")
        print()
    sweep = next((r for r in results if "sweep" in r.approach), None)
    if sweep and matrix:
        gap = sweep.total_duration_s - matrix.total_duration_s
        if gap > 0:
            print(f"Clustering without a solver cost {hms(gap)} of extra time per day,")
            print(f"and pushed its longest trip to {hms(sweep.longest_trip_s)} against "
                  f"the {hms(cfg.max_trip_duration_s)} cap.")


# --------------------------------------------------------------------------
# Scaling: where the two options actually diverge
# --------------------------------------------------------------------------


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


def show_scaling() -> None:
    print("Option 1 exact prices every subset, so its call count is 2^n - 1.")
    print("When a split is needed, sweep uses n+1 calls plus failed-candidate retries.")
    print("Option 2 needs one matrix request until the cell quota forces tiling.")
    print()

    header = (
        f"{'stops':>6}{'opt1 exact calls':>20}{'opt1 sweep min':>18}"
        f"{'opt2 calls':>12}{'opt2 solve':>12}{'trips':>7}{'longest':>10}"
    )
    print(header)
    print("-" * len(header))

    for n in (5, 8, 10, 15, 25, 50, 100, 200):
        deliveries = synthetic_stops(n)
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
            solution = solve_matrix(
                cfg,
                verify_with_optimize_waypoints=False,
                deliveries=deliveries,
                depot=DEPOT,
            )
            trips = str(len(solution.trips))
            longest = hms(solution.longest_trip_s)
            calls2 = str(solution.api_call_count)
        except Exception as exc:
            trips, longest, calls2 = (
                "-",
                "infeasible",
                str(matrix_request_count(n + 1)),
            )
            print(f"       (n={n}: {exc})")
        elapsed = time.perf_counter() - started

        exact_calls = 2**n - 1
        exact_str = f"{exact_calls:,}" if exact_calls < 10**7 else f"{exact_calls:.2e}"
        print(
            f"{n:>6}{exact_str:>20}{f'>={n + 1}':>18}"
            f"{calls2:>12}{elapsed:>11.2f}s{trips:>7}{longest:>10}"
        )

    print()
    print("Reading this table:")
    print("  - Option 1 exact is unusable past roughly 12 stops. At 25 stops it is")
    print("    33 million billable OptimizeWaypoints calls for one day's plan.")
    print("  - Option 1 sweep stays cheap but gives up any optimality claim, and it")
    print("    cannot express capacity, time windows or shift rules at all.")
    print("  - Option 2 holds at one request until the matrix cell quota is reached,")
    print("    at 150 points per matrix axis, then tiles linearly in area.")
    print("  - Option 2 solve time is set by the search budget you choose, not by")
    print("    the API, so cost and latency stay under your control.")


# --------------------------------------------------------------------------


def main() -> None:
    args = parse_args()
    cfg = Config(
        region=args.region,
        profile=args.profile,
        offline=not args.live,
        travel_mode=args.travel_mode,
        max_trip_duration_s=args.max_trip_minutes * 60,
        service_duration_s=args.service_minutes * 60,
        max_vehicles=args.max_vehicles,
    )
    narrator = Narrator(args.pause)

    print()
    print("Amazon Location Service -- multi-trip vehicle routing under a time cap")
    print()

    if args.scaling:
        narrator.header("Scaling: API calls and solve time as the stop count grows")
        show_scaling()
        print()
        return

    narrator.step("The scenario")
    show_scenario(cfg, args.live, DELIVERIES, DEPOT)

    narrator.step("What Amazon Location Service does natively")
    show_native_attempt(cfg, DELIVERIES, DEPOT)

    results: list[Solution] = []

    narrator.step("Option 1 -- Amazon Location Service only")
    print("The API cannot cluster, so the code has to, using OptimizeWaypoints to")
    print("price each candidate set of stops. Two strategies, same oracle.")
    print()
    strategies = [] if args.skip_exact else [
        ("exact ALS-only", lambda config: solve_exact(config, DELIVERIES, DEPOT))
    ]
    strategies += [
        ("sweep ALS-only", lambda config: solve_sweep(config, DELIVERIES, DEPOT))
    ]
    results += run_strategies(cfg, strategies)

    narrator.step("Option 2 -- CalculateRouteMatrix + a local solver")
    print("Matrix calls for the road data, OR-Tools for the decisions. The max")
    print("trip duration becomes the capacity of a time dimension -- the same place")
    print("capacity, time windows and shift limits would go.")
    print()
    results += run_strategies(
        cfg,
        [
            (
                "matrix + OR-Tools",
                lambda config: solve_matrix(
                    config, deliveries=DELIVERIES, depot=DEPOT
                ),
            )
        ],
    )

    if len(results) > 1:
        narrator.step("Side by side")
        comparison_table(results, cfg)

    narrator.step("Scaling: API calls and solve time as the stop count grows")
    show_scaling()
    print()


if __name__ == "__main__":
    sys.exit(main())
