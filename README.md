# Multi-trip vehicle routing with Amazon Location Service

A script you run on your own machine to answer one question in front of a
customer: can Amazon Location Service natively split a day's deliveries into
several trips, each under a **maximum travel time**?

There is nothing to deploy. `demo.py` walks the answer in six steps, prints what
the service does and does not return at each one, and implements both candidate
approaches side by side so the tradeoff is measurable rather than asserted.

```bash
uv sync

uv run demo.py           # the whole demo, offline, no AWS calls, no spend
uv run demo.py --pause   # same, pausing between steps so you can talk over it
uv run demo.py --scaling # just the cost curve as the stop count grows
```

![Architecture Diagram](architecture.png)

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

One point of genuine confusion worth clearing up on a call: the `Clustering`
parameter does **not** create multiple trips. It groups nearby waypoints so they
get visited consecutively *within the single returned route*, reported as a
`ClusterIndex` per waypoint. It is a route-shaping hint, not fleet assignment.

So the capability question resolves as: Amazon Location Service is an excellent
**routing engine** and is not a **fleet optimizer**. There is no managed AWS
service that solves capacitated VRP end to end; the documented pattern is to pair
Location's matrix API with a solver, which is Option 2 below.

## What the demo shows

Scenario: depot in Seattle SODO, five stops (Ballard, Bellevue, Kirkland,
Renton, West Seattle), 15 minutes of service time per stop, **2-hour cap per
trip**.

Step 2 hands all five stops to `OptimizeWaypoints` and shows what comes back:
one trip, **2h53m**, 53 minutes over the cap, with no parameter available to fix
it. That is the crux of the conversation.

Steps 3 and 4 make the clustering decision two different ways, and step 5 puts
them side by side. All three find a two-trip plan; they do not all find the same
one.

|  | Option 1 | Option 2 |
|---|---|---|
| Routing data | `OptimizeWaypoints` | `CalculateRouteMatrix` |
| Clustering + sequencing decisions | your own code, calling the API as an oracle | OR-Tools, locally |
| API calls at 5 stops | 31 (exact) / 7 (heuristic) | 1 matrix request |
| API calls at 200 stops | 1.6 × 10⁶⁰ (exact) / at least 201 (heuristic) | 4 matrix requests |
| Optimality | provable, but only at toy sizes | at or near optimal at real sizes |
| Extra constraints (capacity, time windows, shifts) | not expressible | expressible |

```
approach                                     trips     total   longest  calls
-----------------------------------------------------------------------------
Option 1 (ALS only) -- exact                     2     3h04m     1h52m     31
Option 1 (ALS only) -- sweep heuristic           2     3h17m     1h56m      7
Option 2 (CalculateRouteMatrix + OR-Tools)       2     3h04m     1h52m      3

Trip 1: DEPOT -> A -> E -> DEPOT        [1h11m = 41m driving + 30m on site]
Trip 2: DEPOT -> B -> C -> D -> DEPOT   [1h52m = 1h07m driving + 45m on site]
```

Three things to take from this:

1. **OR-Tools matched the proven optimum using one matrix request instead of
   31 calls.** The
   exact Option 1 result is a genuine optimum — every subset priced by the
   service, then partitioned exactly — so this is a real cross-check, not two
   heuristics agreeing with each other.
2. **The cheap ALS-only heuristic was 13 minutes worse per day** and pushed its
   longest trip to 1h56m, four minutes from breaching. That is the cost of doing
   clustering without a solver.
3. **The sequences agree.** Option 2 re-runs each of its trips through
   `OptimizeWaypoints`, and the service returns the same order at the same
   duration. The matrix carries enough information to sequence correctly. (Those
   are the only extra calls in Option 2's count of 3, and they are a cross-check,
   not a requirement.)

Step 6 is the scaling behaviour, which is the part that should drive the
decision:

