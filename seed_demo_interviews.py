"""Seed the database with the demo interviews in examples/demo_interviews.json.

    python seed_demo_interviews.py --dry-run   # show what would be added
    python seed_demo_interviews.py             # add the interviews missing from the DB
    python seed_demo_interviews.py --export    # rewrite the file from the local DB (maintainers)

Completed interviews with fictitious data, already reviewed, so criticality, filters, the
Clients page and Solution Design can be tried at once. Only interviews whose company +
target system are not in the database yet are added: nothing is changed or deleted, and
the script can be run more than once. Owner and chat id are not in the file, so the
interviews appear in the admin dashboard but not in anyone's chat history.
"""
import argparse
import sys
from pathlib import Path

import example_interviews

DEMO_FILE = Path(__file__).resolve().parent / "examples" / "demo_interviews.json"
DESCRIPTION = "Demo onboarding interviews (fictitious data). Import: python seed_demo_interviews.py"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", help="only show what would be added")
    group.add_argument("--export", action="store_true", help="rewrite the file from the local DB")
    args = parser.parse_args(argv)
    command = "export" if args.export else "import"
    return example_interviews.run(command, DEMO_FILE, dry_run=args.dry_run, description=DESCRIPTION)


if __name__ == "__main__":
    sys.exit(main())
