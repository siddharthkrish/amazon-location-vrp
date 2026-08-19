# Multi-trip vehicle routing with Amazon Location Service

This proof of concept evaluates how to plan multiple depot-to-depot delivery
trips when every trip must stay within a maximum duration.

It compares two approaches:

1. **Amazon Location Service only** — use `OptimizeWaypoints` to evaluate
   candidate trips, while custom code assigns stops to trips.
2. **Amazon Location Service with OR-Tools** — use `CalculateRouteMatrix` for
   road-network travel times and OR-Tools for trip assignment and sequencing.

The second approach is the recommended architecture for realistic workloads. It
keeps road and traffic calculations in Amazon Location Service while using a
purpose-built optimization engine for fleet constraints.

![Architecture diagram](architecture.png)

## Executive summary

Amazon Location Service can optimize the order of stops for a single route, but
it does not natively split a set of stops across multiple trips based on a
maximum trip duration, vehicle count, or vehicle capacity.

The project demonstrates that separation of responsibilities:

| Responsibility | Component |
|---|---|
| Road-network travel times and distances | Amazon Location Service Routes |
| Assignment of stops to trips | OR-Tools |
| Stop sequence within each trip | OR-Tools, optionally checked with `OptimizeWaypoints` |
| Route geometry and driver instructions | `CalculateRoutes` in a production integration |

For the included five-stop Seattle scenario, the offline demonstration produces
a feasible two-trip plan under a two-hour limit. The matrix-based approach
matches the exhaustive benchmark while using substantially fewer routing
requests.

> **Important:** Offline results are illustrative. They use a deterministic
> geographic approximation rather than real roads, traffic, bridges, or
> ferries. Use `--live` to obtain Amazon Location Service results.

## What is included

The demonstration walks through six stages:

1. Define the depot, delivery stops, service time, and trip-duration limit.
2. Send all stops to `OptimizeWaypoints` and inspect the single returned trip.
3. Build multiple trips using Amazon Location Service and custom clustering.
4. Build multiple trips using a route matrix and OR-Tools.
5. Compare trip count, total duration, longest trip, and request count.
6. Show how the approaches scale as the number of stops increases.

The default scenario uses:

- One depot in Seattle SODO
- Five delivery locations
- 15 minutes of service time per stop
- A maximum duration of two hours per trip, including driving and service time
- Up to four vehicles

## Prerequisites

