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

# County codes QCEW reports that no commuting zone crosswalk can place, because the
# code was retired partway through the panel, mapped to the codes that took over the
# same ground. Used to find the zones whose employment steps at a recode date, not to
# repair them -- see merge_counties. Dates are the year the change took effect.
#
# Connecticut's 2024 recode is deliberately absent: patch_connecticut places its legacy
# codes rather than discarding them, so that ground never leaves the panel.
RETIRED_COUNTIES = {
    "02201": ("02198", "02130"),  # 2008 Prince of Wales-Outer Ketchikan, split
    "02232": ("02230", "02105"),  # 2008 Skagway-Hoonah-Angoon, split
    "02261": ("02063", "02066"),  # 2020 Valdez-Cordova, split
    "02270": ("02158",),          # 2015 Wade Hampton -> Kusilvak, renamed
    "02280": ("02275", "02195"),  # 2008 Wrangell-Petersburg, split
    "46113": ("46102",),          # 2015 Shannon -> Oglala Lakota, renamed
    "51515": ("51019",),          # 2013 Bedford city -> Bedford County, merged in
}

THREADS = int(os.environ.get("SLURM_CPUS_PER_TASK", 8))
MEMORY_LIMIT = "16GB"


def connect(threads=THREADS, memory_limit=MEMORY_LIMIT):
    """A duckdb connection sized for this machine.

    Spill is left where duckdb puts it, which is the machine's temp directory and so
    honours $TMPDIR. It must not go in the project: /project9 is NFS with 222 GB free
    shared between us, and the QCEW aggregation reads 290M rows. Spill exists only
    while a query runs, so unlike the outputs it never has to ship -- the same split
    make_contracts settled on.
    """
    con = duckdb.connect()
    con.execute(f"SET threads={threads}")
    con.execute(f"SET memory_limit='{memory_limit}'")
    return con


def quarter_index():
    """Every quarter in the panel, as the date its first day falls on."""
    return pd.period_range(PANEL_START, PANEL_END, freq="Q")


