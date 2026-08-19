"""Scenario and constraint configuration shared by both options."""

from dataclasses import dataclass, field


@dataclass
class Config:
    # --- AWS ---
    region: str = "us-east-1"
    profile: str | None = None

    # When True, no AWS calls are made. A local road-network approximation stands
    # in for the service so the sample runs (and the two options can be compared)
    # without credentials or spend. Results are illustrative, not real drive times.
    offline: bool = False

    # --- Routing options passed through to Amazon Location ---
    travel_mode: str = "Car"  # Car | Pedestrian | Scooter | Truck
    optimize_for: str = "FastestRoute"  # FastestRoute | ShortestRoute
    # ISO 8601. Fixed rather than "now" so runs are reproducible and so traffic
    # lookups are deterministic across the two options being compared.
    departure_time: str = "2026-09-15T08:00:00Z"
    use_traffic: bool = True

    # --- The constraint under evaluation ---
    # Maximum wall-clock duration of one trip, depot back to depot, inclusive of
    # travel and on-site service time.
    max_trip_duration_s: int = 2 * 3600

    # Time spent at each delivery point.
    service_duration_s: int = 15 * 60

    # Upper bound on concurrently available vehicles. The solver is free to use
    # fewer; each one used carries a fixed cost so trip count is minimized.
    max_vehicles: int = 4

    # Cost, in "equivalent seconds", of putting one more vehicle on the road.
    # Raise it to prefer fewer/longer trips, lower it to prefer more/shorter ones.
    vehicle_fixed_cost_s: int = 30 * 60

    # --- OR-Tools search (option 2 only) ---
    # Guided local search runs until this expires, so it is a floor on wall clock
    # as well as a ceiling. Three seconds is ample at this size; a few hundred
    # stops wants 30-60s.
    solver_time_limit_s: int = 3

    tags: dict = field(default_factory=lambda: {"sample": "amazon-location-vrp"})
