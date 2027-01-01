"""The judge of the pgvector lexical filter: the search as it was without one."""

from mempalace.backends._filters import matches_where, validate_where
from mempalace.backends.base import LexicalHit, LexicalResult
from mempalace.backends.pgvector import _requires_local_filter
from mempalace.lexical import bm25_scores


def lexical_search_by_full_read(self, *, query, n_results=10, where=None):
    """``PgVectorCollection.lexical_search`` of 8246b2ea, word for word.

    Do not adapt this to the present method.
    """
    validate_where(where)
    pushdown = None if _requires_local_filter(where) else where
    rows = self._scroll(where=pushdown, with_embedding=False)
    rows = [row for row in rows if matches_where(row["metadata"], where)]
    scores = bm25_scores(query, [row["document"] for row in rows])
    hits = [
        LexicalHit(
            id=row["id"],
            document=row["document"],
            metadata=row["metadata"],
            score=score,
        )
        for row, score in zip(rows, scores)
        if score > 0
    ]
    hits.sort(key=lambda hit: hit.score, reverse=True)
    return LexicalResult(hits=hits[:n_results])


def expected_hits(col, query, n_results=10, where=None):
    """``(id, score)`` pairs the present search must give, made by the judge.

    The judge gives equal scores in the order of the scan, which nothing fixes,
    so its order among them means nothing. The present search orders them by id.
    """
    every = lexical_search_by_full_read(col, query=query, n_results=None, where=where).hits
    return sorted(((hit.id, hit.score) for hit in every), key=lambda hit: (-hit[1], hit[0]))[
        :n_results
    ]
