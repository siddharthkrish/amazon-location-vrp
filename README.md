# Multi-trip vehicle routing with Amazon Location Service

A runnable evaluation of whether Amazon Location Service can natively solve a
Vehicle Routing Problem: one depot, five delivery points, every vehicle leaving
from and returning to the depot, under a **maximum travel time per trip** — and
if not, what to build instead.

Two implementations of the same scenario are included so the tradeoff is
measurable rather than asserted:

| | Option 1 | Option 2 |
|---|---|---|
| Routing data | `OptimizeWaypoints` | `CalculateRouteMatrix` |
| Clustering + sequencing decisions | your own code, calling the API as an oracle | OR-Tools, locally |
| API calls at 5 stops | 31 (exact) / 7 (heuristic) | 1 |
| API calls at 200 stops | 1.6 × 10⁶⁰ (exact) / 201 (heuristic) | 1 |
| Optimality | provable, but only at toy sizes | at or near optimal at real sizes |
| Extra constraints (capacity, time windows, shifts) | not expressible | expressible |

![Architecture Diagram](architecture.png)

The diagram is the production topology Option 2 scales into. The sample itself
runs the solver locally and needs none of it — `template.yaml` provisions only
the two pieces that pay for themselves immediately: the IAM policy and the matrix
cache.

## The short answer

**No, not natively — and the reason is a clean split, not a gap in the docs.**

The problem has two halves, and Amazon Location Service is built to answer one
of them completely and the other not at all.

**Sequencing within one trip: yes, and it is genuinely optimal.**
`OptimizeWaypoints` takes a set of stops and one vehicle and returns the best
order to visit them in. It is a real travelling-salesman solver working on the
live road network, and it is richer than most people expect — it handles per-stop
service durations, access hours, fixed appointment times, precedence constraints
(`Before`), EU-style driver work and rest cycles, truck dimension and hazmat
profiles, toll and ferry avoidance, and traffic at a given departure time. You
should not try to reimplement any of that.

**Clustering into multiple trips under a time cap: no.** `OptimizeWaypoints` has
no parameter for a maximum trip duration, no vehicle count, and no capacity. Its
entire request shape is:

```
Origin, OriginOptions, Destination, DestinationOptions, Waypoints,
TravelMode, TravelModeOptions, OptimizeSequencingFor, DepartureTime,
Traffic, Avoid, Exclude, Clustering, Driver, Key
```

Given five stops, it returns one trip containing all five, however long that
takes. It will not tell you "this needs two vehicles", and it will not propose
`Depot → B → A → Depot` plus `Depot → C → E → D → Depot`. That decision —
how many trips, and which stops go on each — is yours.

One point of genuine confusion worth clearing up: the `Clustering` parameter
does **not** create multiple trips. It groups nearby waypoints so they get
visited consecutively *within the single returned route*, reported as a
`ClusterIndex` per waypoint. It is a route-shaping hint, not fleet assignment.

So the capability question resolves as: Amazon Location Service is an excellent
**routing engine** and is not a **fleet optimizer**. There is no managed AWS
service that solves capacitated VRP end to end; the documented pattern is to pair
Location's matrix API with a solver, which is Option 2 below.

## What the sample actually shows

Scenario: depot in Seattle SODO, five stops (Ballard, Bellevue, Kirkland,
Renton, West Seattle), 15 minutes of service time per stop, **2-hour cap per
trip**.

All five in one run takes **2h53m**, so the cap forces a split. All three
strategies find a two-trip plan; they do not all find the same one.

```
approach                                     trips     total   longest  calls
-----------------------------------------------------------------------------
Option 1 (ALS only) -- exact                     2     3h04m     1h52m     32
Option 1 (ALS only) -- sweep heuristic           2     3h17m     1h56m      7
Option 2 (CalculateRouteMatrix + OR-Tools)       2     3h04m     1h52m      3

Trip 1: DEPOT -> A -> E -> DEPOT        [1h11m = 41m driving + 30m on site]
Trip 2: DEPOT -> B -> C -> D -> DEPOT   [1h52m = 1h07m driving + 45m on site]
```

Three things to take from this:

1. **OR-Tools matched the proven optimum using one API call instead of 32.** The
   exact Option 1 result is a genuine optimum — every subset priced by the
   service, then partitioned exactly — so this is a real cross-check, not two
   heuristics agreeing with each other.
2. **The cheap ALS-only heuristic was 13 minutes worse per day** and pushed its
   longest trip to 1h56m, four minutes from breaching. That is the cost of doing
   clustering without a solver.
3. **The sequences agree.** Option 2 optionally re-runs each of its trips through
   `OptimizeWaypoints`, and the service returns the same order at the same
   duration. The matrix carries enough information to sequence correctly.

Then the scaling behaviour, which is the part that should drive the decision:

```
 stops    opt1 exact calls  opt1 sweep calls  opt2 calls  opt2 solve  trips   longest
-------------------------------------------------------------------------------------
     5                  31                 6           1       2.01s      2     1h56m
    10               1,023                11           1       2.00s      4     1h57m
    25            3.36e+07                26           1       2.00s      9     1h58m
    50            1.13e+15                51           1       2.00s     17     1h59m
   100            1.27e+30               101           1       5.01s     33     1h59m
   200            1.61e+60               201           1       5.06s     61     1h59m
```

