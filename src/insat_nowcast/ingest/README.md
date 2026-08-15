# M1 — Data Ingestion

Acquires INSAT products into a local raw store, validates them, and keeps a catalog of
what we hold and what is missing.

**Status: complete and tested.** 107 tests pass. The local provider works today; the HTTP
provider needs one config value that must be confirmed from a registered MOSDAC account
(see [Wiring up the HTTP provider](#wiring-up-the-http-provider)).

---

## Why this module is more than "download some files"

Three things here exist to protect everything downstream:

1. **Nothing invalid enters the raw store.** Files are staged to a temporary path,
   validated, and only then renamed into place. A truncated download or an HTML login page
   saved as `.h5` never reaches the training set.
2. **We know what is missing.** M1 computes the expected slot grid from the declared
   cadence and reports the holes. If M2 built a training sequence across a gap without
   knowing, the model would learn a 60-minute jump as if it were 30 — a data bug that
   produces a plausible-looking, wrong model.
3. **Every file is checksummed.** We can prove later exactly which bytes a model was
   trained on, and detect bit rot or accidental edits.

---

## Quick start

```bash
pip install -e .
```

```bash
cp config/settings.example.yaml config/settings.yaml
```

No MOSDAC access yet? Generate synthetic frames to exercise the pipeline:

```bash
python scripts/make_synthetic_frames.py --out data/incoming --start 2023-07-01 --hours 6 --skip 4 5 6
```

Then ingest them:

```bash
python -m insat_nowcast.ingest.cli backfill --start 2023-07-01 --end 2023-07-01T05:30
```

> Synthetic frames are **not** satellite data. They exist only to test the pipeline.
> Never train a model or report a result on them.

---

## Commands

| Command | What it does |
|---|---|
| `status` | What we hold, per stream, with completeness and recent runs |
| `plan` | Dry run — what a backfill *would* request. Costs nothing |
| `discover` | Ingest everything the local provider can see |
| `backfill` | Ingest every expected frame in a time range |
| `latest` | Ingest recent frames — the mode M13 will call on a schedule |
| `gaps` | Missing slots, grouped into contiguous gaps |
| `verify` | Cross-check catalog against disk. `--deep` re-hashes every file |
| `reindex` | Rebuild the catalog from files on disk |

```bash
python -m insat_nowcast.ingest.cli status
python -m insat_nowcast.ingest.cli gaps --start 2023-07-01 --end 2023-07-31
python -m insat_nowcast.ingest.cli verify --deep
```

**All times are UTC.** INSAT filenames carry GMT acquisition times. Passing local Indian
times would shift every frame by 5h30m.

---

## Getting real data from MOSDAC

MOSDAC requires a registered login. Per their own documentation there are two user
categories: NRT users get real-time data; general users get Level-2 and above in near real
time but **Level-1 with about a 3-day latency**.

The workflow that works today:

1. Register at `mosdac.gov.in` and order the data you need through their portal.
2. Let it download to a folder, e.g. `data/incoming`.
3. Point `local_source_dir` at that folder.
4. Run `discover` or `backfill`.

The local provider searches subdirectories, ignores unrelated files, and resolves
duplicates by preferring the larger file (a truncated duplicate is likelier than a
genuinely reprocessed one).

### Wiring up the HTTP provider

`http.url_template` in the example config is **deliberately blank**. We did not hard-code a
MOSDAC endpoint, because the download URL depends on the account tier and we have not
verified one. Shipping a plausible-looking URL we had not tested would give us code that
looks finished and fails on demo day.

Once someone confirms the real URL from their registered account:

```yaml
provider: http
http:
  url_template: "https://<host>/<path>/{year}/{month}/{day}/{filename}"
```

Placeholders: `{filename} {satellite} {sensor} {level} {qualifier} {date} {time} {year}
{month} {day} {hour} {minute} {doy}`

Then set credentials **in the environment, never in the config file**:

```bash
export MOSDAC_USERNAME=your_username
export MOSDAC_PASSWORD=your_password
```

`config/settings.yaml` and `data/` are gitignored.

---

## Configuration

The parts that matter:

| Key | Meaning |
|---|---|
| `raw_store` | Where validated products live. Append-only in normal use |
| `catalog_path` | SQLite catalog |
| `provider` | `local` or `http` |
| `products[]` | Streams to ingest: satellite, sensor, level, qualifier, cadence |
| `validate_contents` | Open each file and check structure. **Leave this on** |
| `strict_satellite_ids` | Reject `3R`/`3S`, whose ids are observed rather than in the 2014 spec |
| `max_backfill_days` | Guard against a runaway request |

Cadences in the example config are the nominal ones from the research brief §4.3:
INSAT-3D Imager at 30 min (HH:00, HH:30), 3D+3DR staggered at ~15 min, 3D Sounder ~3
hourly, 3DR Sounder ~hourly.

---

## What the validator checks

In order, cheapest first:

1. File size above a plausible floor
2. HDF5 signature (catches HTML error pages — the classic expired-session symptom)
3. HDF5 opens and the required root attributes are present
4. The datasets this project needs actually exist
5. **The acquisition time inside the file matches the filename**

Check 5 is fatal, not a warning. A time mismatch mislabels every sequence M2 builds from
that frame.

A file that fails is **quarantined**: recorded in the catalog with the reason, never
written into the raw store.

---

## What this module exposes to later modules

```python
from insat_nowcast.ingest import Catalog, Config, FrameStatus

config = Config.load("config/settings.yaml")
with Catalog(config.catalog_path) as catalog:
    frames = catalog.query(product_key="3DIMG_L1B_STD", status=FrameStatus.PRESENT)
```

Useful for M2/M3:

- `catalog.query(...)` — frames by stream, status and time range
- `catalog.coverage(key)` — completeness summary
- `schedule.find_gaps(...)` — holes, grouped
- `schedule.longest_run_available(...)` — the longest unbroken stretch, i.e. where
  training sequences can safely be cut
- `store.path_for(product)` — where a frame lives on disk

Because validation happens before storage, **the presence of a file in the raw store is a
guarantee** that it passed. Downstream modules do not need to re-check.

---

## Layout

```
src/insat_nowcast/ingest/
  spec.py        ISRO format-document constants, with SPEC vs OBSERVED marked
  naming.py      SSNNN_DDMMMYYYY_HHmm_LOP_XXX.h5 parse and build
  config.py      YAML config; credentials only from env vars
  schedule.py    expected slots, gap detection, longest unbroken run
  storage.py     atomic writes, checksums, partitioned raw store
  validate.py    HDF5 structural validation
  catalog.py     SQLite record of present / missing / failed / quarantined
  retry.py       exponential backoff with jitter
  ingest.py      orchestrator
  cli.py         command line
  providers/
    base.py      provider interface
    local.py     manual MOSDAC download folder  (works today)
    http.py      authenticated HTTP  (needs url_template)
```

---

## Source

Format constants come from the **INSAT-3D Data Products Format Document**, Version 1.1,
February 2014, Doc. No. SAC/IMDPS/SIPA/DPSG/MSDPD/TN-01/FEB 2014, Space Applications
Centre, ISRO — classified "Unrestricted / Open Circulation" in the document itself.
`spec.py` marks which values come from that document (**SPEC**) and which are conventions
observed in distributed files but not stated there (**OBSERVED**, e.g. the `3R` and `3S`
satellite ids, since the 2014 document predates INSAT-3DR and 3DS).

If a judge asks where a value came from, we can answer precisely.

---

## Tests

```bash
python -m pytest tests -q
```

107 tests covering filename parsing against the spec example, slot scheduling and gap
grouping, atomic storage and checksum behaviour, all five validator failure modes, retry
and backoff, and the full ingest pipeline end to end.
