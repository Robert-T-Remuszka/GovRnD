"""Collapse the yearly transaction parquets into one contract-level file.

Input is data/raw/contracts_*.parquet, written by make_transactions.py; output
is data/awards/contracts.parquet, one row per

    contract award  x  county  x  R&D category.

The triple of (contract, county, R&D) is finer than
one row per award on purpose: research awards can have transactions in more
than one county and in more than one R&D category, so collapsing all the
way to the award would force an arbitrary choice of which county or category the
award belongs to. Keeping both in the key apportions them instead, and
anything coarser can still be had by summing. We make the call in `make_cz_quarter.py`

The steps, in order:

    pooled_transactions -> prepare -> net_deobligations -> collapse_awards
                        -> write_contracts

Everything up to write_contracts is a duckdb relation, which is a query that has
not run yet rather than a table of data. Nothing is read, computed or held in
memory until the final COPY, so these functions can be chained over all 92.9M
transactions without the row count mattering.
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

import duckdb

import config

# The last digit of a four-character PSC "A" code is the R&D stage. Verified
# against product_or_service_code_description across all 19 years: the modern
# labels (BASIC), (APPLIED/EXPLORATORY), (ADVANCED), (ENGINEERING),
# (OPERATIONAL) and (MANAGEMENT/SUPPORT) each appear on their own digit and on
# no other. Reading the digit is better than parsing the description, because
# 28.9% of A-rows use the older wording -- "R&D-OTHER R & D-B RES",
# "R&D-MISSILE & SPACE SYS-ADV DEV" -- which contains none of those words.
RD_STAGE = {
    "1": "basic",
    "2": "applied",
    "3": "development",       # advanced development
    "4": "development",       # engineering development
    "5": "development",       # operational systems development
    "6": "rd_other",          # management and support of R&D
    "7": "rd_other",          # commercialization
    "0": "rd_other",          # no stage digit, 80 transactions in all
}

# The three research categories, as distinct from R&D support and from ordinary
# procurement. Treatment is built from these.
RESEARCH = ("basic", "applied", "development")

NET_DAYS = 30       # transactions this many days apart or fewer are candidates
NET_TOL = 0.05      # how closely the second must offset the first

OUTPUT_NAME = "contracts.parquet"

# Share of a Slurm allocation handed to duckdb. The rest is for the Python
# process itself, which the allocation also has to cover.
MEMORY_HEADROOM = 0.75


def connect(threads=None, memory_limit=None, temp_dir=None):
    """A duckdb connection for this module.

    duckdb is an ordinary Python package and needs no server, so this runs on a
    laptop as readily as on a cluster. The defaults are therefore portable: four
    threads unless told otherwise, which is polite on a shared machine, and
    duckdb's own memory default, which is a share of whatever RAM the machine
    has. SLURM_CPUS_PER_TASK and SLURM_MEM_PER_NODE are read only if the
    environment happens to set them, so a scheduler's allocation is respected
    where there is one and ignored where there is not.

    Spill goes to the machine's temp directory. It is scratch that exists only
    while a query runs, so unlike the outputs it never has to ship.
    """
    con = duckdb.connect()

    threads = threads or int(os.environ.get("SLURM_CPUS_PER_TASK", 4))
    con.execute(f"SET threads={threads}")

    # Slurm reports MB; duckdb wants a unit. Leaving this unset is correct on a
    # machine with no allocation -- duckdb then sizes itself to the RAM present.
    if memory_limit is None:
        slurm_mb = os.environ.get("SLURM_MEM_PER_NODE")
        if slurm_mb:
            memory_limit = f"{int(int(slurm_mb) * MEMORY_HEADROOM)}MB"
    if memory_limit:
        con.execute(f"SET memory_limit='{memory_limit}'")

    # Not inside the project: duckdb's memory accounting does not cover spill
    # written back through NFS, so spilling to network storage drives resident
    # memory well past the limit. gettempdir() honours $TMPDIR and exists on
    # every OS.
    con.execute(f"SET temp_directory='{temp_dir or tempfile.gettempdir()}'")

    # A progress bar redrawing itself into a batch job's log file writes
    # thousands of near-identical lines and buries the row counts. Keep it when
    # someone is watching a terminal, drop it when the output is a file.
    if not sys.stdout.isatty():
        con.execute("SET enable_progress_bar=false")

    return con


def scalar(con, sql):
    """Run a query that returns one number and return it.

    fetchall() rather than fetchone() on purpose: duckdb holds a result open
    until it has been drained, and a half-read result makes the connection
    refuse the next statement with "connection has an unfinished result".
    """
    return con.sql(sql).fetchall()[0][0]


def pooled_transactions(con, kind="contracts"):
    """Every fiscal year's parquet as one relation.

    The glob appends all the .parquets matching the specified pattern.
    """
    pattern = str(config.RAW / f"{kind}_*.parquet")
    rel = con.sql(f"SELECT * FROM read_parquet('{pattern}')")
    if rel.shape[1] == 0:
        raise RuntimeError(f"no parquets matched {pattern}")
    return rel


def prepare(con, rel):
    """Filter to the transactions we count, and label each one.

    Two things are dropped here:

      - Indefinite Quantity Vehicles (award keys beginning CONT_IDV). These are
        the agreements that authorise later ordering -- the orders placed
        against them arrive separately as CONT_AWD keys, so counting both counts
        the authorisation as well as every order made under it, and a ceiling
        agreement is not a contract won.
      - Zero obligation transactions. Dropping them is what makes "consecutive"
        mean consecutive among transactions that moved money, which is the basis
        net_deobligations works on.

    Each surviving row gets an R&D category from its PSC and the calendar
    quarter of its action date.
    """
    rel.create_view("_pooled", replace=True)

    stage_cases = "\n".join(
        f"                WHEN '{digit}' THEN '{label}'"
        for digit, label in RD_STAGE.items()
    )
    return con.sql(f"""
        SELECT
            *,
            CASE
                WHEN product_or_service_code IS NULL THEN 'not_rd'
                WHEN product_or_service_code NOT LIKE 'A%' THEN 'not_rd'
                ELSE CASE RIGHT(product_or_service_code, 1)
{stage_cases}
                    ELSE 'rd_other'
                END
            END                                              AS research_category,
            YEAR(action_date)                                AS action_year,
            QUARTER(action_date)                             AS action_quarter,
            MAKE_DATE(YEAR(action_date),
                      1 + 3 * (QUARTER(action_date) - 1), 1) AS action_quarter_start
        FROM _pooled
        WHERE contract_award_unique_key NOT LIKE 'CONT_IDV%'
          AND federal_action_obligation IS NOT NULL
          AND federal_action_obligation <> 0
    """)


def net_deobligations(con, rel, days=NET_DAYS, tol=NET_TOL):
    """Drop transaction pairs which are obligated then immediately deobligated.
    This requires sorting, so it is expensive computationally.

    Ported verbatim from contract_data_work.ipynb cell 9: within an award, two
    consecutive transactions no more than `days` apart whose obligations offset
    to within `tol` of the first are both removed. ABS(second + first) < tol *
    ABS(first) is a band around "second is the reverse of first": it requires
    opposite signs, and a magnitude between 1 - tol and 1 + tol of the first.
    The tolerance is measured against the FIRST of the pair, so the test is not
    symmetric in the two rows.

    contract_transaction_unique_key breaks ties in the ordering. It is unique
    across all 92.9M transactions, so the sort is deterministic and a pair is
    identified the same way on every run.
    """
    rel.create_view("_prepared", replace=True)

    con.sql(f"""
        SELECT
            contract_transaction_unique_key AS second_key,
            LAG(contract_transaction_unique_key) OVER w AS first_key,
            LAG(federal_action_obligation)       OVER w AS first_obligation,
            LAG(action_date)                     OVER w AS first_date,
            federal_action_obligation                   AS second_obligation,
            action_date                                 AS second_date
        FROM _prepared
        WINDOW w AS (
            PARTITION BY contract_award_unique_key
            ORDER BY action_date, contract_transaction_unique_key
        )
    """).create_view("_adjacent", replace=True)

    # A TABLE, not a view. A view is re-evaluated wherever it is referenced, and
    # this one sits on top of the window sort -- the costly part -- so leaving it
    # lazy would redo that sort for the row count, for the collapse and again for
    # the COPY. Running it once and keeping the result is cheap because only the
    # pairs survive: tens of thousands of key pairs out of tens of millions of
    # transactions.
    con.execute(f"""
        CREATE OR REPLACE TEMP TABLE _offsetting_pairs AS
        SELECT first_key, second_key
        FROM _adjacent
        WHERE first_obligation IS NOT NULL
          AND DATE_DIFF('day', first_date, second_date) <= {days}
          AND ABS(second_obligation + first_obligation)
              < {tol} * ABS(first_obligation)
    """)

    # Both halves go, not just the residual. Identical for a sum, since the two
    # nearly cancel anyway, but it is what decides whether the award still has a
    # transaction at that date -- and so whether it is counted, and when.
    con.execute("""
        CREATE OR REPLACE TEMP TABLE _netted_out AS
        SELECT first_key AS key FROM _offsetting_pairs
        UNION
        SELECT second_key       FROM _offsetting_pairs
    """)

    return con.sql("""
        SELECT t.*
        FROM _prepared t
        WHERE NOT EXISTS (
            SELECT 1 FROM _netted_out n
            WHERE n.key = t.contract_transaction_unique_key
        )
    """)


def collapse_awards(con, rel):
    """Transactions -> one row per award x county x R&D category.

    Obligations are summed over the award's lifetime and the award is dated at
    its first action, so a contract enters the panel when it is first awarded
    rather than at each modification. The period of performance is carried
    through as well, which is what allows an obligation to be spread over the
    months it was earned instead of landing wholly on the action date -- that
    choice belongs downstream, and 60.8% of research awards run across more than
    one quarter, so it is not a small one.

    Awards whose lifetime obligation is zero or negative are dropped, following
    contract_data_work.ipynb cell 32. Columns that vary within an award, such as
    the agency or the recipient, are taken from the earliest transaction.
    """
    rel.create_view("_netted", replace=True)

    return con.sql("""
        SELECT
            contract_award_unique_key,
            prime_award_transaction_place_of_performance_county_fips_code
                                                          AS county_fips,
            ANY_VALUE(prime_award_transaction_place_of_performance_state_fips_code)
                                                          AS state_fips,
            research_category,

            -- Summed as an exact decimal, not as the DOUBLE it is stored as.
            SUM(federal_action_obligation::DECIMAL(18, 2))AS obligation,
            COUNT(*)                                      AS n_transactions,

            MIN(action_date)                              AS first_action_date,
            MAX(action_date)                              AS last_action_date,
            MIN(period_of_performance_start_date)         AS pop_start,
            MAX(period_of_performance_current_end_date)   AS pop_end,

            ARG_MIN(product_or_service_code, action_date) AS product_or_service_code,
            ARG_MIN(awarding_agency_code,    action_date) AS awarding_agency_code,
            ARG_MIN(recipient_uei,           action_date) AS recipient_uei,
            ARG_MIN(recipient_name,          action_date) AS recipient_name
        FROM _netted
        GROUP BY
            contract_award_unique_key,
            prime_award_transaction_place_of_performance_county_fips_code,
            research_category
        -- Exact decimal here too
        HAVING SUM(federal_action_obligation::DECIMAL(18, 2)) > 0
    """)


def write_contracts(con, rel, parquet_path):
    """Write the collapsed relation to parquet. Returns its row count.

    duckdb writes the file into the temp directory first, and it is only then
    copied to its real home. Writing parquet straight to network storage costs
    several gigabytes of writer buffering that duckdb's memory limit does not
    account for, which is enough on its own to exhaust a cluster allocation.

    The copy lands on a ".tmp" name and is renamed once complete, so an
    interrupted run cannot leave a half-written file that the next one mistakes
    for a finished product.
    """
    rel.create_view("_collapsed", replace=True)
    staged = Path(tempfile.mkdtemp(prefix="contracts_")) / parquet_path.name
    try:
        con.execute(
            f"COPY (SELECT * FROM _collapsed) TO '{staged}' "
            f"(FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        n_rows = scalar(con, f"SELECT count(*) FROM '{staged}'")
        if n_rows == 0:
            raise RuntimeError(f"{parquet_path.name} has no rows")

        tmp_path = parquet_path.with_suffix(".parquet.tmp")
        shutil.copyfile(staged, tmp_path)
        tmp_path.rename(parquet_path)
    finally:
        shutil.rmtree(staged.parent, ignore_errors=True)

    return n_rows


def run(kind="contracts"):
    """Build data/awards/contracts.parquet from the yearly transaction files.

    Every step's row count is printed as it happens. Each is somewhere the data
    can quietly change size, so a number that moves unexpectedly between runs is
    the first sign that something upstream changed.

    Nothing is reported about the finished file. Describing it would mean reading
    it back and aggregating, which can be done at any time afterwards, and a
    summary that fails takes the whole build down with it however sound the file
    on disk may be.
    """
    config.ensure_dirs(scratch=True)
    parquet_path = config.AWARDS / OUTPUT_NAME

    con = connect()

    pooled = pooled_transactions(con, kind)
    print(f"transactions in:            {pooled.shape[0]:>12,}")

    prepared = prepare(con, pooled)
    print(f"after dropping vehicles\n"
          f"  and zero obligations:     {prepared.shape[0]:>12,}")

    netted = net_deobligations(con, prepared)
    n_pairs = scalar(con, "SELECT count(*) FROM _offsetting_pairs")
    print(f"offsetting pairs found:     {n_pairs:>12,}")
    print(f"after netting:              {netted.shape[0]:>12,}")

    collapsed = collapse_awards(con, netted)

    n_rows = write_contracts(con, collapsed, parquet_path)
    print(f"contract rows out:          {n_rows:>12,}")
    print(f"wrote {parquet_path.name}: "
          f"{parquet_path.stat().st_size / 1e6:.0f} MB")

    return n_rows
