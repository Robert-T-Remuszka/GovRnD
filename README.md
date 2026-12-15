# Basic Research, Applied Research, and Growth

# Replication
The file ```main.py``` in the ```code``` folder dictates the run order for the full project. All you have to do to replicate the paper is run 
```main.py```. We are planning to ship the replication package on Zenodo with the following directory structure:

```
.
├── README.md
├── LICENSE
├── code/
│   ├── main.py                 Runs the full pipeline, in order
│   ├── config.py               Project paths and constants
│   ├── make_transactions.py    USASpending API -> one parquet per fiscal year
│   ├── make_contracts.py       Transactions -> one row per contract
│   └── make_cz_year.py         Contracts -> commuting-zone panel
├── xwalk/                      Geographic and classification crosswalks
│   ├── commuting-zones-2020.csv
│   └── psc_codes.xlsx
└── analysis/                   Analysis files. Shipped, so the paper can be
                                reproduced without re-downloading anything.
```
The shipped package, as you can see will include our analysis and crosswalk files. A replicator could clone this repo from GitHub but they would not have any data files present, only code. Running ```python  code/main.py --scratch``` rebuilds `analysis/` from scratch by pulling the raw data from the USASpending API. This is not recommended as it takes time, requires space, and all the code that processes the raw
data and outputs the analysis files is included here in replication: `make_transactions.py, make_contracts.py,` and `make_cz_year.py`. 

If you do choose to run the full data pipeline, `main.py` will create a `data/` directory inside the
project directory with the following structure:
```
data/
├── raw/              One parquet per fiscal year: one row per transaction, pruned
│                     columns. The downloaded zip and the CSVs inside it pass through
│                     here and are deleted as soon as the parquet is written.
├── awards/           One row per contract, instead of per transaction
└── manifest/         Records which vintage of the source data was pulled
```

`make_transactions.py` asks USASpending's custom download endpoint to build a file to
order from the live database, rather than reading their pre-built monthly archives. That
returns only the columns we need instead of all 297, and it reflects the corrections
they have applied since the archives were generated. The trade-off is that each year is
built on request and so waits in their queue: budget roughly an hour per year, mostly
spent waiting, and run it as a batch job rather than interactively. Their bulk data
begins at **FY2007**, so that is where the panel starts.

**NB.** USASpending revises its historical data, so a rebuild may not reproduce the
shipped `analysis/` files exactly. The `manifest/` directory records the vintage we
used: one shard per fiscal year, holding the columns requested, the date range, the row
count the API reported and the row count actually written.