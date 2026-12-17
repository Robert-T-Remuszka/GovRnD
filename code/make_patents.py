"""Download the PatentsView granted-patent tables from the USPTO Open Data Portal.

One .tsv per table lands in data/patents_raw/, with a manifest shard recording
which release it came from. This module only DOWNLOADS -- no cleaning happens
here. See make_cz_quarter.py for the collapse to commuting zone.

PatentsView moved to the Open Data Portal on 20 March 2026. The legacy
PatentSearch API was retired with it, so the bulk API below is the only route
left. It needs a personal API key;
config.ensure_credentials() checks for one before any of this runs, and the
README says how to get it.

The sequence, per table:

    product_files (one call, covers every table) -> then per table:
    download_file -> extract_archive -> delete zip -> write_manifest

The deletion lives in run() rather than inside extract_archive for the same
reason as in make_transactions.py: the zip goes only once extraction has
verified every member, and a deletion hidden inside a function would be
invisible to anyone reading the loop.

A table whose .tsv is already in data/patents_raw/ is skipped without being
requested. Whatever is on disk IS the vintage -- the release date is recorded in
the manifest, so reissuing by USPTO
quarterly does not change the data underneath an existing build. To get the latest
vintage one would delete the .tsv and re-run.
"""
import json
import zipfile
from datetime import datetime, timezone

import requests
from tqdm import tqdm

import config

ODP_BASE = "https://api.uspto.gov/api/v1"

# PatentsView Granted Patent Disambiguated Data: 38 files covering grants from
# January 1976 onwards, reissued quarterly.
PRODUCT = "pvgpatdis"

# The three tables the commuting-zone panel needs, out of the product's 38.
# g_location_disambiguated already carries county_fips, so the chain
# patent -> inventor -> location -> county needs no geocoding step.
TABLES = (
    "g_patent.tsv",                     # one row per granted patent, carries patent_date
    "g_inventor_disambiguated.tsv",     # patent to inventor to location_id. 2.2 GB unzipped, the expensive one
    "g_location_disambiguated.tsv",     # location_id to county_fips
)


def api_headers():
    """The X-API-KEY header every ODP call needs.

    config_local is imported here rather than at the top of the module because
    main.py imports this module before config.ensure_credentials() has run. At
    module scope a user with no credentials would get an ImportError at startup
    instead of the message telling them what to do.

    The key stays in a header: on a shared server anything on a command line is
    readable by every other user through ps.
    """
    from config_local import USPTO_API_KEY
    return {"X-API-KEY": USPTO_API_KEY}


def product_files(product=PRODUCT, tables=TABLES):
    """Metadata for the tables we want, from one call to the bulk-data API.

    Returns a dict keyed by .tsv name, each value the API's own record: the
    download URI, the byte count, the release date and the dates the data covers.

    Their fileDownloadURI is used rather than a URL we build ourselves, so that a
    change in their file layout shows up here, as a table that has gone missing,
    rather than as a 404 part way through a download.
    """
    r = requests.get(f"{ODP_BASE}/datasets/products/{product}",
                     headers=api_headers(), timeout=60)
    r.raise_for_status()

    bag = r.json()["bulkDataProductBag"][0]["productFileBag"]["fileDataBag"]
    by_tsv = {f["fileName"].removesuffix(".zip"): f for f in bag}

    missing = [t for t in tables if t not in by_tsv]
    if missing:
        raise RuntimeError(
            f"{product} no longer lists {missing}. It holds {len(by_tsv)} files; "
            "check whether the tables were renamed before changing TABLES.")

    return {t: by_tsv[t] for t in tables}


