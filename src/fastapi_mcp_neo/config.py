"""Configuration errors shared by scanning and schema construction."""


class GQLMCPConfigError(ValueError):
    """The bridge configuration cannot produce the requested schema or tools."""