```
 stops    opt1 exact calls    opt1 sweep min  opt2 calls  opt2 solve  trips   longest
-------------------------------------------------------------------------------------
     5                  31               >=6           1       2.00s      2     1h56m
    10               1,023              >=11           1       2.00s      4     1h57m
    25            3.36e+07              >=26           1       2.00s      9     1h58m
    50            1.13e+15              >=51           1       2.00s     17     1h59m
   100            1.27e+30             >=101           1       5.01s     33     1h59m
   200            1.61e+60             >=201           4       5.04s     61     1h59m
```

200 stops, 61 trips, every one inside the 2-hour cap, from **four tiled matrix
requests and five seconds of local compute**. The exact ALS-only approach is
already unusable at 25 stops (33 million billable calls for a single day's
plan).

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

**Amazon Location Service answers the road question.**
`CalculateRouteMatrix` returns traffic-aware, travel-mode-aware driving times
and distances for every pair of points. The sample uses one request through 150
points and tiles both matrix axes above that limit. This is the part you cannot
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
That is one call per trip, and only for trips you actually dispatch. The demo
does not call it.

## Running it

```bash
uv sync

uv run demo.py                                # offline simulation
uv run demo.py --pause                        # step through it for an audience
uv run demo.py --scaling                      # just the cost curve
uv run demo.py --live --profile <profile>     # real Amazon Location calls
```

Flags worth reaching for mid-conversation: `--max-trip-minutes`,
`--service-minutes`, `--max-vehicles`, `--travel-mode
{Car,Pedestrian,Scooter,Truck}`, `--skip-exact`.

Try `--max-trip-minutes 90` to force three trips, or `--max-trip-minutes 200` to
watch the constraint stop binding and all three approaches collapse to a single
trip. That second one is a good way to show the cap is real and not hardcoded.

The individual solvers also run standalone if you want to show one in isolation:

```bash
uv run option1_native_api/solve_native.py
uv run option2_matrix_solver/solve_matrix_ortools.py
```

### Offline mode is a simulation

With no `--live` flag, travel times come from a local great-circle
approximation with a detour factor, not from Amazon Location. It exists so the
demo runs on a plane, without credentials and without spend, and so the two
options can be compared deterministically. It knows nothing about roads,
bridges, ferries, or traffic — never quote its numbers as drive times.

### Running `--live`

`--live` makes real, billable calls. Nothing is created and nothing is written:
the only permissions needed are read-only Routes V2 actions, which you can add
to a role you already assume. There is no CloudFormation template in this sample
because there is nothing to provision.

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

Routes V2 is resource-independent — there is no route calculator resource to
scope to, so these actions take `*`. Authenticate with short-lived credentials
(AWS SSO, an assumed role, `aws sts`); the sample uses whatever the environment
or `--profile` gives it.

#### Set up the environment step by step

The following example uses an AWS IAM Identity Center (SSO) profile so no
long-lived access keys are stored on your machine. It assumes the selected
permission set or role has the policy above.

1. From this sample directory, install the Python dependencies:

   ```bash
   cd samples/location-service-vrp
   uv sync
   ```

2. Create an SSO profile if you do not already have one:

   ```bash
   aws configure sso --profile location-vrp
   ```

   Follow the prompts to select the SSO start URL, SSO region, AWS account,
   role, and a default AWS region. You only need to do this once.

3. Sign in and export the profile and service region for this shell:

   ```bash
   aws sso login --profile location-vrp
   export AWS_PROFILE=location-vrp
   export AWS_REGION=us-east-1
   ```

4. Confirm that the shell resolves the expected AWS identity:

   ```bash
   aws sts get-caller-identity
   ```

5. Run the live demo. Pass the region explicitly because the demo's CLI has its
   own `us-east-1` default rather than reading `AWS_REGION`:

   ```bash
   uv run demo.py \
     --live \
     --profile "$AWS_PROFILE" \
     --region "$AWS_REGION" \
     --skip-exact
   ```

   Start with `--skip-exact` to avoid the 2ⁿ−1 billable calls made by the exact
   Option 1 comparison. Remove it only when you intentionally want that
   comparison for this five-stop scenario.

