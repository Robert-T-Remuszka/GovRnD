"""Download USA Spending transactions and convert each fiscal year to parquet.

One parquet per fiscal year lands in data/raw/, with a manifest shard recording
which vintage of the data it came from. This module only EXTRACTS -- no cleaning
happens here. See make_contracts.py for the collapse to contract level.

Data comes from the CUSTOM download endpoint
(POST /api/v2/bulk_download/awards/), which builds a file to order from the live
database. It returns only the columns in VARS rather than all 297, and the live
database no longer carries the duplicated DoD rows of usaspending-api #4855 --
verified 2026-12-15, every transaction key unique across all 19 years.

The sequence, batched because their queue builds several years in parallel:

    request_download (whole batch) -> wait_for_downloads -> then per year:
    download_archive -> extract_archive -> delete zip -> csvs_to_parquet
                     -> delete CSVs -> write_manifest

The two deletions live in run() rather than inside the functions because the order: 
the zip goes only after extraction has succeeded,
and the CSVs go only after the parquet is on disk. A deletion hidden inside
extract_archive() would be invisible to anyone reading the loop.
"""
import json
import os
import time
import zipfile
from datetime import datetime, timezone

import duckdb
import requests
from tqdm import tqdm

import config

API_BASE = "https://api.usaspending.gov/api/v2"

# The bulk archive starts at FY2007 -- FY2001 through FY2006 return no files at
# all, verified 2026-12-14 against Agriculture and Defense. Earlier years need a
# different source if the panel is ever extended back.
YEARS = range(2007, 2026)

VARS = {
    "contracts": [
        "contract_transaction_unique_key",
        "contract_award_unique_key",
        "modification_number",
        "transaction_number",
        "action_date",
        "period_of_performance_start_date",
        "period_of_performance_current_end_date",
        "federal_action_obligation",
        "product_or_service_code",
        "product_or_service_code_description",
        "naics_code",
        "awarding_agency_code",
        "awarding_agency_name",
        "recipient_name",
        "recipient_uei",
        "prime_award_transaction_place_of_performance_county_fips_code",
        "prime_award_transaction_place_of_performance_state_fips_code",
        # when USA Spending last revised the row. Do not remove it
        # without rebuilding every year, or new parquets will not append to the
        # existing ones.
        "last_modified_date",
    ],
}

# Columns duckdb must NOT type as numbers. Its type inference reads naics_code as
# BIGINT, and anything it treats as numeric loses its leading zero -- state FIPS
# "08" becomes "8" and Colorado drops out of the commuting-zone merge later.
CODE_COLS = [
    "prime_award_transaction_place_of_performance_county_fips_code",
    "prime_award_transaction_place_of_performance_state_fips_code",
    "awarding_agency_code",
    "naics_code",
    "product_or_service_code",
    "modification_number",
    "transaction_number",
]

# duckdb is internally multi-threaded and defaults to every core on the machine.
# We don't need that much compute, so cap it: inside a job take what the job was
# given (if on a server), otherwise a polite 8.
THREADS = int(os.environ.get("SLURM_CPUS_PER_TASK", 8))
MEMORY_LIMIT = "32GB"

# Award types the archives' "Contracts" files cover: definitive contracts and the
# indefinite-delivery vehicles. Without the IDV types the pull silently loses
# every CONT_IDV_* award.
AWARD_TYPES = ["A", "B", "C", "D",
               "IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C",
               "IDV_C", "IDV_D", "IDV_E"]

# Their queue admits several builds at once -- three submitted together all ran
# concurrently
BATCH_SIZE = 4
POLL_SECONDS = 60
MAX_WAIT_MINUTES = 180


def fiscal_year_range(year):
    """(start, end) dates of a federal fiscal year: Oct 1 of year-1 to Sep 30."""
    return f"{year - 1}-10-01", f"{year}-09-30"


