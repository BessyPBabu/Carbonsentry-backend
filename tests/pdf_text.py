"""Read the text out of PDFExporter flowables, for assertions in report tests.

Table cells and section headings are Paragraphs nested in Tables, so the text
has to be collected recursively. Colour/bold markup is stripped; XML escapes
(&amp;, &lt;) are kept as they appear in the PDF source.
"""
import re

_TAG = re.compile(r"<[^>]+>")


def _cell_text(cell):
    if hasattr(cell, "text"):
        return _TAG.sub("", cell.text)
    return str(cell)


def flowable_texts(elements):
    """Every text in the flowables, table cells included, in document order."""
    out = []
    for e in elements:
        if isinstance(e, (list, tuple)):
            out.extend(flowable_texts(e))
        elif hasattr(e, "_cellvalues"):
            for row in e._cellvalues:
                for cell in row:
                    out.extend(flowable_texts(cell) if isinstance(cell, (list, tuple)) else [_cell_text(cell)])
        elif hasattr(e, "text"):
            out.append(_cell_text(e))
    return out


def table_rows(elements):
    """The rows of every table, each as a list of cell texts."""
    return [
        [_cell_text(cell) for cell in row]
        for e in elements if hasattr(e, "_cellvalues")
        for row in e._cellvalues
    ]
