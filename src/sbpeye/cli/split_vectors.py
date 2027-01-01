"""Offline conversion of the legacy shared collection, before application startup."""
from pathlib import Path
from tempfile import TemporaryDirectory

import chromadb
import click

from ..env import DATA_ROOT
from ..storage_preflight import require_exclusive_store
from ..vector_store import (
    CIRCULAR_FILTER, EF_SEARCH, LAW_FILTER, SPLIT_DIR, create_split, load_split, pages, stores,
)


def _copy(source, target, where, batch_size):
    expected = set()
    fields = ["documents", "metadatas", "embeddings"]
    while True:
        page = source.get(where=where, limit=batch_size, offset=len(expected), include=fields)
        ids = page["ids"]
        if not ids:
            return expected
        if expected.intersection(ids) or len(set(ids)) != len(ids):
            raise ValueError("Repeated chunk IDs during migration")
        target.add(ids=ids, **{field: page[field] for field in fields})
        expected.update(ids)
        click.echo(f"{target.name}: {len(expected)} chunks")


def migrate(root: Path, batch_size=3000):
    destination = root / SPLIT_DIR
    if destination.exists():
        raise ValueError(f"{destination} already exists. Refusing to overwrite it.")
    if not (root / "chroma.sqlite3").is_file():
        raise ValueError("No shared Chroma store found")
    require_exclusive_store(root)
    with TemporaryDirectory(dir=root, prefix=".staging-") as temp:
        staged = Path(temp) / SPLIT_DIR
        with chromadb.PersistentClient(path=str(root)) as old:
            source = old.get_collection("circulars", embedding_function=None)
            if source.configuration["hnsw"]["space"] != "l2":
                raise ValueError("Expected the original squared L2 index")
            with chromadb.PersistentClient(path=str(staged)) as new:
                target = create_split(new)
                size = min(batch_size, new.get_max_batch_size())
                circulars = _copy(source, target.circulars, CIRCULAR_FILTER, size)
                laws = _copy(source, target.laws, LAW_FILTER, size)
                if circulars & laws or len(circulars | laws) != source.count():
                    raise ValueError("Ambiguous or unclassified chunks. Shared index remains active.")

        # Reopen the persisted collections before the single same-filesystem cutover.
        with chromadb.PersistentClient(path=str(staged)) as check:
            for store, expected in zip(stores(load_split(check)), (circulars, laws), strict=True):
                actual = {key for page in pages(store, limit=size, include=[]) for key in page["ids"]}
                if actual != expected or store.configuration["hnsw"]["ef_search"] != EF_SEARCH:
                    raise ValueError(f"Failed to verify {store.name}. Shared index remains active.")
        staged.rename(destination)


@click.command("split-vectors")
def split_vectors():
    """Copy stored embeddings into separate circular and law collections. Stop SBPEye first."""
    try:
        migrate(DATA_ROOT / "chroma_db")
    except (ValueError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo("Activated split collections. The original shared store is retained.")
