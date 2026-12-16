"""Set up the project paths and credentials. Users should never hardcode a path."""
from pathlib import Path

# Fetch file paths in a system independent manner
CODE         = Path(__file__).resolve().parent         # Where this file and config_local.py live
REPO         = Path(__file__).resolve().parents[1]     # The project-level directory
DATA         = REPO / "data"                           # The data folder for the project. Not git tracked
RAW          = DATA / "raw"                            # One parquet per fiscal year, an observation is a transaction x date. Zips and CSVs pass through here and are deleted
AWARDS       = DATA / "awards"                         # transactions can be collapsed to the award level
ANALYSIS     = REPO / "analysis"                       # our cleaned analysis files, see README.md for why analysis folder is repo level
XWALK        = REPO / "xwalk"                          # geographic crosswalks
MANIFEST     = DATA / "manifest"                       # a place to record meta-data on which version of the data was pulled
QCEW_RAW     = DATA / "qcew_raw"                        # BLS QCEW county files as downloaded, make_qcew.py fetches here
PATENTS_RAW  = DATA / "patents_raw"                     # PatentsView tables as downloaded, make_patents.py fetches here
CONFIG_LOCAL = CODE / "config_local.py"                # The user's own API keys. Written by write_config_local, never git tracked


# CONFIGURATION FUNCTIONS
def ensure_dirs(scratch=False):
    """Create the project's data directories if they don't exist. If you are building the data from scratch
    then additional repos are created. Not recommended, see README"""
    dirs = (ANALYSIS, XWALK) + ((DATA, RAW, AWARDS, MANIFEST, QCEW_RAW, PATENTS_RAW) if scratch else ()) # Outer parentheses make sure the boolean condition only applies to second tuple
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)

def write_config_local(placeholder):
    """Write config_local.py with a placeholder standing in for each API key the project needs.

    The project directory is shared with the group, so the file is made readable only by its
    owner. Only call this when config_local.py does not exist, it would otherwise discard
    whatever the user had already put there."""
    CONFIG_LOCAL.write_text(f'''"""Your personal API keys. Not tracked by git, see .gitignore.

Replace each placeholder below with your own key, then run main.py again. To get a USPTO
Open Data Portal key, create a USPTO.gov account, verify your identity through ID.me, then
activate the key at https://data.uspto.gov/apikey
"""
USPTO_API_KEY = "{placeholder}"
''')
    CONFIG_LOCAL.chmod(0o600)

def ensure_credentials():
    """Stop until the user has pasted their API keys into config_local.py.

    Patent data comes from the USPTO Open Data Portal, which issues each user a personal API
    key. Keeping it in config_local.py is what keeps it out of the repository. config_local is
    imported inside this function rather than at the top of the module so that a user who has
    no credentials yet still gets the message below instead of an ImportError."""
    placeholder = "PASTE KEY HERE"

    if not CONFIG_LOCAL.exists():
        write_config_local(placeholder)
        raise SystemExit(
            f"Created {CONFIG_LOCAL}\n"
            "Paste your API keys into that file, then run main.py again."
        )

    import config_local
    key = getattr(config_local, "USPTO_API_KEY", "").strip()  # Absent or blank counts as unfilled, same as the placeholder
    if not key or key == placeholder:
        raise SystemExit(
            f"{CONFIG_LOCAL} is still missing a key.\n"
            "Paste your API keys into that file, then run main.py again."
        )