- Python 3.12 or later
- [`uv`](https://docs.astral.sh/uv/) for dependency and environment management
- For live mode only: AWS credentials with access to Amazon Location Service
  Routes V2

No AWS resources are required for offline mode, and nothing is deployed by the
default workflow.

## Quick start

Install the dependencies:

```bash
uv sync
```

Run the complete demonstration without making AWS calls:

```bash
uv run demo.py
```

Other useful commands:

```bash
uv run demo.py --pause     # pause between stages for a guided walkthrough
uv run demo.py --scaling   # show only the scaling comparison
uv run demo.py --help      # list all available options
```

Run the solvers separately:

```bash
uv run option1_native_api/solve_native.py
uv run option2_matrix_solver/solve_matrix_ortools.py
```

## Approaches compared

### Option 1: Amazon Location Service with custom trip assignment

`OptimizeWaypoints` sequences the stops in one candidate trip. Because the API
does not assign stops across vehicles, the application must decide which
candidate groups to evaluate.

Two implementations are included:

- **Exact:** evaluates every non-empty subset of stops, removes trips that exceed
  the duration limit, and uses dynamic programming to select the lowest-cost
  feasible partition. This provides a benchmark for small scenarios, but
  requires `2^n - 1` routing requests for `n` stops.
- **Sweep heuristic:** orders stops geographically and fills one trip at a time.
  This scales linearly in request count, but does not guarantee an optimal result.

The exact implementation is intended for comparison only. Do not use it in live
mode for more than a small number of stops.

### Option 2: Route matrix with OR-Tools

`CalculateRouteMatrix` supplies travel times and distances between every pair of
locations. OR-Tools then determines:

- How many trips to use
- Which stops belong to each trip
- The order of stops within each trip
- Whether every trip complies with the duration limit

The duration limit is represented as an OR-Tools time dimension:

```python
routing.AddDimension(
    transit_cb,
    0,
    cfg.max_trip_duration_s,
    True,
    "Time",
)
```

This model can be extended to support additional operating constraints:

| Requirement | OR-Tools model extension |
|---|---|
| Vehicle capacity | Add a capacity dimension with per-vehicle limits |
| Delivery time windows | Constrain time-dimension cumulative variables |
| Driver shift limits | Set a per-vehicle span upper bound |
| Multiple depots | Configure vehicle-specific start and end locations |
| Optional orders | Add disjunctions with drop penalties |
| Vehicle skills | Restrict the vehicles allowed for a stop |
| Workload balancing | Add a global span cost coefficient |

For dispatch, each solved trip can be passed to `CalculateRoutes` to obtain
route geometry, turn-by-turn instructions, and other route details. That call is
outside the scope of this demonstration.

## Example offline result

The default scenario produces the following comparison. Values are based on the
offline approximation and must not be interpreted as real drive times.

| Approach | Trips | Total duration | Longest trip | Simulated API calls |
|---|---:|---:|---:|---:|
| Exact Amazon Location approach | 2 | 3h04m | 1h52m | 31 |
| Sweep heuristic | 2 | 3h17m | 1h56m | 7 |
| Route matrix with OR-Tools | 2 | 3h04m | 1h52m | 3 |

The three requests shown for the matrix approach consist of one matrix request
and two optional `OptimizeWaypoints` cross-checks. The solve itself requires
only the matrix request.

## Configuration

The main command accepts the following scenario options:

```text
--max-trip-minutes MINUTES
--service-minutes MINUTES
--max-vehicles COUNT
--travel-mode {Car,Pedestrian,Scooter,Truck}
--skip-exact
```

For example:

```bash
uv run demo.py --max-trip-minutes 90
uv run demo.py --max-trip-minutes 200
uv run demo.py --max-vehicles 3 --service-minutes 20
```

Shared defaults, including departure time, traffic usage, optimization mode,
vehicle fixed cost, and solver time limit, are defined in `common/config.py`.

## Live AWS mode

Live mode makes real, billable requests to Amazon Location Service:

```bash
uv run demo.py --live --profile <aws-profile> --region <aws-region>
```

The code uses the standard AWS credential provider chain. Prefer short-lived
credentials supplied by AWS IAM Identity Center or an assumed role.

The minimum Routes V2 permissions used by the demonstration are:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "geo-routes:CalculateRouteMatrix",
        "geo-routes:OptimizeWaypoints"
      ],
      "Resource": "*"
    }
  ]
}
```

Add `geo-routes:CalculateRoutes` if the solution is extended to generate final
driver routes.

> **Cost control:** Use `--skip-exact` for live testing unless the scenario has
> only a few stops. The exact approach intentionally makes `2^n - 1` billable
> `OptimizeWaypoints` requests.

The included `template.yaml` is an optional CloudFormation template that creates
an IAM managed policy and a private S3 bucket intended for matrix caching. The
current demonstration does not read from or write to that cache automatically;
cache integration is a production extension.

## Scaling characteristics

The two approaches have fundamentally different request profiles:

| Stops | Exact approach | Sweep minimum | Matrix approach |
|---:|---:|---:|---:|
| 5 | 31 | 6 | 1 |
| 10 | 1,023 | 11 | 1 |
| 25 | 33,554,431 | 26 | 1 |
| 50 | 1.13 × 10¹⁵ | 51 | 1 |
| 100 | 1.27 × 10³⁰ | 101 | 1 |
| 200 | 1.61 × 10⁶⁰ | 201 | 4 |

The matrix implementation tiles requests at 150 points per origin and
destination axis. OR-Tools runs locally after the matrix has been assembled, so
its search duration is controlled independently through the solver time limit.

These figures describe the implementation's request behavior, not pricing.
Confirm current service quotas, regional availability, and pricing before
production sizing.

## Production considerations

A production implementation can retain the same architectural split:

1. Load orders and vehicle availability.
2. Geocode and validate delivery addresses.
3. Retrieve or calculate a travel-time matrix.
4. Solve the constrained vehicle-routing problem.
5. Generate route geometry for the selected trips.
6. Publish the plan to the dispatch or driver application.

Consider the following before production use:

- **Cache reusable matrices.** Include the stop set, travel mode, routing
  preference, departure-time bucket, and traffic setting in the cache key.
- **Validate all service responses.** Matrix responses can contain failed cells,
  and waypoint optimization can report stops that could not be included.
- **Choose compute based on problem size.** Small solves may fit a short-lived
  function; larger instances benefit from a container with an explicit search
  budget.
- **Test with representative operational data.** Offline mode is designed for
  repeatable comparison, not travel-time prediction.
- **Monitor cost and latency.** Matrix size, solve duration, and route-generation
  calls should be observable per planning run.

## Implementation notes

- Coordinates use `[longitude, latitude]` order.
- Durations are expressed in seconds and distances in meters.
- The origin and return destination should use distinct IDs when interpreting
  `OptimizeWaypoints` connections.
- `Waypoints[].Before` contains waypoint-array indices, not waypoint ID strings.
- `Clustering` in `OptimizeWaypoints` groups nearby stops within a single route;
  it does not create multiple vehicle trips.
- The client checks `ImpedingWaypoints` and matrix `ErrorCount` so failed stops
  or cells do not silently enter a plan.
- The matrix client uses a bounded `AutoCircle` routing boundary and validates
  its configured radius and margin locally.

## Repository structure

```text
demo.py                                      guided six-stage demonstration
common/                                      shared configuration, models, and AWS client
option1_native_api/solve_native.py           exact and sweep implementations
option2_matrix_solver/solve_matrix_ortools.py matrix and OR-Tools implementation
scaling_demo.py                              synthetic scaling scenario
tests/test_vrp.py                            solver and request-handling tests
template.yaml                                optional IAM policy and S3 cache resources
diagram.yaml                                 architecture diagram source
```

## Testing

Run the automated tests with:

```bash
uv run python -m unittest discover -s tests -v
```

All tests run in offline mode and do not make AWS requests.

## Scope and limitations

This repository is a technical proof of concept, not a production dispatch
system. It does not include a user interface, address ingestion, geocoding,
persistent plans, live vehicle tracking, driver applications, or production
monitoring. Those capabilities can be added around the recommended matrix and
solver architecture without changing the core separation of responsibilities.