def request_download(year, kind):
    """Ask the API to build one fiscal year's file. Returns the job, unfinished.

    Nothing is downloaded here: the response is a ticket. The build happens on
    their side, so submit the whole
    batch before waiting on any of it.
    """
    start, end = fiscal_year_range(year)
    payload = {
        "filters": {
            "prime_award_types": AWARD_TYPES,
            "date_type": "action_date",
            "date_range": {"start_date": start, "end_date": end},
        },
        "columns": VARS[kind],
        "file_format": "csv",
    }
    r = requests.post(f"{API_BASE}/bulk_download/awards/", json=payload, timeout=120)
    r.raise_for_status()
    d = r.json()
    return {
        "fiscal_year": year,
        "kind": kind,
        "status_url": d["status_url"],
        "file_url": d["file_url"],
        "file_name": d["file_name"],
        "date_range": [start, end],
        "requested_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def wait_for_downloads(jobs, poll_seconds=POLL_SECONDS,
                       max_wait_minutes=MAX_WAIT_MINUTES):
    """Poll a batch of jobs until every one has finished or failed.

    Returns {year: status_dict}. A job sits in "ready" for a few minutes before
    going "running", which is their admission queue, not a stall. `total_rows`
    stays 0 until the very end, so it is useless as a progress indicator.
    """
    pending = {j["fiscal_year"]: j for j in jobs}
    final = {}
    deadline = time.time() + max_wait_minutes * 60

    while pending and time.time() < deadline:
        for year, job in list(pending.items()):
            try:
                d = requests.get(job["status_url"], timeout=60).json()
            except requests.RequestException as e:
                print(f"  FY{year}: poll failed ({type(e).__name__}), will retry")
                continue
            status = d.get("status")
            if status in ("finished", "failed"):
                final[year] = d
                del pending[year]
                detail = ""
                if d.get("total_rows"):
                    detail = f", {d['total_rows']:,} rows"
                # Their failures carry a reason; without it the log says only
                # THAT a year failed, which is what happened to FY2017 on
                # 2026-12-14 and left us guessing.
                if status == "failed":
                    detail = f": {d.get('message') or 'no message given'}"
                print(f"  FY{year}: {status}{detail}")
            else:
                print(f"  FY{year}: {status} ({float(d.get('seconds_elapsed') or 0):.0f}s)")
        if pending:
            time.sleep(poll_seconds)

    for year in pending:
        final[year] = {"status": "timed_out"}
    return final


def download_archive(url, zip_path):
    """Stream one archive to disk, skipping the download if it is already there.

    Written to a ".part" file and renamed only on success. The server sends
    "accept-ranges: none", so a failed download CANNOT be resumed -- it starts
    over. Renaming at the end means a half-finished file can never be mistaken
    for a complete one.
    """
    if zip_path.exists():
        print(f"  {zip_path.name} already downloaded, skipping")
        return

    part_path = zip_path.with_suffix(".zip.part")
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        with open(part_path, "wb") as fh, tqdm(
            total=total, unit="B", unit_scale=True, desc=zip_path.name
        ) as bar:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                fh.write(chunk)
                bar.update(len(chunk))
    part_path.rename(zip_path)


def extract_archive(zip_path, dest):
    """Unzip every member into `dest` and return the paths written.

    These archives are split by size -- FY2015 is five CSVs of ~2 GB each -- so
    this always returns a list. 
    Previous copies of CSVs are cleared first: the conversion
    step reads dest/*.csv as a glob, which is only correct if the folder holds
    nothing but this year's parts. A run killed between extraction and the
    delete would otherwise leave files for the next year's glob to swallow

    zipfile verifies each member as it decompresses, so a corrupt archive raises
    rather than quietly writing a damaged CSV.
    """
    stale = list(dest.glob("*.csv"))
    for p in stale:
        p.unlink()
    if stale:
        print(f"  cleared {len(stale)} stale CSVs from a previous run")

    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            # Downloaded archive: do not trust member names to be plain files.
            if "/" in m.filename or m.filename.startswith("."):
                raise RuntimeError(f"unexpected member path in {zip_path.name}: {m.filename}")
        z.extractall(path=dest)

    return sorted(dest.glob("*.csv"))


def csvs_to_parquet(csv_glob, parquet_path, kind):
    """Convert every CSV matching `csv_glob` into one parquet. Returns row count.

    Written to .parquet.tmp and renamed, so a killed run cannot leave a
    truncated file that the skip-if-exists check would mistake for finished
    work. Only the columns in VARS are kept -- 17 of the file's 297 -- which is
    why the output is ~50x smaller than the CSV it came from.
    """
    tmp_path = parquet_path.with_suffix(".parquet.tmp")
    types = ", ".join(f"'{c}': 'VARCHAR'" for c in CODE_COLS)

    con = duckdb.connect()
    con.execute(f"SET threads={THREADS}")
    con.execute(f"SET memory_limit='{MEMORY_LIMIT}'")
    con.execute(f"SET temp_directory='{config.RAW}'")  # spill inside the project, not cwd
    con.execute(
        f"""
        COPY (
            SELECT {", ".join(VARS[kind])}
            FROM read_csv('{csv_glob}', header = true, types = {{{types}}})
        ) TO '{tmp_path}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """
    )
    tmp_path.rename(parquet_path)

    n_rows = con.execute(f"SELECT count(*) FROM '{parquet_path}'").fetchone()[0]
    if n_rows == 0:
        raise RuntimeError(f"{parquet_path.name} has no rows")
    return n_rows


