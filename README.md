# emr-pipeline-refactor-slice

A synthetic, standard-library-only reference slice for an EMR data-pipeline
refactoring task. It is a capability sample, not the final Harbor task package.

The slice ingests three legacy formats that describe the same patients and
visits, then produces a deterministic canonical timeline:

- HL7 v2 ADT messages (`ADT^A01`, `A03`, `A04`, `A08`, `A11`, `A12`, `A13`)
  with PID, PV1 and OBX segments.
- FHIR R4 JSON Bundles with Patient, Encounter and Observation resources.
- CSV exports for patients, encounters and observations, including BOM,
  quoted commas, CRLF line endings and legacy date formats.

Implemented behaviour:

- stable HMAC-SHA256 IDs for patients, encounters and logical observations;
- field-level patient merging and newest-wins encounter/observation corrections;
- cross-source deduplication of observations on
  `(encounter, code, effective_time)`;
- HL7 correction/retraction (`OBX-11` `C`/`X`) and FHIR
  `amended`/`entered-in-error` handling;
- referential integrity checks with quarantine reason codes instead of a
  partial crash;
- optional `--deid` mode that removes names, MRNs, addresses, phones and
  e-mails, truncates birth dates to the year, and keeps the de-identified state
  safe to inspect;
- incremental checkpointed runs, byte-stable idempotent output, and a
  deterministic crash/resume test hook (`--fail-after N`, exit 75);
- a manifest with input hashes, output hashes, counts and quarantine reasons.

## Run

```bash
python -m emr_pipeline run \
  --input <input-dir> --out <out-dir> --state <state-dir> [--deid]
```

Inputs are scanned recursively for `.hl7`, `.json` and `.csv` files and sorted
by relative POSIX path. Outputs are `patients.jsonl`, `encounters.jsonl`,
`observations.jsonl`, `quarantine.jsonl` and `manifest.json`.

## Tests

```bash
python -m unittest discover -s tests -v
```

The eight tests cover cross-format merge, HL7 escaping and corrections, FHIR
references/retractions, CSV quirks, de-identification, incremental runs,
crash/resume, and a linear-time merge over 8,000 observations. The current run
finishes in about two seconds on a laptop-class container.

`harbor-offline-smoke/` is a separate minimal Harbor 0.31.0 task used to verify
the offline agent container and the oracle/empty-submission path. It is not
the EMR task. On the authoring host the oracle run scored 1.0 and the empty
`nop` run scored 0.0.

`SOURCE_VERIFICATION.md` records the upstream OHDSI dbt-synthea baseline
verification (29 seeds, 87 models, 1,601 tests) and the small incremental PoC.

## Source and licence

All code and test fixtures in this repository were written for this sample.
All patient records are generated synthetic data; there is no real patient,
clinical or production data, no credential, and no third-party code or asset.

- Code and documentation: MIT License (see `LICENSE`).
- Synthetic data and fixtures: CC0 1.0.