def contract_flows(con, xwalk):
    """Zone x quarter x category counts of contracts won, started and ended.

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

    Built at the zone, not the county, because contracts.parquet holds one row per
    award x county x category and an award's key therefore repeats once per county it
    is performed in. Summing county counts into a zone would count such an award twice
    in the zone it spans. Collapsing to the award first is what makes a count a count of contracts.

    Dollars needed no such fix: make_contracts partitioned each award's obligations
    across its counties, so summing them over a zone was always exact.

    The collapse takes MIN(start) and MAX(end) over the award's county rows in the
    zone. That reconstructs the award rather than stretching it: pop_start and pop_end
    are award-level fields carried on every transaction, so county rows differ only
    where a modification revised the period and each county's transactions caught a
    different revision. Measured over the 1,009 affected units, 755 are already nested
    exactly and the rest gain 0.9 quarters on average.
    """
    con.register("_xwalk", xwalk)
    cats = ", ".join(f"'{c}'" for c in RESEARCH)
    con.execute(f"""
        CREATE OR REPLACE TEMP VIEW _valid AS
        SELECT
            x.cz,
            contract_award_unique_key,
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
        FROM '{config.AWARDS / "contracts.parquet"}' c
        JOIN _xwalk x USING (county_fips)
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

    # One row per award x zone x category: the step that stops an award being counted
    # once per county. Its obligations across those counties are summed, which is the
    # award's total in this zone, and its period is the widest its county rows report.
    con.execute("""
        CREATE OR REPLACE TEMP VIEW _zone_awards AS
        SELECT cz, research_category,
               min(start_q)    AS start_q,
               max(end_q)      AS end_q,
               min(won_q)      AS won_q,
               sum(obligation) AS obligation
        FROM _valid
        GROUP BY cz, contract_award_unique_key, research_category
    """)

    # One row per (zone, quarter, category, flow) instead of three joins. `won`
    # keys on a different date from `start` and `end`, so they cannot share a key.
    return con.sql("""
        SELECT cz, quarter, research_category,
               sum(won)   AS won,
               sum(start) AS started,
               sum(fin)   AS ended,
               sum(start_obligation) AS started_obligation,
               sum(end_obligation)   AS ended_obligation
        FROM (
            SELECT cz, won_q AS quarter, research_category,
                   1 AS won, 0 AS start, 0 AS fin,
                   0::DECIMAL(18,2) AS start_obligation,
                   0::DECIMAL(18,2) AS end_obligation
            FROM _zone_awards
            UNION ALL
            SELECT cz, start_q, research_category,
                   0, 1, 0, obligation::DECIMAL(18,2), 0::DECIMAL(18,2)
            FROM _zone_awards
            UNION ALL
            SELECT cz, end_q, research_category,
                   0, 0, 1, 0::DECIMAL(18,2), obligation::DECIMAL(18,2)
            FROM _zone_awards
        )
        GROUP BY cz, quarter, research_category
    """)


def accumulate(flows, quarters):
    """Flows -> the three treatment measures, on a balanced zone x quarter frame.

    Reindexed onto every quarter of the panel for every zone that appears,
    because a running total computed only over the quarters a zone happens to
    have contracts in is not a running total.

    The measures:
      Cons_Cumulative  contracts ever won as of this quarter
      Cons_Active      contracts whose performance period covers this quarter,
                       as starts accumulated minus ends accumulated through the
                       previous quarter
      Obs_Active       those active contracts' full obligations. Not spread across
                       the quarters they cover: each contract contributes its whole
                       value in every quarter it is active.

    Zones never appearing in the contracts are absent here and come in as zeros
    when this is joined to the zone panel.
    """
    # duckdb returns the quarter as the timestamp of its first day. It has to become
    # the same Period type the index is built from, or the reindex below matches
    # nothing and fills a correctly shaped panel entirely with zeros.
    flows = flows.assign(quarter=pd.PeriodIndex(flows["quarter"], freq="Q"))

    zones = flows["cz"].unique()
    full = pd.MultiIndex.from_product(
        [zones, quarters, RESEARCH],
        names=["cz", "quarter", "research_category"],
    )

    df = (flows.set_index(["cz", "quarter", "research_category"])
                .reindex(full, fill_value=0)
                .sort_index())

    # The reindex is the one step that can quietly drop everything, so check it.
    if df["won"].sum() != flows["won"].sum():
        raise RuntimeError(
            f"reindex lost rows: {flows['won'].sum():,.0f} contracts won before, "
            f"{df['won'].sum():,.0f} after -- check that quarter types match")

    by_series = df.groupby(level=["cz", "research_category"], sort=False)
    df["Cons_Cumulative"] = by_series["won"].cumsum()
    # Ends accumulate through the PREVIOUS quarter: a contract ending this quarter
    # was still active in it.
    df["Cons_Active"] = (by_series["started"].cumsum()
                         - by_series["ended"].cumsum().groupby(
                             level=["cz", "research_category"], sort=False
                         ).shift(1).fillna(0))
    df["Obs_Active"] = (by_series["started_obligation"].cumsum()
                        - by_series["ended_obligation"].cumsum().groupby(
                            level=["cz", "research_category"], sort=False
                        ).shift(1).fillna(0))

    # Obligations are exact cents in duckdb (DECIMAL(18,2)) but float64 once in pandas,
    # so accumulating and then subtracting them leaves residue -- zone-quarters whose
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
            f"{bad:,} zone-quarters have more active contracts than were ever won")

    measures = ["Cons_Cumulative", "Cons_Active", "Obs_Active"]
    wide = df[measures].unstack("research_category")
    wide.columns = [f"{m}_{c}" for m, c in wide.columns]

    # "research" is the three stages together, not a fourth stage.
    for m in measures:
        wide[f"{m}_research"] = sum(wide[f"{m}_{c}"] for c in RESEARCH)

    return wide.reset_index()


def patch_connecticut(xwalk):
    """Map Connecticut's pre-2024 county codes onto the zone its planning regions share.

    QCEW reported Connecticut as eight counties through 2023 and as nine planning
    regions from 2024, while the crosswalk knows only the latter. Without this the
    state is unmatched for 68 of the panel's 76 quarters.

    Both geographies are built from the same towns and do not nest into each other,
    which normally makes recoding a town-weighting exercise. That difficulty does not
    arise here: every planning region falls in one commuting zone which contains
    nothing else but these planning regions, so at this level the mapping is exact and needs no weights. The
    employment series is continuous across the switch, 1.62M in 2023 against 1.63M
    in 2024.

    The target zone is looked up rather than written down, and asserted: if a later
    crosswalk splits Connecticut across zones this raises, instead of quietly
    assigning the whole state to one of them.
    """
    regions = xwalk[xwalk["county_fips"].str.startswith("09")]
    zones = regions["cz"].unique()
    if len(zones) != 1:
        raise RuntimeError(
            f"Connecticut spans {len(zones)} commuting zones in this crosswalk, so its "
            "pre-2024 counties can no longer be mapped without town-level weights")

    legacy = pd.DataFrame({
        "county_fips": ["09001", "09003", "09005", "09007",
                        "09009", "09011", "09013", "09015"],
        "cz": zones[0],
        "cz_name": regions["cz_name"].iloc[0],
    })
    return pd.concat([xwalk, legacy], ignore_index=True)


def cz_crosswalk(con=None):
    """County to commuting zone, as a pandas DataFrame.

    FIPStxt is read as text: every value is five characters with a meaningful leading
    zero, and read as a number 01001 becomes 1001, which silently fails to match every
    county in the first several states.

    Uniqueness is asserted because this is the right side of a left join. A county
    appearing twice would fan out the rows joined to it and double count whatever they
    carry, with nothing downstream looking obviously wrong.
    """
    con = con or connect()
    xwalk = con.sql(f"""
        SELECT FIPStxt AS county_fips, CZ2020 AS cz, CZName AS cz_name
        FROM read_csv('{config.XWALK / "commuting-zones-2020.csv"}',
                      header = true, sample_size = -1,
                      types = {{'FIPStxt': 'VARCHAR', 'CZ2020': 'VARCHAR'}})
    """).df()

    xwalk = patch_connecticut(xwalk)

    if xwalk["county_fips"].duplicated().any():
        dupes = xwalk.loc[xwalk["county_fips"].duplicated(), "county_fips"].tolist()
        raise RuntimeError(f"crosswalk repeats counties: {dupes[:10]}")
    if xwalk["cz"].isna().any():
        raise RuntimeError("crosswalk has counties with no commuting zone")

    print(f"crosswalk: {len(xwalk):,} counties -> {xwalk['cz'].nunique():,} commuting zones")
    return xwalk


def merge_counties(qcew, patents, xwalk):
    """The county-level sources joined into one county x quarter frame.

    QCEW sets the cross-section: a county is in the panel if the employment data
    covers it and the crosswalk can place it in a commuting zone. Patents are
    left-joined onto that, and a county-quarter they never reached is a genuine zero
    rather than missing -- most counties never see a patent granted.

    Contracts are absent here on purpose. They are counted at zone level, because an
    award's key repeats once per county and only the award is a contract; see
    contract_flows. They join in collapse_to_zones instead.

    QCEW areas the crosswalk cannot place are dropped and counted rather than left
    silent. What remains unplaceable after the Connecticut patch is the per-state
    "unknown county" areas, holding employment BLS could not assign anywhere, which
    no crosswalk can place; Puerto Rico and the Virgin Islands, outside the commuting
    zone system; and a handful of county codes retired mid-panel.
    """
    before = qcew["county_fips"].nunique()
    panel = qcew.merge(xwalk, on="county_fips", how="inner")
    print(f"qcew areas placed in a zone:     {panel['county_fips'].nunique():,} "
          f"of {before:,} ({before - panel['county_fips'].nunique():,} dropped)")

    panel = panel.merge(patents, on=["county_fips", "quarter"], how="left")

    # Every joined column counts something that happened, so nothing joining means
    # none of it happened: zero, not unknown. The QCEW columns are deliberately left
    # alone -- a gap there would be a real hole in the employment data, not an absence
    # of events -- except the 5417 ones, which are NULL where the industry is simply
    # not present in the county.
    counted = ["Patents_Granted", "Employment_Total_5417", "Wages_Total_5417",
               "Estabs_Total_5417", "Suppressed_5417"]
    panel[counted] = panel[counted].fillna(0)

    # Zones whose employment steps at a county recode are dropped. QCEW reports the
    # retired code, no crosswalk can place it, so the join discards that ground while
    # the codes that took it over join later -- Anchorage gains 3,746 jobs at 2020Q1
    # this way. Worse, where the successor is a county that reported all along, the
    # panel's shape does not change at all and only the level moves: Bedford city
    # vanishing into Bedford County lifts Lynchburg at 2014Q1 with nothing to see.
    #
    # Dropping rather than repairing: four of the seven retired codes have successors
    # inside a single zone and could be mapped exactly, but three split across two
    # zones and would need town-level weights these geographies cannot support. The ten
    # zones hold 0.226% of national employment between them, never straying outside
    # 0.21%-0.24% in any quarter, so the question is cheaper to excise than to answer.
    #
    # Connecticut survives this because patch_connecticut places its legacy codes, so
    # none of its ground is discarded and the zone total is continuous across 2024.
    successors = {s for codes in RETIRED_COUNTIES.values() for s in codes}
    broken = set(xwalk.loc[xwalk["county_fips"].isin(successors), "cz"])

    # A zone absent from the data in some quarter outright. The recode test above
    # already covers every such zone today, but this is cheap and the alternative is
    # shipping a hole in the panel.
    seen = panel.groupby("cz")["quarter"].nunique()
    broken |= set(seen[seen < panel["quarter"].nunique()].index)

    if broken:
        print(f"zones dropped, recode discontinuity: {len(broken)} "
              f"({', '.join(sorted(broken, key=int))})")
        panel = panel[~panel["cz"].isin(broken)].reset_index(drop=True)

    print(f"merged county x quarter rows:    {len(panel):,} "
          f"({panel['county_fips'].nunique():,} counties, "
          f"{panel['cz'].nunique():,} commuting zones)")
    return panel


def collapse_to_zones(counties, contracts):
    """County x quarter -> the commuting zone x quarter analysis panel.

    Every county-level column is a count, a headcount or a dollar sum, so summing
    them over a zone is the whole collapse.

    Contracts then join at zone level, having been counted there all along. Zones with
    no research contract at all come through as zeros, not as missing: in an untreated
    zone the treatment is genuinely nothing, and dropping those zones would throw away
    the comparison group the design runs on.

    Suppressed_5417 is carried up as a sum, so a zone's value counts how many of its
    county-quarter R&D cells BLS withheld. It is a data-quality column, not an outcome:
    where it is high, Employment_Total_5417 is understated by an unknown amount.
    """
    keep = [c for c in counties.columns
            if c not in ("county_fips", "cz", "cz_name", "quarter")]

    zones = (counties.groupby(["cz", "quarter"], as_index=False)[keep].sum()
                     .merge(counties[["cz", "cz_name"]].drop_duplicates("cz"),
                            on="cz", how="left"))

    before = len(zones)
    zones = zones.merge(contracts, on=["cz", "quarter"], how="left")
    if len(zones) != before:
        raise RuntimeError(
            f"the contracts join changed the row count, {before:,} to {len(zones):,} -- "
            "prep_contracts returned more than one row per zone-quarter")

    # Contracts for a zone merge_counties dropped have nowhere to land, and a left join
    # discards them without a word. Report them: they are a real part of the programme
    # that this panel cannot speak to, not a rounding difference.
    orphaned = contracts[~contracts["cz"].isin(set(zones["cz"]))]
    if len(orphaned):
        lost = int(orphaned.groupby("cz")["Cons_Cumulative_research"].max().sum())
        print(f"  contracts in dropped zones, excluded: {lost:,} "
              f"across {orphaned['cz'].nunique()} zones")

    treatment = [c for c in zones.columns if c.startswith(("Cons_", "Obs_"))]
    untreated = int(zones["Cons_Cumulative_research"].isna().sum())
    zones[treatment] = zones[treatment].fillna(0)

    print(f"zone x quarter rows:            {len(zones):,} "
          f"({zones['cz'].nunique():,} zones x {zones['quarter'].nunique()} quarters)")
    print(f"  zone-quarters with no research contract: {untreated:,}")
    return zones


def write_panel(zones, path=None):
    """Write the panel to analysis/ as a Stata file.

    quarter is written three ways, because pandas Periods have no Stata equivalent and
    the conversion belongs on Stata's side: `quarter` as the label "2015Q1", plus `year`
    and `qtr` as integers, so `xtset cz yq(year, qtr)` works without parsing anything.
    """
    path = path or (config.ANALYSIS / "cz_quarter.dta")

    out = zones.sort_values(["cz", "quarter"]).reset_index(drop=True)
    out["year"] = out["quarter"].dt.year.astype("int16")
    out["qtr"] = out["quarter"].dt.quarter.astype("int8")
    out["quarter"] = out["quarter"].astype(str)

    # cz stays a string because it is an identifier, not a quantity, and reading it as
    # one is what makes the crosswalk join exact. CZ2020 ids carry no leading zeros to
    # lose -- they run "1" to "598", unpadded -- so this costs nothing either way;
    # destring it in Stata if the estimator wants a numeric panel id.
    out["cz"] = out["cz"].astype(str)

    lead = ["cz", "cz_name", "quarter", "year", "qtr"]
    out = out[lead + [c for c in out.columns if c not in lead]]

    # version=118 for UTF-8, which 117 and below cannot store. Every column name is
    # already inside Stata's 32-character limit.
    out.to_stata(path, write_index=False, version=118)
    print(f"wrote {path.relative_to(config.REPO)}: {len(out):,} rows x {out.shape[1]} columns "
          f"({path.stat().st_size / 1e6:.1f} MB)")
    return out


def run():
    """Build the commuting zone x quarter panel and write it to analysis/."""
    con = connect()

    xwalk = cz_crosswalk(con)
    counties = merge_counties(prep_qcew(con), prep_patents(con), xwalk)
    zones = collapse_to_zones(counties, prep_contracts(con, xwalk))

    return write_panel(zones)


def prep_qcew(con=None):
    """County x quarter QCEW outcomes, as a pandas DataFrame.

    Employment, wages and establishments: for the whole county economy,
    and for scientific research and development services alone. The _5417 suffix
    marks the R&D employment.

    Why only totals, and no split by employer type (private v gov). Outside the county totals, 
    BLS
    withholds any cell covering too few employers, publishing it as a zero with a
    withheld flag rather than as missing. Government research is withheld almost
    everywhere -- in Dane County in 2015 the state government's figures for
    educational services, professional services and health care are all withheld,
    so the university's employment exists only inside the county's all-employer
    total and cannot be separated out. A government research column would therefore
    be near-empty by construction, so it is not built.

    The published file stacks every level of industry detail on top of each other,
    so agglvl_code has to be pinned or the same employment is counted several times:
    70 is the county total across all employers, 76 is the county by 4-digit
    industry.

    The county total is BLS's own and needs no assembling. The 5417 figure has to be
    summed across employer types, since BLS publishes no total for it, which means
    withheld cells enter as zero and the industry total is understated.
    Suppressed_5417 counts those cells so the understatement is visible.
    """
    con = con or connect()

    emp = "(month1_emplvl + month2_emplvl + month3_emplvl) / 3.0"
    qcew = con.sql(f"""
        SELECT
            area_fips     AS county_fips,
            year::INTEGER AS year,
            qtr::INTEGER  AS qtr,

            -- Whole county economy, every employer type, as BLS publishes it.
            sum(CASE WHEN agglvl_code = '70' THEN {emp} END)               AS Employment_Total,
            sum(CASE WHEN agglvl_code = '70' THEN total_qtrly_wages END)   AS Wages_Total,
            sum(CASE WHEN agglvl_code = '70' THEN qtrly_estabs END)        AS Estabs_Total,

            -- Scientific research and development services, summed over employer types.
            sum(CASE WHEN agglvl_code = '76' THEN {emp} END)               AS Employment_Total_5417,
            sum(CASE WHEN agglvl_code = '76' THEN total_qtrly_wages END)   AS Wages_Total_5417,
            sum(CASE WHEN agglvl_code = '76' THEN qtrly_estabs END)        AS Estabs_Total_5417,

            sum(CASE WHEN agglvl_code = '76' AND disclosure_code = 'N'
                     THEN 1 ELSE 0 END)                                    AS Suppressed_5417

        FROM '{config.QCEW_RAW / "qcew_*.parquet"}'
        WHERE (agglvl_code = '70' AND industry_code = '10'   AND own_code = '0')
           OR (agglvl_code = '76' AND industry_code = '5417')
        GROUP BY county_fips, year, qtr
    """).df()

    # Built from strings rather than PeriodIndex(year=, quarter=), which pandas 2 removed.
    qcew["quarter"] = pd.PeriodIndex(
        qcew["year"].astype(str) + "Q" + qcew["qtr"].astype(str), freq="Q")
    qcew = qcew[qcew["quarter"].isin(quarter_index())].drop(columns=["year", "qtr"])

    print(f"qcew county x quarter rows:     {len(qcew):,} "
          f"({qcew['county_fips'].nunique():,} areas)")
    return qcew


def prep_patents(con=None):
    """County x quarter counts of granted utility patents, as a pandas DataFrame.

    Cleaning steps:

      - utility patents only, and not withdrawn
      - the FIRST-NAMED inventor only (inventor_sequence = 0), which attributes the
        whole patent to one county. Co-inventors elsewhere contribute nothing, so a
        patent is never split across counties and never double counted
      - US inventors only, and a county must be known
      - dated by GRANT date, not application date

    Output is one row per county x quarter that has
    at least one patent; quarters with none are filled in by the merge onto the
    crosswalk spine.
    """
    con = con or connect()
    raw = config.PATENTS_RAW

    con.execute(f"""
        CREATE OR REPLACE TEMP VIEW _patent_counties AS
        SELECT
            loc.state_fips || loc.county_fips       AS county_fips,
            date_trunc('quarter', pat.patent_date)  AS quarter
        FROM read_csv('{raw / "g_patent.tsv"}', delim = '\t', header = true,
                      sample_size = -1,
                      types = {{'patent_id': 'VARCHAR', 'patent_date': 'DATE',
                                'withdrawn': 'VARCHAR'}}) AS pat
        JOIN read_csv('{raw / "g_inventor_disambiguated.tsv"}', delim = '\t',
                      header = true, sample_size = -1,
                      types = {{'patent_id': 'VARCHAR', 'inventor_sequence': 'VARCHAR',
                                'location_id': 'VARCHAR'}}) AS inv
             USING (patent_id)
        JOIN read_csv('{raw / "g_location_disambiguated.tsv"}', delim = '\t',
                      header = true, sample_size = -1,
                      types = {{'location_id': 'VARCHAR', 'state_fips': 'VARCHAR',
                                'county_fips': 'VARCHAR'}}) AS loc
             USING (location_id)
        WHERE pat.patent_type = 'utility'
          AND pat.withdrawn = '0'
          AND inv.inventor_sequence = '0'
          AND loc.disambig_country = 'US'
          AND loc.county_fips IS NOT NULL
          AND pat.patent_date BETWEEN DATE '{PANEL_START}' AND DATE '{PANEL_END}'
    """)

    patents = con.sql("""
        SELECT county_fips, quarter, count(*) AS Patents_Granted
        FROM _patent_counties
        GROUP BY county_fips, quarter
    """).df()

    patents = patents.assign(quarter=pd.PeriodIndex(patents["quarter"], freq="Q"))
    print(f"patents granted in panel:       {int(patents['Patents_Granted'].sum()):,}")
    print(f"county x quarter rows:          {len(patents):,} "
          f"({patents['county_fips'].nunique():,} counties)")
    return patents


def prep_contracts(con=None, xwalk=None):
    """Zone x quarter contract treatment measures, as a pandas DataFrame.

    Twelve measure columns: the three in `accumulate` for each of basic, applied
    and development, plus their research total. Returns a balanced frame over
    every quarter of the panel for every zone that has a research contract.

    This is the one input that arrives already at zone level. The others are county
    level and are collapsed by collapse_to_zones, which is also where this joins.
    """
    con = con or connect()
    xwalk = cz_crosswalk(con) if xwalk is None else xwalk

    flows = contract_flows(con, xwalk).df()
    quarters = quarter_index()

    kept = flows[["won", "started", "ended"]].sum()
    print(f"research contracts kept:         {int(kept['started']):,}")

    panel = accumulate(flows, quarters)
    print(f"contract zone x quarter rows:   {len(panel):,} "
          f"({panel['cz'].nunique():,} zones x {len(quarters)} quarters)")
    return panel