def write_manifest(kind, year, source, parquet_path, n_rows):
    """Record where a parquet's data came from and when.

    With the custom endpoint there is no published "vintage" to record: the file
    is built from the live database at the moment we ask, so `requested_at` IS
    the vintage and cannot be recovered afterwards. The request itself goes in
    too -- date range, award types, columns -- because that is what would have to
    be repeated to get the same file, and the live database moves underneath it.

    `source` is whatever describes the origin, so either route can fill it.

    One shard per year rather than one appended file. Years are re-run whenever
    a parquet is missing, and appending would duplicate the row each time.
    """
    shard = config.MANIFEST / f"{kind}_{year}.json"
    record = {
        "kind": kind,
        "fiscal_year": year,
        "source": source,
        "parquet_name": parquet_path.name,
        "parquet_bytes": parquet_path.stat().st_size,
        "n_rows": n_rows,
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duckdb_version": duckdb.__version__,
    }
    shard.write_text(json.dumps(record, indent=2) + "\n")
    return shard


def read_manifest():
    """Every manifest shard as a list of dicts, for checking vintages line up."""
    return [json.loads(s.read_text()) for s in sorted(config.MANIFEST.glob("*.json"))]


def convert_year(kind, year, source, zip_path):
    """One already-downloaded zip -> parquet. Returns the parquet's row count.

    The two deletions sit here, in the open, rather than inside the functions:
    the zip goes only after extraction has verified every member, and the CSVs
    go only after the parquet is on disk.
    """
    parquet_path = config.RAW / f"{kind}_{year}.parquet"

    csv_paths = extract_archive(zip_path, config.RAW)
    extracted_gb = sum(p.stat().st_size for p in csv_paths) / 1e9
    print(f"  extracted {len(csv_paths)} CSVs, {extracted_gb:.2f} GB")

    zip_path.unlink()

    n_rows = csvs_to_parquet(str(config.RAW / "*.csv"), parquet_path, kind)
    print(f"  wrote {parquet_path.name}: {n_rows:,} rows, "
          f"{parquet_path.stat().st_size / 1e6:.0f} MB")

    for p in csv_paths:
        p.unlink()

    # The API tells us how many rows it put in the file. If the parquet does not
    # agree, something was dropped between their count and ours -- stop rather
    # than write a manifest asserting a row count we did not actually produce.
    claimed = source.get("api_rows")
    if claimed is not None and claimed != n_rows:
        raise RuntimeError(
            f"FY{year}: API reported {claimed:,} rows, parquet has {n_rows:,}")

    write_manifest(kind, year, source, parquet_path, n_rows)
    return n_rows


def run(kind="contracts", years=YEARS, batch_size=BATCH_SIZE):
    """Build one parquet per fiscal year in data/raw/, plus a manifest shard.

    Years whose parquet already exists are skipped without being requested. A
    year that fails to build does not stop the others; the failures are listed
    at the end so the run can simply be repeated to pick them up.
    """
    config.ensure_dirs(scratch=True)

    todo = [y for y in years if not (config.RAW / f"{kind}_{y}.parquet").exists()]
    skipped = [y for y in years if y not in todo]
    if skipped:
        print(f"already built, skipping: {skipped}")
    if not todo:
        print("nothing to do")
        return

    failures = []
    for i in range(0, len(todo), batch_size):
        batch = todo[i:i + batch_size]
        print(f"\n=== requesting {batch} ===")
        jobs = []
        for year in batch:
            zip_path = config.RAW / f"{kind}_{year}.zip"
            if zip_path.exists():
                # Downloaded on an earlier run that died before converting.
                print(f"  FY{year}: zip already on disk, no request needed")
                jobs.append({"fiscal_year": year, "kind": kind, "status_url": None,
                             "file_url": None, "file_name": zip_path.name,
                             "date_range": list(fiscal_year_range(year)),
                             "requested_at": None})
                continue
            jobs.append(request_download(year, kind))
            time.sleep(5)                      # stagger, do not hammer the queue

        live = [j for j in jobs if j["status_url"]]
        statuses = wait_for_downloads(live) if live else {}

        for job in jobs:
            year = job["fiscal_year"]
            zip_path = config.RAW / f"{kind}_{year}.zip"
            status = statuses.get(year, {})

            if job["status_url"] and status.get("status") != "finished":
                print(f"FY{year}: NOT BUILT ({status.get('status')}), skipping")
                failures.append(year)
                continue

            source = {
                "route": "custom_download" if job["status_url"] else "preexisting_zip",
                "file_name": job["file_name"],
                "file_url": job["file_url"],
                "date_type": "action_date",
                "date_range": job["date_range"],
                "award_types": AWARD_TYPES,
                "columns": VARS[kind],
                "requested_at": job["requested_at"],
                "api_rows": status.get("total_rows"),
            }

            try:
                if job["file_url"]:
                    download_archive(job["file_url"], zip_path)
                convert_year(kind, year, source, zip_path)
                print(f"FY{year}: done")
            except Exception as e:
                print(f"FY{year}: FAILED {type(e).__name__}: {e}")
                failures.append(year)

    if failures:
        print(f"\nfailed years (re-run to retry): {sorted(failures)}")
    else:
        print("\nall years built")
