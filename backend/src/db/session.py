import os
from pathlib import Path
from dotenv import load_dotenv

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# Same convention as api_app/main.py: read backend/.env (real environment variables still win).
_BACKEND_ROOT = Path(__file__).resolve().parents[2]
# load_dotenv(_BACKEND_ROOT / ".env.local", override=False)
load_dotenv(_BACKEND_ROOT / ".env", override=False)

engine = create_engine(os.environ["DATABASE_URL"], pool_pre_ping=True,connect_args={"connect_timeout": 5})
SessionLocal = sessionmaker(engine, expire_on_commit=False)


def get_db():                         # FastAPI dependency: one session per request
    with SessionLocal() as session:
        yield session