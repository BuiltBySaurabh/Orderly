import argparse
import csv
import http.client
import json
import os
import platform
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from uuid import UUID, uuid4

from prometheus_client.parser import text_string_to_metric_families
from redis.exceptions import RedisError
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.cache import product_cache_key, redis_client
from app.config import CacheSettings
from app.db import get_engine
from app.models import Product

MODES = ("baseline", "cold", "warm")
PRODUCT_COUNT = 24


def request(port: int, path: str) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", path)
        with connection.getresponse() as response:
            return response.status, response.read()
    finally:
        connection.close()


@contextmanager
def local_api(results: Path, label: str, enabled: bool) -> Iterator[int]:
    with socket.socket() as selector:
        selector.bind(("127.0.0.1", 0))
        port = selector.getsockname()[1]

    env = {
        **os.environ,
        "CATALOG_CACHE_ENABLED": str(enabled).lower(),
        "CATALOG_CACHE_TTL_SECONDS": "60",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    log_path = results / f"{label}-api.log"
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
                "--no-access-log",
            ],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            for _ in range(80):
                if process.poll() is not None:
                    break
                try:
                    ready = request(port, "/health/ready")[0] == 200
                except OSError:
                    ready = False
                if ready:
                    yield port
                    return
                time.sleep(0.25)
            raise RuntimeError(
                f"The benchmark API did not become ready. See {log_path}."
            )
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def seed_products(prefix: str) -> list[UUID]:
    with Session(get_engine()) as session, session.begin():
        products = [
            Product(
                sku=f"{prefix}-{i:02d}",
                name=f"Benchmark product {i}",
                price_paise=19950,
            )
            for i in range(PRODUCT_COUNT)
        ]
        session.add_all(products)
        session.flush()
        return [product.id for product in products]


def counters(port: int) -> dict[str, int]:
    status, data = request(port, "/metrics")
    if status != 200:
        raise RuntimeError("Metrics could not be collected.")
    values = {}
    for family in text_string_to_metric_families(data.decode()):
        for sample in family.samples:
            if sample.name == "orderly_catalog_database_reads_total":
                values["database_reads"] = int(sample.value)
            elif sample.name == "orderly_catalog_cache_reads_total":
                values[sample.labels["outcome"]] = int(sample.value)
    return values


def run_trial(
    mode: str,
    trial: int,
    results: Path,
    product_ids: list[UUID],
    args: argparse.Namespace,
) -> dict[str, object]:
    label = f"{mode}-{trial}"
    target = results / label
    with local_api(results, label, mode != "baseline") as port:
        if mode in {"warm", "baseline"}:
            for product_id in product_ids:
                if request(port, f"/v1/products/{product_id}")[0] != 200:
                    raise RuntimeError("Product warm-up failed.")
        before = counters(port)

        env = {
            **os.environ,
            "ORDERLY_BENCH_PRODUCT_IDS": ",".join(map(str, product_ids)),
            "ORDERLY_BENCH_USER_RPS": str(args.rps / args.users),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        log_path = results / f"{label}-locust.log"
        with log_path.open("w", encoding="utf-8") as log:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "locust",
                    "-f",
                    str(Path(__file__).with_name("locustfile.py")),
                    "--headless",
                    "--only-summary",
                    "--host",
                    f"http://127.0.0.1:{port}",
                    "--users",
                    str(args.users),
                    "--spawn-rate",
                    str(args.users * 5),
                    "--run-time",
                    f"{args.seconds}s",
                    "--csv",
                    str(target),
                    "--stop-timeout",
                    "1",
                    "--exit-code-on-error",
                    "0",
                ],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=args.seconds + 35,
                check=False,
            )
        if result.returncode != 0:
            raise RuntimeError(f"Locust failed for {label}. See {log_path}.")
        after = counters(port)

    with (results / f"{label}_stats.csv").open(
        encoding="utf-8-sig", newline=""
    ) as handle:
        row = next(
            record
            for record in csv.DictReader(handle)
            if record["Name"] == "Aggregated"
        )
    requests = int(row["Request Count"])
    if not requests:
        raise RuntimeError(f"No requests were measured for {label}.")
    hits = after.get("hit", 0) - before.get("hit", 0)
    misses = after.get("miss", 0) - before.get("miss", 0)
    cache_errors = after.get("error", 0) - before.get("error", 0)
    lookups = hits + misses + cache_errors
    return {
        "mode": mode,
        "trial": trial,
        "requests": requests,
        "rps": float(row["Requests/s"]),
        "p50_ms": float(row["50%"]),
        "p95_ms": float(row["95%"]),
        "p99_ms": float(row["99%"]),
        "error_pct": 100 * int(row["Failure Count"]) / requests,
        "cache_hit_pct": 100 * hits / lookups if lookups else None,
        "database_reads": after.get("database_reads", 0)
        - before.get("database_reads", 0),
    }


def summarize(trials: list[dict[str, object]]) -> str:
    lines = [
        "| Mode | Trials | RPS | p50 ms | p95 ms | p99 ms | Error % | Cache hits % | DB reads |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode in MODES:
        group = [row for row in trials if row["mode"] == mode]
        cells = [mode, str(len(group))]
        for key in (
            "rps",
            "p50_ms",
            "p95_ms",
            "p99_ms",
            "error_pct",
            "cache_hit_pct",
            "database_reads",
        ):
            values = [row[key] for row in group if row[key] is not None]
            cells.append(f"{median(values):.2f}" if values else "-")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Compare Orderly catalog detail read latency."
    )
    parser.add_argument(
        "--trials", type=int, default=3, choices=range(1, 6), metavar="1-5"
    )
    parser.add_argument(
        "--seconds", type=int, default=25, choices=range(5, 46), metavar="5-45"
    )
    parser.add_argument(
        "--users", type=int, default=20, choices=range(1, 101), metavar="1-100"
    )
    parser.add_argument(
        "--rps", type=int, default=50, choices=range(1, 251), metavar="1-250"
    )
    args = parser.parse_args()

    suffix = uuid4().hex[:12]
    results = Path(".orderly-data/benchmarks") / (
        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + suffix
    )
    results.mkdir(parents=True)
    cache = redis_client(CacheSettings().catalog_cache_url)
    cache.ping()
    product_ids = seed_products(f"BENCH-{suffix}")
    keys = [product_cache_key(product_id) for product_id in product_ids]
    trials = []
    try:
        for trial in range(1, args.trials + 1):
            shift = (trial - 1) % len(MODES)
            for mode in MODES[shift:] + MODES[:shift]:
                cache.delete(*keys)
                print(f"Running {mode} trial {trial}/{args.trials}.", flush=True)
                trials.append(run_trial(mode, trial, results, product_ids, args))
        metadata = {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "logical_cpus": os.cpu_count(),
            "product_count": PRODUCT_COUNT,
            "access_distribution": "uniform across seeded public product details",
            "cache_ttl_seconds": 60,
            "settings": vars(args),
            "trials": trials,
        }
        (results / "summary.json").write_text(
            json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
        )
        summary = summarize(trials)
        (results / "summary.md").write_text(summary + "\n", encoding="utf-8")
        print(f"Trial medians\n\n{summary}\n\nResults saved to {results}.")
    finally:
        with suppress(RedisError):
            cache.delete(*keys)
        with Session(get_engine()) as session, session.begin():
            session.execute(delete(Product).where(Product.id.in_(product_ids)))


if __name__ == "__main__":
    main()
