"""Set up the project paths. Users should never hardcode a path."""
from pathlib import Path

# Fetch file paths in a system independent manner
REPO         = Path(__file__).resolve().parents[1]     # The project-level directory
DATA         = REPO / "data"                           # The data folder for the project. Not git tracked
RAW          = DATA / "raw"                            # Where we are going to put zips and transfer them to parquet files
TRANSACTIONS = DATA / "transactions"                   # an observation in the raw data is a tranasction x date
AWARDS       = DATA / "awards"                         # transactions can be collapsed to the award level
ANALYSIS     = REPO / "analysis"                       # our cleaned analysis files, see README.md for why analysis folder is repo level
XWALK        = REPO / "xwalk"                          # geographic crosswalks
MANIFEST     = DATA / "manifest"                       # a place to record meta-data on which version of the data was pulled


# CONFIGURATION FUNCTIONS
def ensure_dirs(scratch=False):
    """Create the project's data directories if they don't exist. If you are building the data from scratch
    then additional repos are created. Not recommended, see README"""
    dirs = (ANALYSIS, XWALK) + ((DATA, RAW, TRANSACTIONS, AWARDS, MANIFEST) if scratch else ()) # Outer parentheses make sure the boolean condition only applies to second tuple
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)