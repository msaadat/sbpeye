"""Physical Chroma layout. A legacy handle always needs a corpus predicate."""
from dataclasses import dataclass
from pathlib import Path

import chromadb
from chromadb.api.models.Collection import Collection

SPLIT_DIR = "split-v1"
CIRCULAR_FILTER = {"doc_type": {"$in": ["circular", "attachment"]}}
LAW_FILTER = {"kind": "law"}
EF_SEARCH = 200


@dataclass(frozen=True)
class SplitIndex:
    circulars: Collection
    laws: Collection

    def count(self) -> int:
        return self.circulars.count() + self.laws.count()


def circular_store(index):
    return index.circulars if isinstance(index, SplitIndex) else index


def law_store(index):
    return index.laws if isinstance(index, SplitIndex) else index


def stores(index):
    return (index.circulars, index.laws) if isinstance(index, SplitIndex) else (index,)


def pages(index, *, limit, include):
    """Stream both corpora for inventory and audit, with independent offsets."""
    for store in stores(index):
        offset = 0
        while True:
            page = store.get(limit=limit, offset=offset, include=include)
            if not page["ids"]:
                break
            yield page
            offset += len(page["ids"])


def create_split(client):
    def create(name):
        return client.create_collection(
            name=name, embedding_function=None,
            configuration={"hnsw": {"space": "l2", "ef_search": EF_SEARCH}},
        )
    return SplitIndex(create("circulars"), create("laws"))


def load_split(client):
    # Never silently create an empty arm over a partially restored index.
    return SplitIndex(
        client.get_collection("circulars", embedding_function=None),
        client.get_collection("laws", embedding_function=None),
    )


def open_index(root: Path):
    split = root / SPLIT_DIR
    if not split.exists() and (root / "chroma.sqlite3").exists():
        client = chromadb.PersistentClient(path=str(root))
        return client, client.get_collection("circulars", embedding_function=None)

    existing = (split / "chroma.sqlite3").exists()
    if split.exists() and not existing:
        raise RuntimeError(f"Incomplete split vector store at {split}")
    client = chromadb.PersistentClient(path=str(split))
    try:
        return client, load_split(client) if existing else create_split(client)
    except Exception:
        client.close()
        raise
