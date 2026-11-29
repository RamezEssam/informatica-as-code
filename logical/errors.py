class UnsupportedSqlError(ValueError):
    """The SQL uses a construct that cannot be expressed faithfully in a
    PowerCenter mapping.  Raised instead of emitting a mapping that would
    silently compute something different from the query."""


class InvalidSqlError(ValueError):
    """The SQL is not valid against the source catalog (unknown table or
    column, column neither grouped nor aggregated, ...)."""
