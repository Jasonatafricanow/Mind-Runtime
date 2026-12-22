from dataclasses import replace

import pytest

from mind_runtime.contracts import Scope, ScopeDomain
from mind_runtime.memory.contracts import MemoryLifecycle
from mind_runtime.memory.providers.bm25 import BM25RetrievalProvider, lexical_tokens
from mind_runtime.memory.retrieval import MemoryRetrievalQuery
from tests.memory.test_contracts import memory


def make_memory(memory_id, content, *, scope=None, lifecycle=MemoryLifecycle.ACTIVE):
    base = memory()
    chosen_scope = base.scope if scope is None else scope
    return replace(
        base,
        memory_id=memory_id,
        scope=chosen_scope,
        content=content,
        lifecycle=lifecycle,
        sync=replace(
            base.sync,
            scope=chosen_scope,
            object_id=memory_id,
            idempotency_key=memory_id,
        ),
    )


def test_lexical_tokens_cover_exact_terms_numbers_and_cjk_bigrams():
    assert lexical_tokens("MacBook M4 / ORA-00942") == ("macbook", "m4", "ora", "00942")
    assert lexical_tokens("电脑越来越卡") == (
        "电脑越来越卡",
        "电脑",
        "脑越",
        "越来",
        "来越",
        "越卡",
    )
    assert lexical_tokens("ＡＢＣ １２３") == ("abc", "123")


def test_bm25_exact_and_scope_sensitive_retrieval():
    other = Scope(ScopeDomain.USER, user_id="other")
    provider = BM25RetrievalProvider(
        (
            make_memory("m1", "MacBook M4 price is 9999"),
            make_memory("m2", "I want to replace my slow computer"),
            make_memory("m3", "MacBook M4 price is 1", scope=other),
            make_memory(
                "m4",
                "MacBook M4 old archived note",
                lifecycle=MemoryLifecycle.ARCHIVED,
            ),
        )
    )
    query = MemoryRetrievalQuery(memory().scope, "M4 price", limit=5)
    hits = provider.search(query)
    assert [hit.memory_id for hit in hits] == ["m1"]
    assert hits[0].provider == "bm25"
    assert hits[0].provider_ref == "bm25:m1"
    assert hits[0].score is not None and hits[0].score > 0


def test_bm25_semantic_gap_is_not_magically_solved():
    provider = BM25RetrievalProvider(
        (
            make_memory("m1", "I want to replace my slow computer"),
            make_memory("m2", "The old laptop fan is noisy"),
        )
    )
    query = MemoryRetrievalQuery(memory().scope, "M4 price", limit=5)
    assert provider.search(query) == ()


def test_bm25_chinese_query_and_deterministic_limit():
    provider = BM25RetrievalProvider(
        (
            make_memory("m1", "电脑越来越卡，我开始考虑换电脑"),
            make_memory("m2", "电脑价格太贵，所以暂时不换"),
            make_memory("m3", "今天吃了午饭"),
        )
    )
    hits = provider.search(MemoryRetrievalQuery(memory().scope, "越来越卡", limit=1))
    assert len(hits) == 1
    assert hits[0].memory_id == "m1"
    assert provider.search(MemoryRetrievalQuery(memory().scope, "!!!", limit=5)) == ()
    assert provider.search(MemoryRetrievalQuery(memory().scope, "电脑", limit=0)) == ()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"k1": 0}, "k1"),
        ({"k1": float("inf")}, "k1"),
        ({"b": -0.1}, "b"),
        ({"b": 1.1}, "b"),
    ],
)
def test_bm25_parameter_validation(kwargs, message):
    with pytest.raises(ValueError, match=message):
        BM25RetrievalProvider((memory(),), **kwargs)


def test_bm25_rejects_noncanonical_and_duplicate_identity():
    with pytest.raises(ValueError, match="CommittedMemory"):
        BM25RetrievalProvider((object(),))
    duplicate = make_memory("m1", "one")
    with pytest.raises(ValueError, match="duplicate"):
        BM25RetrievalProvider((duplicate, duplicate))
