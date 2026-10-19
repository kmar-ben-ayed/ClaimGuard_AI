"""Seed only the active ruleset; does not import claims or ground truth."""

from sqlalchemy.engine import Engine

from db.backfill import (
    BACKEND_ROOT,
    _ensure_initial_ruleset,
    _ruleset_snapshot,
)


def seed_ruleset(engine: Engine, backend_root=BACKEND_ROOT) -> None:
    content_hash, content = _ruleset_snapshot(backend_root)
    with engine.begin() as connection:
        _ensure_initial_ruleset(connection, content_hash, content)


def main() -> None:
    from db.session import engine

    seed_ruleset(engine)
    print("Active ruleset is ready. Claims and ground truth were not imported.")


if __name__ == "__main__":
    main()
