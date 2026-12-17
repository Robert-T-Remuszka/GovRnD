"""Download BLS QCEW county employment and convert each year to parquet.

One parquet per year lands in data/qcew_raw/, with a manifest shard recording
which vintage it came from. This module only EXTRACTS -- no cleaning and no
filtering happens here. Every row and every column of the published file is
kept; the cut down to the industries the panel uses happens at clean time.

Data comes from the quarterly "singlefile" bulk archive, which holds one CSV
covering all four quarters of a year.

Two notes on the source. It must be data.bls.gov: www.bls.gov serves the same
paths but returns 403 to anything that is not a browser. And the Open Data
Access API is not an option for this project even though it returns the same
schema -- it only reaches back to 2014, and the panel starts in 2006Q4.

The sequence, once per year:

    download_archive -> extract_archive -> delete zip -> csv_to_parquet
                     -> delete CSV -> write_manifest

The two deletions live in run() rather than inside the functions, as in
make_transactions.py: the zip goes only after extraction has verified its
member, and the CSV goes only once the parquet is on disk.

A year whose parquet is already in data/qcew_raw/ is skipped without being
requested, so a run that dies part way through picks up where it stopped.
"""
import json
import os
import zipfile
from datetime import datetime, timezone

import duckdb
import requests
from tqdm import tqdm

import config

# www.bls.gov 403s automated clients; this host does not.
BLS_BASE = "https://data.bls.gov/cew/data/files"

# 2006 rather than 2007: the panel's first period is 2006Q4, and the 2006 file
# covers all four quarters of that year.
YEARS = range(2006, 2026)

# Columns duckdb must NOT type as numbers. Its inference reads area_fips as
# BIGINT, and anything numeric loses its leading zero -- county "01001" becomes
# 1001 and Alabama drops out of the commuting-zone merge later. The same trap as
# the state FIPS codes in make_transactions.py.
CODE_COLS = [
    "area_fips",
    "own_code",
    "industry_code",
    "agglvl_code",
    "size_code",
]

# duckdb defaults to every core on the machine, which is not ours to take on a
# shared server. Inside a job use what the job was given, otherwise a polite 8.
THREADS = int(os.environ.get("SLURM_CPUS_PER_TASK", 8))
MEMORY_LIMIT = "16GB"


def archive_url(year):
    """URL of one year's quarterly singlefile archive."""
    return f"{BLS_BASE}/{year}/csv/{year}_qtrly_singlefile.zip"


def download_archive(url, zip_path):
    """Stream one year's archive to disk. Returns the server's Last-Modified.

    BLS publishes no release number for these files, so the Last-Modified header
    is the only vintage on offer and it goes into the manifest. QCEW is revised
    for several quarters after first publication, so which copy we pulled, and
    when, is the thing that identifies it.

    Written to a ".part" file and renamed only on success, so a half-finished
    download can never be mistaken for a complete one.
    """
    if zip_path.exists():
        print(f"  {zip_path.name} already downloaded, skipping")
        return None

    part_path = zip_path.with_suffix(".zip.part")
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        last_modified = r.headers.get("last-modified")
        total = int(r.headers.get("content-length", 0))
        with open(part_path, "wb") as fh, tqdm(
            total=total or None, unit="B", unit_scale=True, desc=zip_path.name
        ) as bar:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                fh.write(chunk)
                bar.update(len(chunk))
    part_path.rename(zip_path)
    return last_modified


def extract_archive(zip_path, dest):
    """Unzip the archive's single CSV into `dest` and return its path.

    Stale CSVs are cleared first. A run killed between extraction and the delete
    in run() would otherwise leave one behind for the next year to trip over.

    Member names are checked before anything is written: the archive came off
    the network, so a member carrying a path separator or a leading dot must not
    be extracted anywhere. zipfile verifies each member as it decompresses, so a
    corrupt archive raises rather than leaving a damaged CSV.
    """
    stale = list(dest.glob("*.csv"))
    for p in stale:
        p.unlink()
    if stale:
        print(f"  cleared {len(stale)} stale CSVs from a previous run")

    with zipfile.ZipFile(zip_path) as z:
        members = z.infolist()
        for m in members:
            if "/" in m.filename or m.filename.startswith("."):
                raise RuntimeError(
                    f"unexpected member path in {zip_path.name}: {m.filename}")
        if len(members) != 1:
            raise RuntimeError(
                f"{zip_path.name} holds {len(members)} members, expected one CSV")
        z.extractall(path=dest)

    return dest / members[0].filename


