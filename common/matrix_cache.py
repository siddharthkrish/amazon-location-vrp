"""Optional S3 cache for CalculateRouteMatrix responses.

The matrix is the dominant API cost in this architecture and it is highly
reusable: the same stop set, at the same departure hour, on the same travel mode
yields the same matrix. Caching it turns a repeated daily plan into one billable
matrix request instead of one per run.

Enabled by setting the bucket name in the environment, which `template.yaml`
outputs:

    export VRP_MATRIX_CACHE_BUCKET=<MatrixCacheBucket output>

With the variable unset, the cache is inert and everything still works.
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Sequence

CACHE_BUCKET_ENV = "VRP_MATRIX_CACHE_BUCKET"
CACHE_PREFIX_ENV = "VRP_MATRIX_CACHE_PREFIX"


def cache_key(
    origins: list[Sequence[float]],
    destinations: list[Sequence[float]],
    travel_mode: str,
    optimize_for: str,
    departure_time: str,
    use_traffic: bool,
) -> str:
    """Stable digest of everything that changes the matrix.

    Departure time is bucketed to the hour: traffic models do not differ
    meaningfully minute to minute, and keying on the exact timestamp would make
    every request a cache miss.
    """
    payload = {
        "origins": [list(p) for p in origins],
        "destinations": [list(p) for p in destinations],
        "travel_mode": travel_mode,
        "optimize_for": optimize_for,
        "departure_hour": departure_time[:13],  # YYYY-MM-DDTHH
        "traffic": use_traffic,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return f"{len(origins)}x{len(destinations)}/{digest}.json"


class S3MatrixCache:
    """Read-through cache for matrix responses. Inert unless a bucket is configured."""

    def __init__(self, bucket: str | None = None, prefix: str | None = None):
        self.bucket = bucket or os.environ.get(CACHE_BUCKET_ENV)
        self.prefix = (prefix or os.environ.get(CACHE_PREFIX_ENV) or "matrices").strip("/")
        self._s3 = None

    @property
    def enabled(self) -> bool:
        return bool(self.bucket)

    def _client(self):
        if self._s3 is None:
            import boto3

            self._s3 = boto3.client("s3")
        return self._s3

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}"

    def get(self, key: str) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        from botocore.exceptions import ClientError

        try:
            obj = self._client().get_object(Bucket=self.bucket, Key=self._key(key))
        except ClientError as exc:
            # A miss is the normal path on first run; anything else is worth seeing.
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404", "AccessDenied"):
                return None
            raise
        return json.loads(obj["Body"].read())

    def put(self, key: str, response: dict[str, Any]) -> None:
        if not self.enabled:
            return
        # Strip the pricing bucket: it describes the billing of the call that
        # produced this entry, not of the cached data.
        payload = {k: v for k, v in response.items() if k != "PricingBucket"}
        self._client().put_object(
            Bucket=self.bucket,
            Key=self._key(key),
            Body=json.dumps(payload, separators=(",", ":")).encode(),
            ContentType="application/json",
        )