200 stops, 61 trips, every one inside the 2-hour cap, from **one API call and
five seconds of local compute**. The exact ALS-only approach is already
unusable at 25 stops (33 million billable calls for a single day's plan).

## Option 1 in detail — `option1_native_api/solve_native.py`

Uses nothing but Amazon Location Service. Because the API cannot cluster, the
code has to, using `OptimizeWaypoints` to price each candidate set of stops.

**`solve_exact`** prices all 2ⁿ−1 non-empty subsets (one call each), discards
those exceeding the cap, then runs an exact set-partitioning dynamic program over
bitmasks to pick the cheapest combination of within-limit trips. This is the
mathematically optimal multi-trip plan, obtained using only Location for routing
knowledge. It is also O(2ⁿ) API calls, which is why it exists as a benchmark
rather than a recommendation.

**`solve_sweep`** is what an ALS-only production system realistically looks like:
order stops by compass bearing from the depot, add them to a trip until
`OptimizeWaypoints` reports the cap would be breached, then start a new trip.
Linear in stop count, so it scales — but with no optimality guarantee, and no way
to express vehicle capacity, delivery time windows, or driver shift limits, since
those live in the clustering decision the API does not make.

## Option 2 in detail — `option2_matrix_solver/solve_matrix_ortools.py`

The recommended shape. Each system does the part it is good at.

**Amazon Location Service answers the road question.** One
`CalculateRouteMatrix` call returns traffic-aware, travel-mode-aware driving
times and distances for every pair of points. This is the part you cannot
compute yourself, and the part straight-line distance gets badly wrong.

**OR-Tools answers the combinatorial question.** The maximum travel time becomes
the capacity of a time dimension:

```python
routing.AddDimension(
    transit_cb,               # driving time + service time at the stop being left
    0,                        # slack: raise to allow waiting for time windows
    cfg.max_trip_duration_s,  # <-- the constraint under evaluation
    True,                     # fix start cumul to zero, so the end cumul IS trip duration
    "Time",
)
routing.SetFixedCostOfAllVehicles(cfg.vehicle_fixed_cost_s)  # prefer fewer, fuller trips
```

That dimension is also the extension point. Everything a real fleet needs is a
few lines in the same model, and none of it requires more API calls:

| Requirement | How |
|---|---|
| Vehicle capacity (weight, volume, pallets) | a second dimension with per-vehicle capacities |
| Delivery time windows | `dimension.CumulVar(index).SetRange(open, close)` plus slack |
| Driver shift length | `SetSpanUpperBoundForVehicle` |
| Multiple depots | per-vehicle start/end indices in `RoutingIndexManager` |
| Optional / overflow orders | `AddDisjunction` with a drop penalty |
| Vehicle skills, certifications | `SetAllowedVehiclesForIndex` |
| Balanced workloads | `SetGlobalSpanCostCoefficient` |

For final driver-facing output — polyline geometry, turn-by-turn instructions,
toll estimates — feed each solved trip's ordered stops into `CalculateRoutes`.
That is one call per trip, and only for trips you actually dispatch.

## Recommended AWS architecture

```
EventBridge (schedule)  or  API Gateway (on demand)
        │
        ▼
Step Functions ── orchestrates and makes retries/timeouts explicit
        │
        ├─ 1. Load orders ................ DynamoDB
        ├─ 2. Geocode addresses .......... Amazon Location Places (cache the results)
        ├─ 3. Build cost matrix .......... Amazon Location CalculateRouteMatrix
        │       └─ cache in S3 / DynamoDB, keyed by stop set + departure hour
        ├─ 4. Solve the VRP .............. OR-Tools on Lambda (small) or Fargate/Batch (large)
        ├─ 5. Materialize trips .......... Amazon Location CalculateRoutes, per dispatched trip
        └─ 6. Publish plan ............... DynamoDB + SNS/AppSync to driver apps
                                          Amazon Location Trackers + Geofences for execution
```

Sizing guidance for step 4: Lambda is fine up to roughly a hundred stops with a
few seconds of search. Beyond that, Fargate or AWS Batch, both because the search
budget wants to be tens of seconds and because Lambda's 15-minute ceiling and
memory limits become the binding constraint rather than the problem itself.

Two things that matter more than they look:

**Cache the matrix.** It is the dominant API cost and it is highly reusable —
the same stop set at the same departure hour yields the same matrix. This is
implemented in `common/matrix_cache.py` and provisioned by `template.yaml`, keyed
on the stop set, travel mode, routing preference, and departure hour. Bucketing
to the hour matters: keying on the exact timestamp makes every request a miss.

**Keep `RoutingBoundary` bounded.** `Unbounded: true` is accepted but carries a
much smaller maximum matrix size. This sample uses `AutoCircle`, which lets the
service fit a boundary around the supplied points so no stop can fall outside it.

If you would rather not own a solver, the same Location matrix feeds commercial
routing engines available through AWS Marketplace. The architectural split is
identical; only step 4 changes hands.

## Running it

```bash
uv sync

uv run run_comparison.py     # offline simulation, no AWS calls, no spend
uv run scaling_demo.py       # the cost curve, offline
uv run run_comparison.py --live --profile <profile>   # real API calls
```

Useful flags: `--max-trip-minutes`, `--service-minutes`, `--max-vehicles`,
`--travel-mode {Car,Pedestrian,Scooter,Truck}`, `--skip-exact`.

Try `--max-trip-minutes 90` to force three trips, or `--max-trip-minutes 200` to
watch the constraint stop binding and all three approaches collapse to a single
trip.

**Offline mode is a simulation.** With no `--live` flag, travel times come from a
local great-circle approximation with a detour factor, not from Amazon Location.
It exists so the sample runs without credentials and without spend, and so the
two options can be compared deterministically. It knows nothing about roads,
bridges, ferries, or traffic — never quote its numbers as drive times. Run
`--live` for anything real.

## Deploying the supporting resources

Optional — the sample runs without them — but they are what you would keep.

```bash
aws cloudformation deploy \
  --template-file template.yaml \
  --stack-name location-service-vrp \
  --capabilities CAPABILITY_IAM

# Attach the output policy to the role you run as, then enable the cache:
aws cloudformation describe-stacks --stack-name location-service-vrp \
  --query 'Stacks[0].Outputs' --output table

export VRP_MATRIX_CACHE_BUCKET=<MatrixCacheBucket output>
```

`template.yaml` creates two things:

- **`RoutingPolicy`** — a managed policy granting read-only
  `geo-routes:CalculateRouteMatrix`, `OptimizeWaypoints`, and `CalculateRoutes`,
  which you attach to a role you already assume. No IAM user, no access key.
- **`MatrixCacheBucket`** — an encrypted, versioned, fully private S3 bucket with
  a lifecycle expiry, read through by `common/matrix_cache.py`.

With `VRP_MATRIX_CACHE_BUCKET` set, a repeated `--live` run of the same stop set
in the same departure hour costs **zero** matrix requests, and the run reports
`served from cache` instead of a call count. Unset, the cache is inert. Offline
runs skip it deliberately, since caching a free local approximation would only
obscure the call counts the sample exists to measure.

IAM permissions needed for `--live`: `geo-routes:CalculateRouteMatrix`,
`geo-routes:OptimizeWaypoints`. Both are read-only, and both are in the managed
policy above.

The `--live` request bodies have been validated against the real `geo-routes`
service model — full botocore parameter validation and serialization against
`routes.geo.<region>.amazonaws.com/v2/route-matrix` and `/v2/optimize-waypoints`
— but no live call has been made from this sample, so the numbers above are all
from offline mode. Expect real drive times to differ and the *shape* of the
answer (two trips, west/east clustering) to hold.

## Implementation notes worth knowing

Things in this sample that cost time to discover:

- **Positions are `[longitude, latitude]`** everywhere in Routes V2 — GeoJSON
  order, the reverse of how coordinates are usually spoken. Reversing them
  produces `NoMatch` errors rather than obviously wrong routes.
- **`Waypoints[].Before` holds integer indices** into the `Waypoints` array, not
  waypoint ID strings. The prose documentation does not make this obvious; the
  service model does.
- **`OriginOptions` only accepts `Id`.** Unlike `DestinationOptions`, it has no
  `ServiceDuration` or `AccessHours`. Depot dwell time has to be modelled
  elsewhere.
- **Give the origin and the return-to-depot destination different `Id` values.**
  They both appear in `Connections` as `From`/`To`, so reusing one ID makes the
  returned connection graph ambiguous. This sample uses `DEPOT` and `DEPOT_END`.
- **Check `ImpedingWaypoints` on every response.** When constraints cannot be
  satisfied, the offending stops come back there with `FailedConstraints`
  attached, and the call still succeeds. Ignoring it means silently planning
  around stops that were never served.
- **Check `ErrorCount` on matrix responses.** Failed cells are still present in
  `RouteMatrix`, with an `Error` field, and a `0` duration in an unchecked cell
  will quietly corrupt a solve.
- **Durations are seconds, distances are meters.** Truck weights are kilograms;
  truck dimensions are centimeters.

Verify current matrix cell quotas and pricing for your region against the Amazon
Location Service quotas and pricing pages before sizing on them — the cell limit
assumed in `scaling_demo.py` is a placeholder constant, not a guarantee.

## Layout

```
common/
  locations.py     the depot and five delivery points
  config.py        constraints and routing options in one place
  als_client.py    metered geo-routes wrapper + offline simulation
  matrix_cache.py  optional read-through S3 cache for matrices
  model.py         Trip / Solution types shared by both options
option1_native_api/solve_native.py             ALS only: exact and sweep
option2_matrix_solver/solve_matrix_ortools.py  matrix + OR-Tools
run_comparison.py    runs all three, prints the side-by-side
scaling_demo.py      cost and feasibility as stop count grows
template.yaml        IAM managed policy + matrix cache bucket
diagram.yaml         architecture diagram source
```
