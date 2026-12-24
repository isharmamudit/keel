"""keel - a small SQL database that survives being killed."""

from .engine import Database, DatabaseError, Result
from .sql import SqlError

__version__ = "1.0.0"
__all__ = ["Database", "DatabaseError", "Result", "SqlError", "__version__"]
