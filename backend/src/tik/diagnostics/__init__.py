"""Masked diagnostics: what tik may keep about a file it failed to read, with every name and
number hidden (see `mask.py` for the rules, and
docs/plan/19-feedback-and-error-log.md)."""

from tik.diagnostics.gap import gap_band
from tik.diagnostics.grid_reader import read_grid
from tik.diagnostics.json_reader import read_json
from tik.diagnostics.location import (
    GridLocation,
    JsonLocation,
    Location,
    PdfLocation,
    XmlLocation,
)
from tik.diagnostics.mask import mask_text, vocabulary
from tik.diagnostics.pdf_reader import read_pdf
from tik.diagnostics.trace import scrub
from tik.diagnostics.xml_reader import read_xml

__all__ = [
    "GridLocation",
    "JsonLocation",
    "Location",
    "PdfLocation",
    "XmlLocation",
    "gap_band",
    "mask_text",
    "read_grid",
    "read_json",
    "read_pdf",
    "read_xml",
    "scrub",
    "vocabulary",
]
