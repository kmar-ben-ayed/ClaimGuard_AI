import os
import stat
from pathlib import Path


def restrict_storage_file(path: Path) -> None:
    """Best-effort owner read/write permissions for local SQLite files.

    Windows ACLs and cloud volume encryption remain deployment responsibilities.
    """
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        # The database remains usable when the host filesystem does not expose
        # POSIX-style mode bits; deployment controls must then provide isolation.
        return
