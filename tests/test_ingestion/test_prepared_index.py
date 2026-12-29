"""What is stored of a document that has been read."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.ingestion.parser import ParsedDocument
from src.ingestion.pdf_extract import ExtractedPdf, ProseBlock
from src.ingestion.prepared import PreparedDocument
from src.ingestion.prepared_index import index_prepared
from src.ingestion.tabular import SheetGrid, classify_sheet

SITES = [["Site type", "Uplink"], ["Small branch", "Broadband"], ["Data center", "Fibre"], ["Sales office", "Mobile"]]


@pytest.mark.asyncio
async def test_a_pdf_table_that_could_not_be_stored_is_kept_as_text(monkeypatch):
    grids = [SheetGrid("page1_table1", SITES, row_pages=[4] * 4), SheetGrid("page2_table1", [["Port", "Use"], ["1", "Uplink"], ["2", "Spare"], ["3", "Spare"]])]

    async def one_fails(grids, *a, **k):
        return [classify_sheet(g) for g in grids], {"page2_table1"}
    monkeypatch.setattr("src.ingestion.prepared_index.ingest_grids", one_fails)
    prepared = PreparedDocument(ParsedDocument(text="", filename="guide.pdf", doc_type="pdf"))
    prepared.pdf = ExtractedPdf(prose_blocks=[ProseBlock("Each site has an uplink.", 0)], table_grids=grids)
    _, text, _ = await index_prepared(prepared, "d1", ["ops"], "", MagicMock(), AsyncMock())
    assert text == ("Each site has an uplink.\n\nSite type | Uplink\nSmall branch | Broadband\n"
                    "Data center | Fibre\nSales office | Mobile")

    from src.ingestion.page_numbers import document_passages
    passages = document_passages(prepared, text, 1024, 100)
    assert [(p.text, p.page) for p in passages] == [("Each site has an uplink.", 1), (text.split("\n\n")[1], 4)]
