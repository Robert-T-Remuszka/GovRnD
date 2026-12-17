"""Build the commuting zone x quarter analysis panel.

Inputs are the layers the other modules produced: data/awards/contracts.parquet,
data/qcew_raw/, data/patents_raw/ and xwalk/commuting-zones-2020.csv. Output is
one analysis file in analysis/.

duckdb appears only where the data is too big for memory -- collapsing 69.7M
contract rows and 14M QCEW rows a year down to the handful of variables the
panel needs. Everything after that collapse is pandas, because by then the frame
is a few hundred thousand rows.
"""
import os

import duckdb
import pandas as pd

import config

# The panel's span, set by the contracts: the parquets are fiscal-year bounded, so
# complete quarters run from 2006Q4 (wholly inside FY2007) to 2025Q3 (ends FY2025).
PANEL_START = "2006-10-01"
PANEL_END = "2025-09-30"

# Research stages the treatment is built from. "research" is their total, added in
# prep_contracts rather than carried as a category of its own.
RESEARCH = ("basic", "applied", "development")

# Performance dates carry data-entry errors -- pop_start values in the year 1009 and
# pop_end values in 4013. A contract dated like that is "active" in every quarter of
# the panel, so anything outside a plausible window is dropped rather than clamped.
# Loose on purpose: these bounds catch the 275 obvious typos and keep genuine
# pre-panel contracts, which matter for the initial treatment level.
DATE_FLOOR = "1990-01-01"
DATE_CEILING = "2035-12-31"

THREADS = int(os.environ.get("SLURM_CPUS_PER_TASK", 8))
MEMORY_LIMIT = "16GB"


def connect(threads=THREADS, memory_limit=MEMORY_LIMIT):
    """A duckdb connection sized for this machine, spilling inside the project."""
    con = duckdb.connect()
    con.execute(f"SET threads={threads}")
    con.execute(f"SET memory_limit='{memory_limit}'")
    con.execute(f"SET temp_directory='{config.AWARDS}'")
    return con


def quarter_index():
    """Every quarter in the panel, as the date its first day falls on."""
    return pd.period_range(PANEL_START, PANEL_END, freq="Q")


def contract_flows(con):
    """County x quarter x category counts of contracts won, started and ended.

    Three flows, not a stock. Asking directly how many contracts are active in a
    quarter means expanding each contract into one row per quarter it covers,
    which multiplies 256,578 rows by the eight quarters an average contract runs.
    The same answer comes from counting the quarters contracts enter and leave and
    accumulating those, which costs one pass instead.

    Contracts whose performance period began before the panel are kept and their
    start is bucketed into the first quarter, so the panel opens with the stock
    already in place rather than at zero. That stock is incomplete: a contract is
    only in our data at all if it transacted on or after 2006-10-01, so one that
    was running in 2006Q4 but had stopped transacting is invisible. The
    undercount shrinks as those contracts expire.

    Rows dropped, all reported by prep_contracts rather than silently: no
    pop_start, pop_end before pop_start, dates outside the plausible window, and
    no place-of-performance county, which cannot reach a commuting zone at all.
    """
    cats = ", ".join(f"'{c}'" for c in RESEARCH)
    con.execute(f"""
        CREATE OR REPLACE TEMP VIEW _valid AS
        SELECT
            county_fips,
            research_category,
            obligation,
            -- Clamp to the panel. A contract that began earlier enters in the first
            -- quarter; one still running at the end leaves in the last.
            greatest(date_trunc('quarter', pop_start),
                     DATE '{PANEL_START}')                      AS start_q,
            least(date_trunc('quarter', pop_end),
                  date_trunc('quarter', DATE '{PANEL_END}'))    AS end_q,
            -- A contract cannot be running without having been won, so "won" is the
            -- earliest evidence it exists: its first observed transaction, or the
            -- quarter its performance period began, whichever came first. Keying on
            -- first_action_date alone understates the opening stock, because for a
            -- contract already running in 2006Q4 that date is the first transaction we
            -- happen to see rather than the award. Awards also routinely precede their
            -- performance period, so the minimum is needed in both directions.
            least(date_trunc('quarter', first_action_date),
                  greatest(date_trunc('quarter', pop_start),
                           DATE '{PANEL_START}'))               AS won_q
        FROM '{config.AWARDS / "contracts.parquet"}'
        WHERE research_category IN ({cats})
          AND county_fips IS NOT NULL
          AND pop_start IS NOT NULL
          AND pop_end >= pop_start
          AND pop_start >= DATE '{DATE_FLOOR}'
          AND pop_end <= DATE '{DATE_CEILING}'
          -- Entirely outside the panel: ended before it opened, or began after it closed.
          AND pop_end >= DATE '{PANEL_START}'
          AND pop_start <= DATE '{PANEL_END}'
    """)

    # One row per (county, quarter, category, flow) instead of three joins. `won`
    # keys on a different date from `start` and `end`, so they cannot share a key.
    return con.sql("""
        SELECT county_fips, quarter, research_category,
               sum(won)   AS won,
               sum(start) AS started,
               sum(fin)   AS ended,
               sum(start_obligation) AS started_obligation,
               sum(end_obligation)   AS ended_obligation
        FROM (
            SELECT county_fips, won_q AS quarter, research_category,
                   1 AS won, 0 AS start, 0 AS fin,
                   0::DECIMAL(18,2) AS start_obligation,
                   0::DECIMAL(18,2) AS end_obligation
            FROM _valid
            UNION ALL
            SELECT county_fips, start_q, research_category,
                   0, 1, 0, obligation::DECIMAL(18,2), 0::DECIMAL(18,2)
            FROM _valid
            UNION ALL
            SELECT county_fips, end_q, research_category,
                   0, 0, 1, 0::DECIMAL(18,2), obligation::DECIMAL(18,2)
            FROM _valid
        )
        GROUP BY county_fips, quarter, research_category
    """)