def download_file(meta, zip_path):
    """Stream one table's zip to disk, resuming a part file if one is there.

    Unlike USA Spending, the ODP sends "accept-ranges: bytes", so an interrupted
    download continues where it stopped instead of starting over -- which is what
    makes the 708 MB inventor file survive a dropped connection. A range request
    that comes back 200 rather than 206 was not honoured, so in that case the
    part file is discarded and the download restarts rather than appending to
    bytes the server has just sent again.

    Written to a ".part" file and renamed only once its size matches the byte
    count the API reported, so a truncated file can never be mistaken for a
    complete one.
    """
    part_path = zip_path.with_suffix(".zip.part")
    expect = meta.get("fileSize")
    have = part_path.stat().st_size if part_path.exists() else 0

    headers = dict(api_headers())
    if have:
        headers["Range"] = f"bytes={have}-"
        print(f"  resuming {zip_path.name} at {have / 1e6:.0f} MB")

    with requests.get(meta["fileDownloadURI"], headers=headers,
                      stream=True, timeout=120) as r:
        r.raise_for_status()

        if have and r.status_code != 206:
            print("  server ignored the range request, starting over")
            have = 0

        mode = "ab" if have else "wb"
        total = have + int(r.headers.get("content-length", 0))
        with open(part_path, mode) as fh, tqdm(
            total=total or None, initial=have, unit="B", unit_scale=True,
            desc=zip_path.name
        ) as bar:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                fh.write(chunk)
                bar.update(len(chunk))

    got = part_path.stat().st_size
    if expect is not None and got != expect:
        raise RuntimeError(
            f"{zip_path.name}: API reported {expect:,} bytes, downloaded {got:,}")

    part_path.rename(zip_path)


def extract_archive(zip_path, dest, expect_name):
    """Unzip one table's archive into `dest` and return the path of the .tsv.

    Each of these archives holds a single .tsv named after the archive. Member
    names are checked before anything is written: the archive came off the
    network, so a member carrying a path separator or a leading dot must not be
    extracted anywhere.

    zipfile verifies each member as it decompresses, so a corrupt archive raises
    rather than quietly leaving a damaged .tsv behind.
    """
    with zipfile.ZipFile(zip_path) as z:
        for m in z.infolist():
            if "/" in m.filename or m.filename.startswith("."):
                raise RuntimeError(
                    f"unexpected member path in {zip_path.name}: {m.filename}")
        names = z.namelist()
        if expect_name not in names:
            raise RuntimeError(
                f"{zip_path.name} does not contain {expect_name}, it holds {names}")
        z.extractall(path=dest)

    return dest / expect_name


def write_manifest(table, meta, tsv_path):
    """Record which release of a table is on disk, and when it was fetched.

    Unlike USA Spending's custom endpoint, the ODP publishes a vintage: the
    release date and the span of grant dates the file covers. Those are recorded
    exactly as the API gave them, because they are what identifies the release
    once the files are unzipped and indistinguishable.

    No row count here. Counting means reading the whole .tsv back, and this
    module's job is to fetch -- the step that reads a table for the panel counts
    it anyway.

    One shard per table rather than one appended file: a table is re-fetched
    whenever its .tsv is missing, and appending would duplicate the record.
    """
    shard = config.MANIFEST / f"patents_{tsv_path.stem}.json"
    record = {
        "kind": "patents",
        "table": table,
        "source": {
            "product": PRODUCT,
            "file_name": meta.get("fileName"),
            "file_url": meta.get("fileDownloadURI"),
            "file_bytes_reported": meta.get("fileSize"),
            "release_date": meta.get("fileReleaseDate"),
            "data_from_date": meta.get("fileDataFromDate"),
            "data_to_date": meta.get("fileDataToDate"),
        },
        "tsv_name": tsv_path.name,
        "tsv_bytes": tsv_path.stat().st_size,
        "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    shard.write_text(json.dumps(record, indent=2) + "\n")
    return shard


def run(tables=TABLES):
    """Fetch every missing table into data/patents_raw/, with a manifest shard each.

    Tables already on disk are skipped without being requested, so re-running
    after a failure picks up only what is missing.
    """
    config.ensure_dirs(scratch=True)

    todo = [t for t in tables if not (config.PATENTS_RAW / t).exists()]
    skipped = [t for t in tables if t not in todo]
    if skipped:
        print(f"already downloaded, skipping: {skipped}")
    if not todo:
        print("nothing to do")
        return

    files = product_files(tables=todo)
    release = {f.get("fileReleaseDate") for f in files.values()}
    print(f"{PRODUCT} release date(s): {sorted(d for d in release if d)}")

    for table in todo:
        meta = files[table]
        zip_path = config.PATENTS_RAW / meta["fileName"]
        print(f"\n=== {table} ===")

        download_file(meta, zip_path)

        tsv_path = extract_archive(zip_path, config.PATENTS_RAW, table)
        print(f"  extracted {tsv_path.name}: {tsv_path.stat().st_size / 1e9:.2f} GB")

        zip_path.unlink()

        write_manifest(table, meta, tsv_path)
        print(f"  {table}: done")
