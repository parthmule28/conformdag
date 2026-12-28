# Performance

`mise run benchmark:performance` measures the main work of ConformDAG on a repository that it generates from the synthetic
cases. It takes about two minutes. No test and no gate reads the result, because it depends on the machine.

To change the sizes, or to run some of the scenarios:

```bash
mise run benchmark:performance -- --files 1000 --scans 200 --only history
```

## Result

Measured on 2026-12-28 with Python 3.12.16, Linux and an Intel Core i5-12450H, on a laptop with little other work. A file has
10 synthetic cases and 30 to 60 lines. Such a file has more findings than a normal DAG file: 240 of them give 10,000. Each
time is the median of 5 runs; the large repository had 1 run.

| Scenario | Time (s) | Peak memory (MiB) |
| --- | --- | --- |
| Scan, 240 files | 2.3 | 134 |
| The same with a warm parse cache | 1.6 | 136 |
| The same with a Ruff policy | 4.5 | 201 |
| Scan, 2,000 files | 20 | 621 |
| Fix without `--apply`, 60 files | 1.5 | 88 |
| Platform scan with a warm parse cache, 240 files | 3.0 | 192 |
| Scan history page, 50 stored scans | 0.22 | 514 |
| Repository trends, 50 stored scans | 0.20 | 511 |
| Dashboard overview, 50 stored scans | 0.38 | 512 |

- Two runs of the same scenario can differ by a third, so a small difference between two results means nothing.
- The platform scenarios use SQLite and call the runner in the same process. A real scan also starts a process.
- Peak memory includes the preparation. For the last three rows that is the work that fills the database.

## What was slow

- **Dashboard queries** loaded the complete stored report of every scan they covered. With 50 reports of small files, the
  overview took 1.1 s, or 1.7 s on PostgreSQL. It now reads the one value it needs in the database and takes 0.1 s.
- **Redaction** split every word of a finding to see whether it names a credential, which was half of the time of a scan.
  It now skips a word that contains no part of such a name. A scan with a Ruff policy went from 7.6 s to 4.0 s.

## What is left

- The time and the memory of a scan grow in proportion to the files and findings.
- Trends and the overview still load every finding of the scans in their period. Counting them in the database would be
  the next step if a dashboard with many large scans gets slow.
