"""Compare src/db/models.py with the REAL database (schema "app"). Throwaway/dev tool.

Put it in backend/ and run from backend/:

    .\\.venv\\Scripts\\python.exe check_models.py

Reads DATABASE_URL through src/db/session.py (backend/.env). Read-only: it only inspects the catalog.
Checks: every table has a model and vice versa; every column exists on both sides; NOT NULL agrees.
It does NOT compare column types or constraints in detail: run gate7_check.py-style inserts for that.
"""
import sys
import warnings

from sqlalchemy import inspect

from src.db import models  # noqa: F401  (importing registers every model class on Base.metadata)
from src.db.base import Base
from src.db.session import engine

warnings.filterwarnings("ignore", message="Did not recognize type")   # citext is unknown to SQLAlchemy: harmless

SCHEMA = "app"
insp = inspect(engine)

db_tables = set(insp.get_table_names(schema=SCHEMA))
model_tables = {t.name for t in Base.metadata.tables.values() if t.schema == SCHEMA}

problems = 0
only_db = sorted(db_tables - model_tables)
only_model = sorted(model_tables - db_tables)
print(f"tables in the DB:   {len(db_tables)}")
print(f"tables with a model: {len(model_tables)}")
if only_db:
    problems += len(only_db)
    print("  NO MODEL for DB table(s):", ", ".join(only_db))
if only_model:
    problems += len(only_model)
    print("  NO DB TABLE for model(s):", ", ".join(only_model))

for name in sorted(db_tables & model_tables):
    table = Base.metadata.tables[f"{SCHEMA}.{name}"]
    db_cols = {c["name"]: c for c in insp.get_columns(name, schema=SCHEMA)}
    model_cols = {c.name: c for c in table.columns}

    issues = []
    for col in sorted(set(db_cols) - set(model_cols)):
        issues.append(f"column '{col}' exists in the DB but not in the model")
    for col in sorted(set(model_cols) - set(db_cols)):
        issues.append(f"column '{col}' exists in the model but not in the DB")
    for col in sorted(set(db_cols) & set(model_cols)):
        db_nullable = db_cols[col]["nullable"]
        model_nullable = model_cols[col].nullable
        if db_nullable != model_nullable and not model_cols[col].primary_key:
            issues.append(f"column '{col}': DB nullable={db_nullable} but model nullable={model_nullable}")

    if issues:
        problems += len(issues)
        print(f"\n[X] {name}")
        for issue in issues:
            print("   -", issue)
    else:
        print(f"[ok] {name}  ({len(model_cols)} columns)")

print()
if problems:
    print(f"{problems} problem(s) found.")
    sys.exit(1)
print("All DB tables have a model and every column matches.")
