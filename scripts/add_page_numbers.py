#!/usr/bin/env python3
"""Add page numbers to PDFs and Visio drawings that were loaded before Sauron kept them.

Run inside the Sauron container: python -m scripts.add_page_numbers [--apply]
Uses the stored originals. Asks no model, and changes nothing without --apply.
"""
import argparse
import asyncio
import json
import sys


async def run(apply):
    from src.db.metadata import MetadataStore
    from src.ingestion.page_numbers import fill_page_numbers
    from src.retrieval.vector_store import VectorStore
    metadata = MetadataStore()
    await metadata.init()
    try:
        reports = await fill_page_numbers(metadata, VectorStore(), apply=apply)
    finally:
        await metadata.engine.dispose()
    print(json.dumps(reports, indent=2) if reports else "Every loaded PDF and drawing already has its pages.")
    return any(r["status"].startswith(("no stored", "original could")) for r in reports)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Store the pages; without it, only report what would change")
    sys.exit(asyncio.run(run(parser.parse_args().apply)))
