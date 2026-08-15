"""Command line interface for M1.

    python -m insat_nowcast.ingest.cli <command> [options]

Commands
--------
status      What we hold, per stream.
discover    Ingest everything the local provider can see (manual download folder).
backfill    Ingest every expected frame in a time range.
latest      Ingest recent frames - the mode M13 will call on a schedule.
gaps        Report missing slots, grouped into contiguous gaps.
verify      Cross-check the catalog against the raw store.
reindex     Rebuild the catalog from the files on disk.
plan        Show what a backfill *would* request, without fetching anything.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, timezone

from .catalog import Catalog
from .config import Config, ConfigError
from .ingest import IngestReport, Ingestor
from .schedule import expected_products

DEFAULT_CONFIG = "config/settings.yaml"


# ------------------------------------------------------------------ helpers

def _parse_moment(text: str, *, end_of_day: bool = False) -> datetime:
    """Parse a date or datetime as UTC. Accepts ``2023-07-01`` or ``2023-07-01T06:30``."""
    cleaned = text.strip().replace("/", "-")
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            moment = datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d" and end_of_day:
            moment = moment.replace(hour=23, minute=59)
        return moment.replace(tzinfo=timezone.utc)
    raise argparse.ArgumentTypeError(
        f"cannot parse {text!r}; use YYYY-MM-DD or YYYY-MM-DDTHH:MM (UTC)"
    )


def _human_bytes(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{value:.0f} B"
        value /= 1024
    return f"{value:.1f} TB"


def _setup_logging(verbose: bool, quiet: bool) -> None:
    level = logging.DEBUG if verbose else logging.WARNING if quiet else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s  %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )


def _load_config(path: str) -> Config:
    try:
        return Config.load(path)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def _print_report(report: IngestReport) -> None:
    print()
    print(f"  requested       {report.requested}")
    print(f"  acquired        {report.acquired}  ({_human_bytes(report.bytes_acquired)})")
    print(f"  already present {report.already_present}")
    print(f"  unavailable     {report.unavailable}")
    print(f"  failed          {report.failed}")
    print(f"  quarantined     {report.quarantined}")
    print(f"  elapsed         {report.duration_seconds:.1f} s")

    if report.warnings:
        print(f"\n  Warnings ({len(report.warnings)}):")
        for line in report.warnings[:15]:
            print(f"    - {line}")
        if len(report.warnings) > 15:
            print(f"    ... and {len(report.warnings) - 15} more")

    if report.errors:
        print(f"\n  Errors ({len(report.errors)}):")
        for line in report.errors[:15]:
            print(f"    - {line}")
        if len(report.errors) > 15:
            print(f"    ... and {len(report.errors) - 15} more")

    if report.unavailable and not report.errors:
        print(
            "\n  Note: unavailable slots are not errors. Archives have real gaps for "
            "\n  eclipse periods, maintenance and station outages."
        )
    print()


# ------------------------------------------------------------------ commands

def cmd_status(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    print(f"Raw store : {config.raw_store}")
    print(f"Catalog   : {config.catalog_path}")
    print(f"Provider  : {config.provider}")
    print()

    if not config.catalog_path.exists():
        print("No catalog yet. Run 'discover' or 'backfill' first.")
        return 0

    with Catalog(config.catalog_path) as catalog:
        keys = catalog.product_keys()
        if not keys:
            print("Catalog is empty.")
            return 0

        header = f"{'stream':<22}{'present':>9}{'missing':>9}{'failed':>8}{'quar':>7}{'complete':>10}  {'size':>10}"
        print(header)
        print("-" * len(header))
        for key in keys:
            row = catalog.coverage(key)
            print(
                f"{key:<22}"
                f"{row['present']:>9}"
                f"{row['missing']:>9}"
                f"{row['failed']:>8}"
                f"{row['quarantined']:>7}"
                f"{row['completeness'] * 100:>9.1f}%"
                f"  {_human_bytes(float(row['bytes'])):>10}"
            )
            if row["first"]:
                print(f"{'':<22}  {row['first']}  to  {row['last']}")

        runs = catalog.recent_runs(5)
        if runs:
            print("\nRecent runs:")
            for run in runs:
                ended = run["ended_at"] or "(running)"
                print(
                    f"  #{run['run_id']:<4} {run['mode']:<9} {run['provider']:<6} "
                    f"acquired={run['acquired']:<5} failed={run['failed']:<4} {ended}"
                )
    return 0


def cmd_discover(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    with Ingestor(config) as ingestor:
        report = ingestor.discover(overwrite_mismatch=args.overwrite_mismatch)
    print(f"\nDiscover complete - {report.summary()}")
    _print_report(report)
    return 0 if report.ok else 1


def cmd_backfill(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    with Ingestor(config) as ingestor:
        try:
            report = ingestor.backfill(
                args.start,
                args.end,
                overwrite_mismatch=args.overwrite_mismatch,
                stop_after_failures=args.stop_after_failures,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    print(f"\nBackfill complete - {report.summary()}")
    _print_report(report)
    return 0 if report.ok else 1


def cmd_latest(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    with Ingestor(config) as ingestor:
        report = ingestor.latest(lookback_hours=args.hours)
    print(f"\nLatest complete - {report.summary()}")
    _print_report(report)
    return 0 if report.ok else 1


def cmd_plan(args: argparse.Namespace) -> int:
    """Dry run: list what a backfill would request. Costs nothing, catches config errors."""
    config = _load_config(args.config)
    total = 0
    for stream in config.enabled_products:
        products = list(expected_products(stream, args.start, args.end))
        total += len(products)
        print(f"{stream.key:<22} {len(products):>6} slot(s)  cadence {stream.cadence_minutes} min")
        if args.show and products:
            for product in products[: args.show]:
                print(f"    {product.filename}")
            if len(products) > args.show:
                print(f"    ... and {len(products) - args.show} more")
    print(f"\nTotal: {total} frame(s) would be requested.")
    return 0


def cmd_gaps(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    with Ingestor(config) as ingestor:
        try:
            gaps_by_stream = ingestor.gaps(args.start, args.end)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    any_gaps = False
    for key, gaps in gaps_by_stream.items():
        if not gaps:
            print(f"{key}: complete over the requested range.")
            continue
        any_gaps = True
        missing = sum(gap.slot_count for gap in gaps)
        longest = max(gaps, key=lambda g: g.slot_count)
        print(f"\n{key}: {len(gaps)} gap(s), {missing} slot(s) missing")
        print(f"  longest: {longest}")
        for gap in gaps[: args.limit]:
            print(f"    {gap}")
        if len(gaps) > args.limit:
            print(f"    ... and {len(gaps) - args.limit} more gap(s)")

    if any_gaps:
        print(
            "\nGaps are normal in a satellite archive. What matters is that M2 and M3 "
            "\nknow about them and do not build training sequences across a hole."
        )
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    with Ingestor(config) as ingestor:
        checked, problems = ingestor.verify(deep=args.deep)
    print(f"Checked {checked} catalogued frame(s).")
    if not problems:
        print("No problems found.")
        return 0
    print(f"\n{len(problems)} problem(s):")
    for line in problems[:50]:
        print(f"  - {line}")
    if len(problems) > 50:
        print(f"  ... and {len(problems) - 50} more")
    return 1


def cmd_reindex(args: argparse.Namespace) -> int:
    config = _load_config(args.config)
    with Ingestor(config) as ingestor:
        if args.clear:
            ingestor.catalog.clear()
            print("Cleared existing catalog rows.")
        indexed = ingestor.reindex()
    print(f"Indexed {indexed} file(s) from {config.raw_store}.")
    return 0


# ------------------------------------------------------------------ parser

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="insat-ingest",
        description="M1 - INSAT data ingestion for the SIH1521 nowcasting system.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Times are UTC, because INSAT product filenames carry GMT acquisition times.\n"
            "Passing local Indian times here would shift every frame by 5h30m."
        ),
    )
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="config YAML path")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    parser.add_argument("-q", "--quiet", action="store_true", help="warnings and errors only")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="show what we hold")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("discover", help="ingest everything the local provider can see")
    p.add_argument("--overwrite-mismatch", action="store_true",
                   help="replace a stored file whose checksum differs")
    p.set_defaults(func=cmd_discover)

    p = sub.add_parser("backfill", help="ingest every expected frame in a time range")
    p.add_argument("--start", required=True, type=_parse_moment)
    p.add_argument("--end", required=True, type=lambda s: _parse_moment(s, end_of_day=True))
    p.add_argument("--overwrite-mismatch", action="store_true")
    p.add_argument("--stop-after-failures", type=int, default=None,
                   help="abort once this many frames have failed")
    p.set_defaults(func=cmd_backfill)

    p = sub.add_parser("latest", help="ingest recent frames")
    p.add_argument("--hours", type=float, default=6.0, help="lookback window (default 6)")
    p.set_defaults(func=cmd_latest)

    p = sub.add_parser("plan", help="dry run: show what backfill would request")
    p.add_argument("--start", required=True, type=_parse_moment)
    p.add_argument("--end", required=True, type=lambda s: _parse_moment(s, end_of_day=True))
    p.add_argument("--show", type=int, default=0, help="list this many filenames per stream")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("gaps", help="report missing slots")
    p.add_argument("--start", required=True, type=_parse_moment)
    p.add_argument("--end", required=True, type=lambda s: _parse_moment(s, end_of_day=True))
    p.add_argument("--limit", type=int, default=10, help="gaps listed per stream")
    p.set_defaults(func=cmd_gaps)

    p = sub.add_parser("verify", help="cross-check catalog against raw store")
    p.add_argument("--deep", action="store_true", help="re-hash every file (slow)")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("reindex", help="rebuild the catalog from files on disk")
    p.add_argument("--clear", action="store_true", help="drop existing rows first")
    p.set_defaults(func=cmd_reindex)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _setup_logging(args.verbose, args.quiet)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nInterrupted. Partial work is already committed to the catalog.", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
