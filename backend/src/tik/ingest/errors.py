"""What every step of an import raises when it can't go on."""


class ImportError_(RuntimeError):
    """The import can't proceed; the message says why and what to do."""
