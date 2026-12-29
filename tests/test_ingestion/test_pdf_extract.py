from src.ingestion.pdf_extract import normalize_grid
from src.ingestion.tabular import SheetGrid


def test_normalize_grid_drops_empty_rows_cols_and_fills_none():
    raw = [
        ["Grade", "Over 2", None, ""],
        [None, None, None, None],          # fully-empty row -> dropped
        ["O-1", "3998.40", None, ""],
    ]
    grid = normalize_grid(raw, sheet_name="p1_table1")
    assert isinstance(grid, SheetGrid)
    assert grid.sheet_name == "p1_table1"
    assert grid.rows == [["Grade", "Over 2"], ["O-1", "3998.40"]]


from src.ingestion.pdf_extract import grid_width_consistent


def test_grid_width_consistent_detects_ragged_data():
    good = SheetGrid("t", [["Grade", "A", "B"], ["O-1", "1", "2"], ["E-1", "3", "4"]])
    bad = SheetGrid("t", [["Grade", "A", "B"], ["O-1", "1"], ["E-1", "3", "4", "5"]])
    assert grid_width_consistent(good) is True
    assert grid_width_consistent(bad) is False


def test_grid_width_consistent_trivially_true_for_tiny_grid():
    assert grid_width_consistent(SheetGrid("t", [["only one row"]])) is True
