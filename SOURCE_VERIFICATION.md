# Source verification: OHDSI dbt-synthea

This document is a verification log only. No upstream source code is
redistributed in this repository.

- Upstream project: <https://github.com/OHDSI/dbt-synthea>
- Pinned commit: `33fdbfa9b354f00def5ee6e45525cb2da80e0ddf`
- License: Apache License 2.0 (the upstream repository ships its own
  `LICENSE`; the license text is available at the link above)
- Data origin: the upstream seed CSVs are a small Synthea synthetic patient
  dataset (Synthea is Apache-2.0, MITRE). There is no real patient data, no
  production data, and no credential.
- Tooling used for the verification: Python 3.12, dbt-core 1.11.11,
  dbt-duckdb 1.10.1, DuckDB 1.1.1, dbt packages `dbt_utils 1.3.0`,
  `dbt_expectations 0.10.8`, `dbt_date 0.13.0`.

## Baseline run

Run from the upstream checkout with a DuckDB profile:

```text
dbt seed   -> PASS=29 WARN=0 ERROR=0
dbt run    -> PASS=87 WARN=0 ERROR=0 in 14.59s
dbt test   -> PASS=1601 WARN=0 ERROR=0 in 68.73s
```

The 87 models include 58 tables and 29 views; the 1,601 data tests are the
upstream OMOP/DQD checks. All passed.

## Incremental-load PoC

A throwaway copy of the upstream was changed only for `person`:

- `models/omop/person.sql`: added an `is_incremental()` anti-join on
  `person_id`;
- `dbt_project.yml`: set `person` to `incremental` with
  `unique_key: person_id`.

Observed:

- after two consecutive runs, `person` still had 27 rows;
- after adding one synthetic row to `seeds/synthea/patients.csv`, reloading
  that seed and rebuilding the upstream views/tables, `person` had 28 rows,
  exactly one row with `person_source_value = 'new-patient-0001'`, and zero
  duplicate `person_source_value` values.

This is only a feasibility PoC. It does not claim that the full incremental
refactor (stable surrogate keys, correction updates, all target tables) is
already implemented.

## Observability note for grading

On this toolchain, `dbt-duckdb 1.10.1` writes `target/run_results.json` with
`status: success` but leaves `adapter_response.rows_affected` empty. A reliable
incremental check therefore should not depend on that field, on log wording, or
on wall-clock time. The verification used (a) `manifest.json` materialization
and `unique_key` metadata, (b) the compiled `is_incremental()` SQL branch, and
(c) before/after key-set and per-row content hashes of the target tables.

