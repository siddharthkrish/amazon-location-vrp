# Review notes

Recorded 2026-08-17 for follow-up.

## Status

The code findings below were resolved on 2026-08-17:

1. `fetch_matrix` now tiles and reassembles matrices at 150 points per axis.
2. Both native solvers enforce `max_vehicles`.
3. The exact solver reuses its full-set request and makes 31 calls for five
   stops. Sweep scaling is explicitly labelled as a lower bound.
4. Solvers accept explicit deliveries and depot inputs; the demo no longer
   mutates shared module globals.
5. `tests/test_vrp.py` covers vehicle limits, request counts, matrix tiling,
   the route-boundary limit, and exactly-once delivery service.

The module docstring now says six steps.

## Live API failure

The live demo reached Option 2 and failed in `CalculateRouteMatrix`:

```text
ValidationException: 'RoutingBoundary.Geometry.AutoCircle.MaxRadius'
must not be greater than 200000
```

The service constrains `margin_m + max_radius_m` to `200_000`, rather than
constraining `max_radius_m` alone. `RoutesClient.calculate_route_matrix` now
defaults to a 10 km margin plus a 190 km maximum radius and validates the
combined limit locally.

Still pending: rerun the billable live demo and inspect the actual matrix and
`OptimizeWaypoints` response shapes and totals.

## Current verification

- The offline demo completes successfully through all six steps.
- All six focused regression tests pass.
- All sample Python modules pass `compileall`.
- The billable live rerun has not been performed after the fix.
