"""Unit tests for TOC-Guided Long-Document Retrieval (app/rag/toc_router.py)."""
from __future__ import annotations

from app.rag import toc_router


def test_build_toc_entries_ranges_and_pruning():
    secs = [
        {"level": 1, "title": "1 Introduction", "page": 1, "order_idx": 1},
        {"level": 2, "title": "1.1 Overview", "page": 2, "order_idx": 2},
        {"level": 1, "title": "12 Transformers", "page": 219, "order_idx": 3},
        {"level": 2, "title": "12.7 Decoding", "page": 235, "order_idx": 4},
        {"level": 1, "title": "13 Graph Neural Networks", "page": 250, "order_idx": 5},
    ]
    entries = toc_router.build_toc_entries(secs, page_count=541)
    assert len(entries) == 5
    # Chapter 12 spans 219 -> min(250, 219 + MAX_SPAN_PAGES)
    ch12 = next(e for e in entries if e["title"].startswith("12 "))
    assert ch12["start"] == 219
    assert ch12["end"] == min(250, 219 + toc_router.MAX_SPAN_PAGES)
    # 12.7 spans 235 -> 250 (stops at next level<=2 section ch13)
    s127 = next(e for e in entries if e["title"].startswith("12.7"))
    assert s127["start"] == 235 and s127["end"] == 250

    # Large book (>90 sections) prunes level 3 cleanly
    many = [{"level": 1, "title": f"{i} Chap {i}", "page": i * 10, "order_idx": i * 10} for i in range(1, 20)]
    many += [{"level": 3, "title": f"{i}.1.1 Sub", "page": i * 10 + 1, "order_idx": i * 10 + 1} for i in range(1, 100)]
    pruned = toc_router.build_toc_entries(many, page_count=500)
    assert all(e["level"] <= 2 for e in pruned)


def test_explicit_chapter_matching_cn_and_en():
    entries = [
        {"idx": 1, "level": 1, "title": "6 Fitting models", "start": 90, "end": 110},
        {"idx": 2, "level": 2, "title": "6.2 Stochastic gradient descent", "start": 95, "end": 102},
        {"idx": 3, "level": 1, "title": "12 Transformers", "start": 219, "end": 247},
        {"idx": 4, "level": 1, "title": "C Full RBRM Instructions", "start": 83, "end": 90},
    ]
    assert toc_router._match_explicit_chapters("第 12 章讲了什么？", entries)[0]["idx"] == 3
    assert toc_router._match_explicit_chapters("第十二章的核心内容是什么？", entries)[0]["idx"] == 3
    assert toc_router._match_explicit_chapters("Section 6.2 里怎么分析 SGD 的？", entries)[0]["idx"] == 2
    assert toc_router._match_explicit_chapters("Appendix C 的主要内容", entries)[0]["idx"] == 4
    assert toc_router._match_explicit_chapters("附录 C 写了什么", entries)[0]["idx"] == 4


def test_lexical_pick_entries_fallback():
    entries = [
        {"idx": 1, "level": 1, "title": "10 Convolutional networks", "start": 170, "end": 195},
        {"idx": 2, "level": 1, "title": "12 Transformers and self-attention", "start": 219, "end": 247},
        {"idx": 3, "level": 1, "title": "18 Diffusion models", "start": 350, "end": 378},
    ]
    picked = toc_router._lexical_pick_entries("How does self-attention work in Transformers?", entries, limit=2)
    assert picked and picked[0]["idx"] == 2