6. If the SSO session expires, refresh it and run the demo again:

   ```bash
   aws sso login --profile "$AWS_PROFILE"
   ```

If your organization supplies temporary credentials instead of SSO, export all
three credential values plus the region in the current shell:

```bash
export AWS_ACCESS_KEY_ID="<temporary-access-key>"
export AWS_SECRET_ACCESS_KEY="<temporary-secret-key>"
export AWS_SESSION_TOKEN="<temporary-session-token>"
export AWS_REGION="us-east-1"

aws sts get-caller-identity
uv run demo.py --live --region "$AWS_REGION" --skip-exact
```

Do not commit credentials or put them in a `.env` file. The sample uses the
standard Boto3 credential chain, so credentials exported in the current shell
are discovered automatically when `--profile` is omitted.

Note on cost if you take this further: mind `--skip-exact` before running
`--live` at anything above a handful of stops. The exact strategy is 2ⁿ−1
billable calls by design, which is the whole point of showing it, and it is
easy to leave enabled by accident.

The `--live` request bodies have been validated against the real `geo-routes`
service model. Live matrix attempts also confirmed that the sum of
`RoutingBoundary.Geometry.AutoCircle.Margin` and `MaxRadius` cannot exceed
200 km; the client defaults to a 10 km margin plus a 190 km maximum radius and
validates that invariant locally. The example totals above remain offline
simulation results. Expect real drive times, and potentially the resulting trip
clusters, to differ.

## If the customer wants to productionize this

Option 2 is the piece that moves to AWS; the split does not change. A plan run
becomes a Step Functions workflow: load orders from DynamoDB, geocode addresses
with Amazon Location Places (caching results), build the cost matrix with
`CalculateRouteMatrix`, solve with OR-Tools on Lambda or Fargate, materialize
dispatched trips with `CalculateRoutes`, then publish the plan and track
execution with Location Trackers and Geofences.

Three things worth flagging early:

**Cache the matrix.** It is the dominant API cost and it is highly reusable —
the same stop set at the same departure hour yields the same matrix. Key on stop
set, travel mode, routing preference, and departure *hour*; keying on the exact
timestamp makes every request a miss. This demo has no cache, deliberately,
because caching would hide the call counts it exists to measure.

**Size the solver, not the API.** Lambda is fine up to roughly a hundred stops
with a few seconds of search. Beyond that, Fargate or AWS Batch, both because
the search budget wants to be tens of seconds and because Lambda's 15-minute
ceiling and memory limits become the binding constraint rather than the problem
itself.

**Keep `RoutingBoundary` bounded.** `Unbounded: true` is accepted but carries a
much smaller maximum matrix size. This sample uses `AutoCircle`, which lets the
service fit a boundary around the supplied points so no stop can fall outside
it.

If they would rather not own a solver, the same Location matrix feeds commercial
routing engines available through AWS Marketplace. The architectural split is
identical; only the solver changes hands.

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

Verify current matrix quotas and pricing for your region against the Amazon
Location Service quotas and pricing pages before sizing on them. The sample
tiles at 150 origins by 150 destinations per request.

## Layout

```
demo.py            the demo: six steps, offline by default
common/
  locations.py     the depot and five delivery points
  config.py        constraints and routing options in one place
  als_client.py    metered geo-routes wrapper + offline simulation
  model.py         Trip / Solution types shared by both options
option1_native_api/solve_native.py             ALS only: exact and sweep
option2_matrix_solver/solve_matrix_ortools.py  matrix + OR-Tools
tests/test_vrp.py                              focused solver regressions
diagram.yaml       architecture diagram source
```

Run the tests with:

```bash
uv run python -m unittest discover -s tests -v
```
