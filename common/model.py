"""Shared result types so both options can be compared apples to apples."""

from __future__ import annotations

from dataclasses import dataclass, field


def hms(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def km(meters: float) -> str:
    return f"{meters / 1000:.1f} km"


@dataclass
class Trip:
    """One vehicle's depot-to-depot run."""

    sequence: list[str]  # stop ids, beginning and ending at the depot
    travel_s: int
    service_s: int
    distance_m: int

    @property
    def total_s(self) -> int:
        return self.travel_s + self.service_s

    @property
    def delivery_ids(self) -> list[str]:
        return [s for s in self.sequence[1:-1]]

    def describe(self) -> str:
        return (
            f"{' -> '.join(self.sequence)}  "
            f"[{hms(self.total_s)} total = {hms(self.travel_s)} driving "
            f"+ {hms(self.service_s)} on site, {km(self.distance_m)}]"
        )


@dataclass
class Solution:
    approach: str
    trips: list[Trip]
    api_calls: str
    api_call_count: int = 0
    notes: list[str] = field(default_factory=list)
    optimality: str = "unknown"
    wall_clock_s: float = 0.0

    @property
    def total_duration_s(self) -> int:
        return sum(t.total_s for t in self.trips)

    @property
    def total_distance_m(self) -> int:
        return sum(t.distance_m for t in self.trips)

    @property
    def longest_trip_s(self) -> int:
        return max((t.total_s for t in self.trips), default=0)

    def feasible_under(self, limit_s: int) -> bool:
        return all(t.total_s <= limit_s for t in self.trips)

    def render(self, limit_s: int) -> str:
        lines = [
            f"{self.approach}",
            "-" * len(self.approach),
            f"trips: {len(self.trips)}    "
            f"total time: {hms(self.total_duration_s)}    "
            f"total distance: {km(self.total_distance_m)}",
            f"longest trip: {hms(self.longest_trip_s)} "
            f"(limit {hms(limit_s)}) -> "
            f"{'within limit' if self.feasible_under(limit_s) else 'LIMIT EXCEEDED'}",
            f"optimality: {self.optimality}",
            f"API usage: {self.api_calls}",
            f"solve wall clock: {self.wall_clock_s:.2f}s",
            "",
        ]
        for i, trip in enumerate(self.trips, 1):
            lines.append(f"  Trip {i}: {trip.describe()}")
        if self.notes:
            lines.append("")
            for note in self.notes:
                lines.append(f"  note: {note}")
        return "\n".join(lines)
