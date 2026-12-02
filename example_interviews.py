"""Example interviews to share with the team: export from the local DB, optional import.

    python example_interviews.py import --dry-run   # show what would be added
    python example_interviews.py import             # add the examples missing from the DB
    python example_interviews.py export             # rewrite the file from the local DB

Import only adds interviews whose company + target system are not in the database yet:
it never changes or deletes existing records and can be run more than once.
The file has no owner or chat id: those identify a person and a local Chainlit thread.
"""
import argparse
import json
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

EXAMPLES_FILE = Path(__file__).resolve().parent / "examples" / "interviews.json"

# Shared fields; owner and thread_id are left out on purpose.
FIELDS = (
    "company", "target_system", "system_type",
    "collected_data_original", "collected_data_english",
    "completeness_score", "criticality_score", "suggested_criticality",
    "answer_review", "created_at",
)
SCORES = ("completeness_score", "criticality_score", "suggested_criticality")


def _key(company, target_system):
    return ((company or "").strip().lower(), (target_system or "").strip().lower())


def to_record(session):
    record = {}
    for field in FIELDS:
        value = getattr(session, field)
        if isinstance(value, Decimal):
            value = float(value)
        elif isinstance(value, datetime):
            value = value.isoformat(timespec="seconds")
        record[field] = value
    return record


def from_record(record, model):
    values = {field: record.get(field) for field in FIELDS}
    if values["created_at"]:
        values["created_at"] = datetime.fromisoformat(values["created_at"])
    for field in SCORES:
        if values[field] is not None:
            values[field] = Decimal(str(values[field]))
    return model(**values)


def load_examples(path=EXAMPLES_FILE):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data["interviews"]


def import_examples(db, records, model, dry_run=False):
    """Add the records missing from the DB. Returns (added, skipped) as lists of labels."""
    existing = {_key(c, t) for c, t in db.query(model.company, model.target_system)}
    added, skipped = [], []
    for record in records:
        label = f"{record['company']} - {record['target_system']} ({record['system_type']})"
        key = _key(record["company"], record["target_system"])
        if key in existing:
            skipped.append(label)
            continue
        existing.add(key)
        added.append(label)
        if not dry_run:
            db.add(from_record(record, model))
    if not dry_run:
        db.commit()
    return added, skipped


def export_examples(db, model, path=EXAMPLES_FILE):
    sessions = db.query(model).order_by(model.company, model.target_system).all()
    records = [to_record(s) for s in sessions if s.collected_data_original or s.collected_data_english]
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "description": "Example onboarding interviews (fictitious data). Import: python example_interviews.py import",
        "interviews": records,
    }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("import", "export"))
    parser.add_argument("--dry-run", action="store_true", help="import: only show what would be added")
    args = parser.parse_args(argv)

    from database import engine, get_db
    from models import OnboardingSession
    from schema import ensure_schema

    ensure_schema(engine)  # the review and score columns must exist before importing
    with get_db() as db:
        if args.command == "export":
            records = export_examples(db, OnboardingSession)
            print(f"Exported {len(records)} interviews to {EXAMPLES_FILE}")
            return 0
        added, skipped = import_examples(db, load_examples(), OnboardingSession, dry_run=args.dry_run)
    verb = "Would add" if args.dry_run else "Added"
    print(f"{verb} {len(added)} interviews:" if added else f"{verb} 0 interviews.")
    for label in added:
        print("  +", label)
    if skipped:
        print(f"Already present, left unchanged ({len(skipped)}):")
        for label in skipped:
            print("  =", label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
