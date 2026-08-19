"""Thin wrapper over the Amazon Location Service Routes V2 (`geo-routes`) client.

Two jobs beyond passing calls through:

1. Metering. Every request is counted, because the cost difference between the
   two options in this sample is measured in API calls, not code.
2. An offline stand-in. With `Config.offline`, requests are answered by a local
   great-circle approximation shaped exactly like the real responses, so the
   sample runs end to end without credentials or spend. Offline numbers are
   illustrative only -- they know nothing about roads, ferries or traffic.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from .config import Config
from .matrix_cache import S3MatrixCache, cache_key


@dataclass
class CallLog:
    """Per-operation request counter, plus matrix cells billed and cache hits."""

    counts: dict[str, int] = field(default_factory=dict)
    matrix_cells: int = 0
    cache_hits: int = 0

    def record(self, operation: str, cells: int = 0) -> None:
        self.counts[operation] = self.counts.get(operation, 0) + 1
        self.matrix_cells += cells

    def record_cache_hit(self) -> None:
        self.cache_hits += 1

    @property
    def total(self) -> int:
        return sum(self.counts.values())

    def summary(self) -> str:
        if not self.counts:
            return "no API calls" + (
                f" ({self.cache_hits} served from cache)" if self.cache_hits else ""
            )
        parts = [f"{op} x{n}" for op, n in sorted(self.counts.items())]
        if self.matrix_cells:
            parts.append(f"{self.matrix_cells} matrix cells")
        if self.cache_hits:
            parts.append(f"{self.cache_hits} served from cache")
        return ", ".join(parts)


# --------------------------------------------------------------------------
# Offline approximation
# --------------------------------------------------------------------------

_EARTH_RADIUS_M = 6_371_000.0
# Roads are not straight lines. This inflates great-circle distance towards
# something road-like for the offline mode only.
_DETOUR_FACTOR = 1.32


def _haversine_m(a: Sequence[float], b: Sequence[float]) -> float:
    lon1, lat1, lon2, lat2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    dlon, dlat = lon2 - lon1, lat2 - lat1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_M * math.asin(math.sqrt(h))


def _offline_leg(a: Sequence[float], b: Sequence[float]) -> dict[str, int]:
    """Approximate one origin->destination leg as {Distance, Duration}."""
    if a[0] == b[0] and a[1] == b[1]:
        return {"Distance": 0, "Duration": 0}

    distance = _haversine_m(a, b) * _DETOUR_FACTOR
    # Short hops are city streets; long hops pick up freeway speeds.
    if distance < 8_000:
        speed_kph = 30.0
    elif distance < 25_000:
        speed_kph = 55.0
    else:
        speed_kph = 80.0

    # Real road networks are not symmetric (one-ways, ramp access, tolls). A
    # small deterministic skew keeps the sample honest about that, and exercises
    # the asymmetric-matrix code paths in both options.
    skew = 1.0 + (0.04 if (b[0] - a[0]) > 0 else -0.02)

    duration = distance / (speed_kph * 1000 / 3600) * skew
    return {"Distance": int(round(distance)), "Duration": int(round(duration))}


def _tsp_order(
    positions: list[Sequence[float]],
    matrix: list[list[int]],
    open_ended: bool,
) -> list[int]:
    """Exact optimal visit order over interior nodes, for the offline stub.

    Node 0 is the origin and, unless `open_ended`, the last node is the
    destination. Brute force is fine here: this stub only ever sees the small
    subsets the sample generates. Real runs use the service instead.
    """
    n = len(positions)
    interior = list(range(1, n - 1)) if not open_ended else list(range(1, n))
    if len(interior) > 8:
        raise ValueError("offline TSP stub is limited to 8 interior stops")

    end = (n - 1) if not open_ended else None
    best_order, best_cost = None, math.inf
    for perm in itertools.permutations(interior):
        seq = [0, *perm] + ([end] if end is not None else [])
        cost = sum(matrix[seq[i]][seq[i + 1]] for i in range(len(seq) - 1))
        if cost < best_cost:
            best_cost, best_order = cost, seq
    return list(best_order or [0])


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class RoutesClient:
    """Metered facade over `geo-routes`, with an offline mode."""

    def __init__(self, config: Config, cache: S3MatrixCache | None = None):
        self.config = config
        self.calls = CallLog()
        # Inert unless VRP_MATRIX_CACHE_BUCKET is set. Offline runs skip it: the
        # local approximation is free, so caching it would only obscure the
        # call counts this sample is trying to measure.
        self.cache = cache if cache is not None else S3MatrixCache()
        self._client = None
        if not config.offline:
            import boto3  # imported lazily so offline mode needs no boto3

            session = boto3.Session(
                profile_name=config.profile, region_name=config.region
            )
            self._client = session.client("geo-routes")

    # -- shared request fragments -----------------------------------------

    def _traffic(self) -> dict[str, Any]:
        return {
            "Usage": "UseTrafficData" if self.config.use_traffic else "IgnoreTrafficData"
        }

    # -- CalculateRouteMatrix ---------------------------------------------

    def calculate_route_matrix(
        self,
        origins: list[Sequence[float]],
        destinations: list[Sequence[float]] | None = None,
        margin_m: int = 10_000,
        max_radius_m: int = 400_000,
    ) -> dict[str, Any]:
        """Travel time/distance for every origin x destination pair.

        `RoutingBoundary` is required in practice. `AutoCircle` is the safe
        default: the service fits a circle around the supplied points itself, so
        no stop can fall outside the boundary. `Unbounded: true` is accepted but
        carries a much smaller maximum matrix size, so avoid it for fleet work.
        """
        destinations = destinations if destinations is not None else origins
        cells = len(origins) * len(destinations)

        # Offline deliberately returns before the cache is touched, in both
        # directions. Simulated travel times must never be written to a cache
        # that a later --live run could read back and mistake for real drive
        # times, and reading real cached matrices here would defeat the point of
        # a deterministic, network-free mode.
        if self.config.offline:
            self.calls.record("CalculateRouteMatrix", cells)
            return {
                "RouteMatrix": [
                    [_offline_leg(o, d) for d in destinations] for o in origins
                ],
                "ErrorCount": 0,
                "PricingBucket": "OFFLINE-SIMULATION",
            }

        key = cache_key(
            origins,
            destinations,
            self.config.travel_mode,
            self.config.optimize_for,
            self.config.departure_time,
            self.config.use_traffic,
        )
        cached = self.cache.get(key)
        if cached is not None:
            self.calls.record_cache_hit()
            return cached

        request: dict[str, Any] = {
            "Origins": [{"Position": list(p)} for p in origins],
            "Destinations": [{"Position": list(p)} for p in destinations],
            "RoutingBoundary": {
                "Geometry": {
                    "AutoCircle": {"Margin": margin_m, "MaxRadius": max_radius_m}
                }
            },
            "TravelMode": self.config.travel_mode,
            "OptimizeRoutingFor": self.config.optimize_for,
            "DepartureTime": self.config.departure_time,
            "Traffic": self._traffic(),
        }
        response = self._client.calculate_route_matrix(**request)
        self.calls.record("CalculateRouteMatrix", cells)

        if response.get("ErrorCount"):
            bad = [
                (i, j, cell.get("Error"))
                for i, row in enumerate(response["RouteMatrix"])
                for j, cell in enumerate(row)
                if cell.get("Error")
            ]
            raise RuntimeError(
                f"matrix returned {response['ErrorCount']} uncomputable cell(s): {bad[:5]}"
            )

        self.cache.put(key, response)  # only clean responses are worth keeping
        return response

    # -- OptimizeWaypoints ------------------------------------------------

    def optimize_waypoints(
        self,
        origin: Sequence[float],
        waypoints: list[dict[str, Any]],
        destination: Sequence[float] | None = None,
        origin_id: str = "DEPOT",
        destination_id: str = "DEPOT",
    ) -> dict[str, Any]:
        """Optimal visit sequence for one vehicle over one set of stops.

        `waypoints` entries are API-shaped: {"Id", "Position", "ServiceDuration"}
        and optionally "AccessHours" / "AppointmentTime" / "Before". Note that
        "Before" holds integer *indices* into this list, not waypoint ids.

        This is a travelling-salesman solve, not a vehicle-routing solve: one
        vehicle, one trip, every supplied stop visited. There is no parameter for
        a maximum trip duration, a vehicle count, or a capacity.
        """
        if self.config.offline:
            return self._offline_optimize(
                origin, waypoints, destination, origin_id, destination_id
            )

        request: dict[str, Any] = {
            "Origin": list(origin),
            "OriginOptions": {"Id": origin_id},
            "Waypoints": waypoints,
            "TravelMode": self.config.travel_mode,
            "OptimizeSequencingFor": self.config.optimize_for,
            "DepartureTime": self.config.departure_time,
            "Traffic": self._traffic(),
        }
        if destination is not None:
            request["Destination"] = list(destination)
            request["DestinationOptions"] = {"Id": destination_id}

        response = self._client.optimize_waypoints(**request)
        self.calls.record("OptimizeWaypoints")

        if response.get("ImpedingWaypoints"):
            blocked = [
                (w["Id"], w.get("FailedConstraints"))
                for w in response["ImpedingWaypoints"]
            ]
            raise RuntimeError(f"waypoints could not be served: {blocked}")
        return response

    def _offline_optimize(
        self,
        origin: Sequence[float],
        waypoints: list[dict[str, Any]],
        destination: Sequence[float] | None,
        origin_id: str,
        destination_id: str,
    ) -> dict[str, Any]:
        """Emulate OptimizeWaypoints, matching the real response shape."""
        open_ended = destination is None
        positions = [list(origin)] + [list(w["Position"]) for w in waypoints]
        ids = [origin_id] + [w["Id"] for w in waypoints]
        if not open_ended:
            positions.append(list(destination))
            ids.append(destination_id)

        matrix = [[_offline_leg(a, b)["Duration"] for b in positions] for a in positions]
        order = _tsp_order(positions, matrix, open_ended)
        self.calls.record("OptimizeWaypoints")

        service_by_id = {w["Id"]: int(w.get("ServiceDuration", 0)) for w in waypoints}
        connections, total_distance, total_travel = [], 0, 0
        for i in range(len(order) - 1):
            a, b = order[i], order[i + 1]
            leg = _offline_leg(positions[a], positions[b])
            total_distance += leg["Distance"]
            total_travel += leg["Duration"]
            connections.append(
                {
                    "From": ids[a],
                    "To": ids[b],
                    "Distance": leg["Distance"],
                    "TravelDuration": leg["Duration"],
                    "WaitDuration": 0,
                    "RestDuration": 0,
                }
            )

        total_service = sum(service_by_id.get(ids[i], 0) for i in order)
        return {
            "Connections": connections,
            "Distance": total_distance,
            "Duration": total_travel + total_service,
            "OptimizedWaypoints": [
                {"Id": ids[i], "Position": positions[i]} for i in order
            ],
            "TimeBreakdown": {
                "TravelDuration": total_travel,
                "ServiceDuration": total_service,
                "WaitDuration": 0,
                "RestDuration": 0,
            },
            "ImpedingWaypoints": [],
            "PricingBucket": "OFFLINE-SIMULATION",
        }


def waypoint(stop, service_duration_s: int) -> dict[str, Any]:
    """Build an API waypoint entry from a Stop."""
    return {
        "Id": stop.id,
        "Position": stop.as_position(),
        "ServiceDuration": service_duration_s,
    }


def positions_of(stops: Iterable) -> list[list[float]]:
    return [s.as_position() for s in stops]
