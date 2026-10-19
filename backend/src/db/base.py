from datetime import datetime
from sqlalchemy import DateTime, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    # Python type -> column type. datetime MUST be timezone-aware (timestamptz).
    type_annotation_map = {datetime: DateTime(timezone=True), dict: JSONB, str: Text}