def csv_to_parquet(csv_path, parquet_path):
    """Convert one year's CSV to parquet. Returns the row count.

    Every column is kept -- this step only changes the format, from 2.17 GB of
    CSV to around 330 MB of parquet for a year. Dropping the columns and
    industries the panel does not use is a cleaning decision and belongs
    downstream.

    Written to .parquet.tmp and renamed, so a killed run cannot leave a
    truncated file that the skip-if-exists check would mistake for finished work.
    """
    tmp_path = parquet_path.with_suffix(".parquet.tmp")
    types = ", ".join(f"'{c}': 'VARCHAR'" for c in CODE_COLS)

    con = duckdb.connect()
    con.execute(f"SET threads={THREADS}")
    con.execute(f"SET memory_limit='{MEMORY_LIMIT}'")
    con.execute(f"SET temp_directory='{config.QCEW_RAW}'")  # spill inside the project, not cwd
    con.execute(
        f"""
        COPY (
            SELECT *
            FROM read_csv('{csv_path}', header = true, sample_size = -1,
                          types = {{{types}}})
        ) TO '{tmp_path}' (FORMAT PARQUET, COMPRESSION ZSTD)
        """
    )
    tmp_path.rename(parquet_path)

    n_rows = con.execute(f"SELECT count(*) FROM '{parquet_path}'").fetchone()[0]
    if n_rows == 0:
        raise RuntimeError(f"{parquet_path.name} has no rows")
    return n_rows


def write_manifest(year, source, parquet_path, n_rows):
    """Record where a year's parquet came from and when it was fetched.

    One shard per year rather than one appended file. A year is re-fetched
    whenever its parquet is missing, and appending would duplicate the record.
    """
    shard = config.MANIFEST / f"qcew_{year}.json"
    record = {
        "kind": "qcew",
        "year": year,
        "source": source,
        "parquet_name": parquet_path.name,
        "parquet_bytes": parquet_path.stat().st_size,
        "n_rows": n_rows,
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "duckdb_version": duckdb.__version__,
    }
    shard.write_text(json.dumps(record, indent=2) + "\n")
    return shard


def convert_year(year, zip_path, last_modified):
    """One already-downloaded zip -> parquet. Returns the parquet's row count.

    The two deletions sit here, in the open, rather than inside the functions:
    the zip goes only after extraction has verified its member, and the CSV goes
    only once the parquet is on disk.
    """
    parquet_path = config.QCEW_RAW / f"qcew_{year}.parquet"

    csv_path = extract_archive(zip_path, config.QCEW_RAW)
    print(f"  extracted {csv_path.name}: {csv_path.stat().st_size / 1e9:.2f} GB")

    zip_path.unlink()

    n_rows = csv_to_parquet(csv_path, parquet_path)
    print(f"  wrote {parquet_path.name}: {n_rows:,} rows, "
          f"{parquet_path.stat().st_size / 1e6:.0f} MB")

    csv_path.unlink()

    source = {
        "host": "data.bls.gov",
        "url": archive_url(year),
        "layout": "qtrly_singlefile",
        "last_modified": last_modified,
        "csv_name": csv_path.name,
    }
    write_manifest(year, source, parquet_path, n_rows)
    return n_rows


def run(years=YEARS):
    """Build one parquet per year in data/qcew_raw/, plus a manifest shard.

    Years whose parquet already exists are skipped without being requested. A
    year that fails does not stop the others; the failures are listed at the end
    so the run can simply be repeated to pick them up.
    """
    config.ensure_dirs(scratch=True)

    todo = [y for y in years if not (config.QCEW_RAW / f"qcew_{y}.parquet").exists()]
    skipped = [y for y in years if y not in todo]
    if skipped:
        print(f"already built, skipping: {skipped}")
    if not todo:
        print("nothing to do")
        return

    failures = []
    for year in todo:
        print(f"\n=== {year} ===")
        zip_path = config.QCEW_RAW / f"qcew_{year}.zip"
        try:
            last_modified = download_archive(archive_url(year), zip_path)
            convert_year(year, zip_path, last_modified)
            print(f"{year}: done")
        except Exception as e:
            print(f"{year}: FAILED {type(e).__name__}: {e}")
            failures.append(year)

    if failures:
        print(f"\nfailed years (re-run to retry): {sorted(failures)}")
    else:
        print("\nall years built")
