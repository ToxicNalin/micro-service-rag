"""Write a document's chunks to Qdrant (always tenant-tagged) and remove them again."""

import logging

from qdrant_client import models

from common import vectorstore
from common.embeddings import batched
from common.settings import get_vector_settings
from ingestion_service.chunker import Chunk

log = logging.getLogger(__name__)

UPSERT_BATCH = 128


def index_chunks(
    tenant_id: str,
    doc_id: str,
    filename: str,
    chunks: list[Chunk],
    dense: list[list[float]],
    sparse: list[models.SparseVector],
) -> int:
    """Replace the document's points with these chunks; return how many points were written."""
    if not (len(chunks) == len(dense) == len(sparse)):
        raise ValueError("chunks, dense and sparse vectors must have the same length")
    # re-ingesting replaces old chunks (a shorter new version must not leave stale tail chunks)
    vectorstore.delete_doc_points(tenant_id, doc_id)
    points = [
        models.PointStruct(
            id=vectorstore.chunk_point_id(doc_id, chunk.index),
            vector={"dense": dense_vec, "sparse": sparse_vec},
            payload={
                "tenant_id": tenant_id,  # invariant I2: every point carries its tenant
                "doc_id": doc_id,
                "source": filename,
                "chunk_index": chunk.index,
                "page": chunk.page,
                "heading": chunk.heading,
                "text": chunk.text,
                "embed_text": chunk.embed_text,
            },
        )
        for chunk, dense_vec, sparse_vec in zip(chunks, dense, sparse, strict=True)
    ]
    collection = get_vector_settings().chunks_collection
    client = vectorstore.client()
    for batch in batched(points, UPSERT_BATCH):
        client.upsert(collection_name=collection, points=batch, wait=True)
    log.info("indexed chunks", extra={"tenant_id": tenant_id, "doc_id": doc_id, "points": len(points)})
    return len(points)


def delete_document_vectors(tenant_id: str, doc_id: str) -> None:
    """Delete every chunk of one document of one tenant."""
    vectorstore.delete_doc_points(tenant_id, doc_id)
