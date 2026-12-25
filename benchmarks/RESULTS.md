# Catalog performance results

Local verification on December 25, 2026 used Windows 11, Python 3.12.6,
and PostgreSQL and Redis on Docker Desktop. Each run used one API process
and uniform requests across 24 seeded products.

```powershell
python -m benchmarks.catalog --trials 3 --seconds 6 --users 20 --rps 50
```

The table shows medians across three six-second trials in each mode.

| Mode | Trials | RPS | p50 ms | p95 ms | p99 ms | Error % | Cache hits % | DB reads |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline | 3 | 52.19 | 60.00 | 160.00 | 160.00 | 0.00 | - | 280.00 |
| cold | 3 | 52.32 | 27.00 | 140.00 | 140.00 | 0.00 | 88.21 | 33.00 |
| warm | 3 | 52.36 | 27.00 | 140.00 | 140.00 | 0.00 | 100.00 | 0.00 |


Warm Redis removed the product-detail database reads during measured
requests. Median trial p95 moved from 160 ms to 140 ms at about 52 requests
per second. These short local trials measure the catalog endpoint under this
workload. The default command uses 25-second trials for further comparisons.