def accumulate(flows, quarters):
    """Flows -> the three treatment measures, on a balanced county x quarter frame.

    Reindexed onto every quarter of the panel for every county that appears,
    because a running total computed only over the quarters a county happens to
    have contracts in is not a running total.

    The measures:
      Cons_Cumulative  contracts ever won as of this quarter
      Cons_Active      contracts whose performance period covers this quarter,
                       as starts accumulated minus ends accumulated through the
                       previous quarter
      Obs_Active       those active contracts' full obligations. Not spread across
                       the quarters they cover: each contract contributes its whole
                       value in every quarter it is active.

    Counties never appearing in the contracts are absent here and come in as zeros
    when this is joined to the crosswalk spine.
    """
    # duckdb returns the quarter as the timestamp of its first day. It has to become
    # the same Period type the index is built from, or the reindex below matches
    # nothing and fills a correctly shaped panel entirely with zeros.
    flows = flows.assign(quarter=pd.PeriodIndex(flows["quarter"], freq="Q"))

    counties = flows["county_fips"].unique()
    full = pd.MultiIndex.from_product(
        [counties, quarters, RESEARCH],
        names=["county_fips", "quarter", "research_category"],
    )

    df = (flows.set_index(["county_fips", "quarter", "research_category"])
                .reindex(full, fill_value=0)
                .sort_index())

    # The reindex is the one step that can quietly drop everything, so check it.
    if df["won"].sum() != flows["won"].sum():
        raise RuntimeError(
            f"reindex lost rows: {flows['won'].sum():,.0f} contracts won before, "
            f"{df['won'].sum():,.0f} after -- check that quarter types match")

    by_series = df.groupby(level=["county_fips", "research_category"], sort=False)
    df["Cons_Cumulative"] = by_series["won"].cumsum()
    # Ends accumulate through the PREVIOUS quarter: a contract ending this quarter
    # was still active in it.
    df["Cons_Active"] = (by_series["started"].cumsum()
                         - by_series["ended"].cumsum().groupby(
                             level=["county_fips", "research_category"], sort=False
                         ).shift(1).fillna(0))
    df["Obs_Active"] = (by_series["started_obligation"].cumsum()
                        - by_series["ended_obligation"].cumsum().groupby(
                            level=["county_fips", "research_category"], sort=False
                        ).shift(1).fillna(0))

    # Obligations are exact cents in duckdb (DECIMAL(18,2)) but float64 once in pandas,
    # so accumulating and then subtracting them leaves residue -- county-quarters whose
    # true value is zero come out at -7e-09. Rounding back to cents clears it, and the
    # check below then means something.
    df["Obs_Active"] = df["Obs_Active"].round(2)
    if (df["Obs_Active"] < 0).any() or (df["Cons_Active"] < 0).any():
        raise RuntimeError("active stock went negative: a contract ended before it started")

    # A contract cannot be active without having been won, so the running count of
    # contracts ever won can never sit below the number currently active.
    if (df["Cons_Cumulative"] < df["Cons_Active"]).any():
        bad = int((df["Cons_Cumulative"] < df["Cons_Active"]).sum())
        raise RuntimeError(
            f"{bad:,} county-quarters have more active contracts than were ever won")

    measures = ["Cons_Cumulative", "Cons_Active", "Obs_Active"]
    wide = df[measures].unstack("research_category")
    wide.columns = [f"{m}_{c}" for m, c in wide.columns]

    # "research" is the three stages together, not a fourth stage.
    for m in measures:
        wide[f"{m}_research"] = sum(wide[f"{m}_{c}"] for c in RESEARCH)

    return wide.reset_index()


def prep_contracts(con=None):
    """County x quarter contract treatment measures, as a pandas DataFrame.

    Twelve measure columns: the three in `accumulate` for each of basic, applied
    and development, plus their research total. Returns a balanced frame over
    every quarter of the panel for every county that has a research contract.
    """
    con = con or connect()

    flows = contract_flows(con).df()
    quarters = quarter_index()

    kept = flows[["won", "started", "ended"]].sum()
    print(f"research contract-counties kept: {int(kept['started']):,}")

    panel = accumulate(flows, quarters)
    print(f"county x quarter rows:          {len(panel):,} "
          f"({panel['county_fips'].nunique():,} counties x {len(quarters)} quarters)")
    return panel
