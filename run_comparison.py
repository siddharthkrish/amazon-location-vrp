"""Run both options against the same scenario and print a side-by-side comparison.

    python run_comparison.py            # offline simulation, no AWS calls
    python run_comparison.py --live     # calls Amazon Location Service (billable)
"""

from __future__ import annotations

import argparse
import sys

from common.config import Config
from common.locations import DELIVERIES, DEPOT
from common.model import Solution, hms
from option1_native_api.solve_native import solve_exact, solve_sweep
from option2_matrix_solver.solve_matrix_ortools import solve as solve_matrix


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--live", action="store_true", help="call Amazon Location Service")
    p.add_argument("--profile", help="AWS profile to use with --live")
    p.add_argument("--region", default="us-east-1")
    p.add_argument(
        "--max-trip-minutes", type=int, default=120, help="max travel time per trip"
    )
    p.add_argument("--service-minutes", type=int, default=15, help="dwell per stop")
    p.add_argument("--max-vehicles", type=int, default=4)
    p.add_argument("--travel-mode", default="Car", choices=["Car", "Pedestrian", "Scooter", "Truck"])
    p.add_argument(
        "--skip-exact",
        action="store_true",
        help="skip the exponential ALS-only strategy (advisable above ~12 stops)",
    )
    return p.parse_args()


def banner(cfg: Config, live: bool) -> None:
    print("=" * 78)
    print("Amazon Location Service -- multi-trip vehicle routing under a time cap")
    print("=" * 78)
    mode = f"LIVE against {cfg.region}" if live else "OFFLINE simulation (no AWS calls)"
    print(f"mode              : {mode}")
    if not live:
        print("                    travel times are a local approximation, not real "
              "drive times")
    print(f"depot             : {DEPOT.name} "
          f"({DEPOT.lat:.4f}, {DEPOT.lon:.4f})")
    print(f"delivery points   : {len(DELIVERIES)}")
    for s in DELIVERIES:
        print(f"                    {s.id}  {s.name}  ({s.lat:.4f}, {s.lon:.4f})")
    print(f"travel mode       : {cfg.travel_mode}, "
          f"{'traffic-aware' if cfg.use_traffic else 'free-flow'}, "
          f"departing {cfg.departure_time}")
    print(f"max trip duration : {hms(cfg.max_trip_duration_s)} (travel + on-site)")
    print(f"service per stop  : {hms(cfg.service_duration_s)}")
    print(f"vehicles available: up to {cfg.max_vehicles}")
    print()


def comparison_table(results: list[Solution], cfg: Config) -> None:
    print("=" * 78)
    print("Side by side")
    print("=" * 78)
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
    banner(cfg, args.live)

    results: list[Solution] = []
    strategies = [] if args.skip_exact else [("exact ALS-only", solve_exact)]
    strategies += [("sweep ALS-only", solve_sweep), ("matrix + OR-Tools", solve_matrix)]

    for label, fn in strategies:
        try:
            solution = fn(cfg)
        except Exception as exc:  # keep going so one failure still yields a comparison
            print(f"!! {label} failed: {exc}\n")
            continue
        results.append(solution)
        print(solution.render(cfg.max_trip_duration_s))
        print()

    if len(results) > 1:
        comparison_table(results, cfg)


if __name__ == "__main__":
    sys.exit(main())
