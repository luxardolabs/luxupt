"""What a page may say about an exception."""

from sqlalchemy.exc import OperationalError, SQLAlchemyError


def shown_error(exc: Exception) -> str:
    """The exception's own text, or a plain sentence for a database error.

    A database error's text is the SQL statement, which means nothing to the reader and names
    tables and columns. The log has the whole of it.
    """
    if isinstance(exc, OperationalError) and "locked" in str(exc):
        return "The database is busy. Try again in a minute."
    if isinstance(exc, SQLAlchemyError):
        return "The database refused it. The details are in the log."
    return str(exc) or type(exc).__name__
