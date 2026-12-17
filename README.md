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
│   ├── make_patents.py         USPTO Open Data Portal -> PatentsView tables
│   ├── make_qcew.py            BLS QCEW -> one parquet per year
│   └── make_cz_quarter.py      Contracts -> commuting-zone x quarter panel
├── xwalk/                      Geographic and classification crosswalks
│   ├── commuting-zones-2020.csv
│   └── psc_codes.xlsx
└── analysis/                   Analysis files. Shipped, so the paper can be
                                reproduced without re-downloading anything.
```
The shipped package, as you can see will include our analysis and crosswalk files. A replicator could clone this repo from GitHub but they would not have any data files present, only code. Running ```python  code/main.py --scratch``` rebuilds `analysis/` from scratch by pulling the raw data from the USASpending API. This is not recommended as it takes time, requires space, and all the code that processes the raw
data and outputs the analysis files is included here in replication: `make_transactions.py, make_contracts.py, make_patents.py, make_qcew.py,` and `make_cz_quarter.py`. 

# API credentials

`--scratch` needs a USPTO Open Data Portal API key, because the patent tables are only
available through their bulk API. The first time you run it, `main.py` writes
`code/config_local.py` and stops, telling you to fill it in. Paste your key into that
file and run again. It is never tracked by git, so a key cannot be committed by accident.

To get a key, create a USPTO.gov account, verify your identity through ID.me, then
activate the key at <https://data.uspto.gov/apikey>. The USASpending and QCEW downloads
need no credentials.

If you do choose to run the full data pipeline, `main.py` will create a `data/` directory inside the
project directory with the following structure:
```
data/
├── raw/              One parquet per fiscal year: one row per transaction, pruned
│                     columns. The downloaded zip and the CSVs inside it pass through
│                     here and are deleted as soon as the parquet is written.
├── awards/           One row per contract, instead of per transaction
├── patents_raw/      PatentsView tables as downloaded, about 3.4 GB of .tsv. The zips
│                     pass through here and are deleted once extracted.
├── qcew_raw/         BLS QCEW county files as downloaded
└── manifest/         Records which vintage of the source data was pulled
```

`make_transactions.py` asks USASpending's custom download endpoint to build a file
from the live database. That
returns only the columns we need instead of all 297. Their bulk data
begins at **FY2007**, so that is where the panel starts.

`make_patents.py` downloads three tables from the USPTO Open Data Portal's bulk API:
`g_patent`, `g_inventor_disambiguated` and `g_location_disambiguated`. A table already present in
`data/patents_raw/` is skipped rather than re-fetched, so whatever is on disk stays the
vintage; PatentsView reissues quarterly, and the manifest records which release each file
came from.

**NB.** USASpending revises its historical data, so a rebuild may not reproduce the
shipped `analysis/` files exactly. The `manifest/` directory records the vintage we
used: one shard per fiscal year, holding the columns requested, the date range, the row
count the API reported and the row count actually written.