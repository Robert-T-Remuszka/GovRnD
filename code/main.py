"""Build all inputs that the paper/slides rely on.

RUN ORDER: This file runs other files. It does so in the following
order. You just have to run this main.py file. See README
0. config.py
1. make_transactions.py
2. make_contracts.py
3. make_patents.py
4. make_qcew.py
5. make_cz_quarter.py
"""
import argparse

import config
import make_transactions
import make_contracts
import make_patents
import make_qcew
import make_cz_quarter

def main():

    # argparse builds the command lineinterface. 
    parser = argparse.ArgumentParser(
        description=__doc__,                                   # Pass the docstring at the top as the main documentation of interface
        formatter_class=argparse.RawDescriptionHelpFormatter,  # Format that documentation just as it appears here
        )
    parser.add_argument(                                          # Allow the user to build the data from --scratch
        "--scratch",
        action="store_true",                                      # Just says that this pure switch functionality, specifying --scratch says build from scratch = True
        help="Rebuild the analysis files from USA Spending API."  # Describe the functionality in the documentation.
    )

    # Returns a 'Namespace' object. One of that object's attributes is scratch, which is defaulted to False.
    args = parser.parse_args()

    # Ensure that user has all necessary folders created
    config.ensure_dirs(scratch=args.scratch)

    # Build import data from USA Spending and clean it into our analysis files if user wants
    if args.scratch:
        # Patent data needs a personal API key, so stop early if the user has not supplied one
        config.ensure_credentials()
        # TODO: uncomment each as the module gets its run() function.
        make_transactions.run()
        make_contracts.run()
        make_patents.run()
        make_qcew.run()
        # make_cz_quarter.run()
    elif not any(config.ANALYSIS.iterdir()):
        # Replicators who cloned the git repo, and did not specify scratch have an
        # empty analysis file. They must download the official replication file (non-empty analysis/)
        # or build from scratch (not recommended)
        raise SystemExit(
            "analysis/ is empty. Either download the official replication "
            "package, or run `python code/main.py --scratch` to rebuild it (not recommended, see README)."
        )

    # To-Do: populate make_contracts and make_cz_quarter with code and run the baseline DiD design.

if __name__ == "__main__":
    main()

