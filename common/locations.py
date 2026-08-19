"""The scenario: one central depot plus five delivery points.

Positions are [longitude, latitude] -- the order Amazon Location Service uses
everywhere in the Routes V2 API. Getting this backwards is the single most
common source of "NoMatch" errors, so the Stop type keeps them in API order and
exposes lat/lon accessors for display only.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Stop:
    id: str
    name: str
    position: tuple[float, float]  # (longitude, latitude)

    @property
    def lon(self) -> float:
        return self.position[0]

    @property
    def lat(self) -> float:
        return self.position[1]

    def as_position(self) -> list[float]:
        return [self.position[0], self.position[1]]


# Greater Seattle, tuned so the constraint actually bites without making the
# answer trivial. Every stop is reachable on its own well inside the limit, but
# all five in one run is not, so the engine has to make a real clustering
# decision -- which is the case the brief is asking about. The stops also fall
# into natural west (A, E) and east (B, C) groups with D to the south, so a
# clustering mistake is visible in the output rather than hidden in the totals.
DEPOT = Stop("DEPOT", "Central Depot (Seattle SODO)", (-122.3321, 47.5952))

DELIVERIES: list[Stop] = [
    Stop("A", "Location A (Ballard)", (-122.3844, 47.6684)),
    Stop("B", "Location B (Bellevue)", (-122.2015, 47.6101)),
    Stop("C", "Location C (Kirkland)", (-122.2059, 47.6769)),
    Stop("D", "Location D (Renton)", (-122.2171, 47.4829)),
    Stop("E", "Location E (West Seattle)", (-122.3870, 47.5707)),
]

ALL_STOPS: list[Stop] = [DEPOT] + DELIVERIES
BY_ID: dict[str, Stop] = {s.id: s for s in ALL_STOPS}
