"""Finding the documents a broad question should read."""
from src.retrieval.models import RetrievedChunk
from src.retrieval.vector_store import VectorStore


def find_documents(vector_store: VectorStore, vector: list[float], question: str, *, user_groups: list[str],
                   top_k: int, doc_ids: list[str] | None = None) -> list[RetrievedChunk]:
    """Matching document summaries, plus matching text of the documents that have none.

    Writing a summary can fail while a document loads. Searching summaries alone would
    then leave that document out of every broad answer, and nothing would say so.
    """
    found = vector_store.search(
        vector=vector, user_groups=user_groups, top_k=top_k, tier="summary", doc_ids=doc_ids)
    if not found:
        return vector_store.hybrid_search(
            vector=vector, text_query=question, user_groups=user_groups, top_k=top_k, tier="xlarge", doc_ids=doc_ids)
    unsummarised = vector_store.docs_without_summary(user_groups, doc_ids)
    if unsummarised:
        found = found + vector_store.search(
            vector=vector, user_groups=user_groups, top_k=top_k, tier="xlarge", doc_ids=unsummarised)
    return found
