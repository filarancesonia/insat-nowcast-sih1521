# INSAT Nowcast — Explainable AI for heavy rainfall prediction

**Smart India Hackathon · Problem Statement SIH1521 · ISRO · Space Technology · Software**

> Development of Explainable AI (XAI) based model for prediction of heavy / high impact
> rain events using satellite data.

A system that watches INSAT-3D / 3DR imagery, predicts where high-impact rain will fall in
the next few hours, explains *why* it thinks so, and says when it should not be trusted.

---

## Status

This is an in-progress hackathon project. Modules are built and reviewed one at a time.

| Module | Status |
|---|---|
| **M1 — Data Ingestion** | ✅ Complete, 107 tests passing |
| M2 — Preprocessing & grid harmonisation | Planned |
| M3 — Ground truth & label builder | Planned |
| M4 — Physical feature engineering | Planned |
| M5–M7 — Baselines, nowcasting model, training harness | Planned |
| M8–M11 — Explainability, quality checks, confidence & failure diagnosis | Planned |
| M12 — Verification engine | Planned |
| M13–M15 — Inference pipeline, API, web application | Planned |

**No model exists yet and no accuracy is claimed.** Any results will be reported per lead
time and per rainfall threshold against stated baselines, never as a single accuracy
percentage — heavy rain is rare enough that plain accuracy is meaningless.

---

## Quick start

```bash
pip install -e .
cp config/settings.example.yaml config/settings.yaml
```

Try the ingestion pipeline without MOSDAC access, using synthetic frames:

```bash
python scripts/make_synthetic_frames.py --out data/incoming --start 2023-07-01 --hours 6 --skip 4 5 6
python -m insat_nowcast.ingest.cli backfill --start 2023-07-01 --end 2023-07-01T05:30
python -m insat_nowcast.ingest.cli gaps --start 2023-07-01 --end 2023-07-01T05:30
```

> Synthetic frames are **not** satellite data. They exist only to exercise the pipeline.
> Never train a model or report a result on them.

Full M1 documentation: [`src/insat_nowcast/ingest/README.md`](src/insat_nowcast/ingest/README.md)

---

## Repository layout

```
src/insat_nowcast/ingest/   M1 — acquisition, validation, catalog, gap analysis
scripts/                    synthetic frame generator for testing
tests/                      107 tests
config/                     example configuration (real config is gitignored)
SIH1521_Research_Brief.pdf  background research, every figure sourced
SIH1521_Project_Plan.html   architecture and website plan
```

---

## Data

INSAT-3D / 3DR products come from [MOSDAC](https://www.mosdac.gov.in/) (Space Applications
Centre, ISRO), which requires a registered login. **No satellite data is committed to this
repository** — `data/` is gitignored, and MOSDAC data should not be redistributed.

Product format constants in `spec.py` come from the *INSAT-3D Data Products Format
Document*, Version 1.1, February 2014 (SAC/IMDPS/SIPA/DPSG/MSDPD/TN-01/FEB 2014, Space
Applications Centre, ISRO), which is classified "Unrestricted / Open Circulation" in the
document itself. Values are marked **SPEC** (stated in that document) or **OBSERVED**
(convention seen in distributed files but not stated there).

---

## Security

Credentials are read from environment variables only. Nothing sensitive is committed:
`config/settings.yaml`, `.env`, `data/` and all `*.h5` files are gitignored.

---

## Tests

```bash
python -m pytest tests -q
```

---

## Licence

Academic project for the Smart India Hackathon. Not affiliated with or endorsed by ISRO.
