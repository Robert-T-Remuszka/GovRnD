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
│   ├── make_transactions.py    USASpending archives -> column-pruned parquet
│   ├── make_awards.py          Transactions -> one row per contract
│   └── make_cz_year.py           Awards -> commuting-zone panel
├── xwalk/                      Geographic and classification crosswalks
│   ├── commuting-zones-2020.csv
│   └── psc_codes.xlsx
└── analysis/                   Analysis files. Shipped, so the paper can be
                                reproduced without re-downloading anything.
```
The shipped package, as you can see will include our analysis and crosswalk files. A replicator could clone this repo from GitHub but they would not have any data files present, only code. Running ```python  code/main.py --scratch``` rebuilds `analysis/` from scratch by pulling the raw data from the USASpending API. This is not recommended as it takes time, requires space, and all the code that processes the raw
data and outputs the analysis files is included here in replication: `make_transactions.py, make_awards.py,` and `make_cz_year.py`. 

If you do choose to run the full data pipeline, `main.py` will create a `data/` directory inside the
project directory with the following structure:
```
data/
├── raw/              Downloaded archives. Converted to parquet and deleted after conversion.
├── transactions/     One row per transaction, pruned columns, by fiscal year
├── awards/           One row per contract, instead of per transaction
└── manifest/         Records which vintage of the source data was pulled
```

**NB.** USASpending revises its historical data, so a rebuild may not reproduce the
shipped `analysis/` files exactly. The `manifest/` directory records the vintage we used.