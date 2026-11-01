"""Extensible, artifact-backed analysis panels and views."""

from silisocs.analysis.charts import bar_figure, line_figure, table
from silisocs.analysis.inputs import (
    ContentIndex,
    Event,
    EventFrame,
    ProbeEvent,
    backend_choices,
    content_index,
    event_frame,
    probe_frame,
)
from silisocs.analysis.panel import (
    Control,
    Figure,
    Grid,
    Html,
    Markdown,
    Panel,
    Table,
    get_panel,
    list_panels,
    register_panel,
)

__all__ = [
    "ContentIndex",
    "Control",
    "Event",
    "EventFrame",
    "Figure",
    "Grid",
    "Html",
    "Markdown",
    "Panel",
    "ProbeEvent",
    "Table",
    "backend_choices",
    "bar_figure",
    "content_index",
    "event_frame",
    "get_panel",
    "line_figure",
    "list_panels",
    "probe_frame",
    "register_panel",
    "table",
]
