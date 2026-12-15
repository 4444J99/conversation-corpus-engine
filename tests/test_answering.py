from __future__ import annotations

import json
import unittest
from pathlib import Path
from typing import Any

from conversation_corpus_engine.answering import (
    _contains_bounded_literal,
    _normalized_compare_text_cached,
    build_answer,
    build_documents,
    compare_tokens,
    contains_compare_phrase,
    exact_alias_label_tokens,
    expand_query_tokens,
    normalized_compare_text,
    rank_documents,
    render_answer_markdown,
    render_answer_text,
    rerank_family_hits,
    save_answer_dossier,
    score_document,
    search_documents_v4,
    tokenize,
)


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _seed_answer_corpus(root: Path) -> Path:
    corpus_dir = root / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        corpus_dir / "threads-index.json",
        [
            {
                "thread_uid": "thread-alpha",
                "title_normalized": "Alpha Registry Doctrine",
                "semantic_summary": "Alpha Registry Doctrine tracks the alpha registry.",
                "semantic_v2_summary": "Governance pressure is rising around the registry.",
                "semantic_v3_summary": "Pair work stabilizes the doctrine into an executable plan.",
                "semantic_v3_themes": ["alpha", "registry", "governance"],
                "semantic_v3_entities": ["Alpha Engine"],
                "family_ids": ["family-alpha"],
                "vector_terms": {"alpha": 1.0, "registry": 0.9, "doctrine": 0.8},
            }
        ],
    )
    _write_json(
        corpus_dir / "semantic-v3-index.json",
        {
            "threads": [
                {
                    "thread_uid": "thread-alpha",
                    "title": "Alpha Registry Doctrine",
                    "summary": "Alpha semantic summary",
                    "search_text": "Alpha Registry Doctrine alpha registry governance pair execution",
                    "family_ids": ["family-alpha"],
                    "vector_terms": {"alpha": 1.0, "registry": 0.95, "governance": 0.8},
                }
            ]
        },
    )
    _write_json(
        corpus_dir / "pairs-index.json",
        [
            {
                "pair_id": "pair-alpha-001",
                "thread_uid": "thread-alpha",
                "title": "Alpha Registry Doctrine pair",
                "summary": "Pair translates doctrine into implementation.",
                "search_text": "Alpha pair implements registry doctrine and stabilizes governance",
                "vector_terms": {"pair": 1.0, "registry": 0.8, "implement": 0.7},
                "family_ids": ["family-alpha"],
            }
        ],
    )
    _write_json(
        corpus_dir / "doctrine-briefs.json",
        [
            {
                "family_id": "family-alpha",
                "canonical_title": "Alpha Registry Doctrine",
                "canonical_thread_uid": "thread-alpha",
                "member_count": 1,
                "stable_themes": ["alpha", "registry", "governance"],
                "brief_text": "Alpha Registry Doctrine governs the registry through executable ritual.",
                "search_text": "Alpha Registry Doctrine alpha registry governance executable ritual",
                "vector_terms": {"alpha": 1.0, "registry": 0.9, "governance": 0.9},
            }
        ],
    )
    _write_json(
        corpus_dir / "family-dossiers.json",
        [
            {
                "family_id": "family-alpha",
                "canonical_title": "Alpha Registry Doctrine",
                "canonical_thread_uid": "thread-alpha",
                "member_count": 1,
                "stable_themes": ["alpha", "registry", "governance"],
                "doctrine_summary": "Alpha Registry Doctrine keeps the registry coherent through paired execution.",
                "search_text": "Alpha Registry Doctrine registry coherence paired execution governance",
                "actions": [
                    {
                        "action_key": "action-alpha",
                        "canonical_action": "Implement alpha registry ritual",
                    }
                ],
                "unresolved": [
                    {
                        "question_key": "question-alpha",
                        "canonical_question": "How should alpha governance evolve?",
                    }
                ],
                "key_entities": [{"canonical_label": "Alpha Engine", "entity_type": "concept"}],
                "vector_terms": {"registry": 1.0, "governance": 0.85, "ritual": 0.7},
            }
        ],
    )
    _write_json(
        corpus_dir / "action-ledger.json",
        [
            {
                "action_key": "action-alpha",
                "canonical_action": "Implement alpha registry ritual",
                "status": "open",
                "family_ids": ["family-alpha"],
                "thread_uids": ["thread-alpha"],
                "occurrence_count": 1,
                "vector_terms": {"implement": 1.0, "alpha": 0.9, "registry": 0.8},
            }
        ],
    )
    _write_json(
        corpus_dir / "unresolved-ledger.json",
        [
            {
                "question_key": "question-alpha",
                "canonical_question": "How should alpha governance evolve?",
                "why_unresolved": "The final synthesis is still open.",
                "family_ids": ["family-alpha"],
                "thread_uids": ["thread-alpha"],
                "occurrence_count": 1,
                "vector_terms": {"alpha": 0.9, "governance": 1.0, "evolve": 0.8},
            }
        ],
    )
    _write_json(
        corpus_dir / "doctrine-timeline.json",
        [
            {
                "canonical_family_id": "family-alpha",
                "canonical_title": "Alpha Registry Doctrine",
                "transitions": [
                    {
                        "from_title": "Alpha Notes",
                        "to_title": "Alpha Registry Doctrine",
                        "to_thread_uid": "thread-alpha",
                        "decision_state": "accepted",
                        "theme_shift": {
                            "added": ["governance", "ritual"],
                            "removed": ["drift"],
                        },
                        "vector_terms": {"governance": 1.0, "ritual": 0.7},
                    }
                ],
            }
        ],
    )
    _write_json(
        corpus_dir / "canonical-entities.json",
        [
            {
                "canonical_entity_id": "entity-alpha",
                "canonical_label": "Alpha Engine",
                "entity_type": "concept",
                "aliases": ["registry core", "alpha registry"],
            }
        ],
    )
    _write_json(
        corpus_dir / "entity-aliases.json",
        [
            {
                "canonical_label": "Alpha Engine",
                "labels": ["alpha registry", "engine"],
            }
        ],
    )
    return root


class RerankFamilyHitsTests(unittest.TestCase):
    def test_matched_bonus_exceeds_high_base_scores(self) -> None:
        """Matched families must outrank high-scoring unmatched families."""
        family_hits = [
            {
                "family_id": "family-irrelevant-high-score",
                "title": "Irrelevant Document",
                "text": "lots of keywords",
                "score": 10.0,
                "diagnostics": {},
                "kind": "family_brief",
                "doc_id": "brief:irrelevant",
            },
            {
                "family_id": "family-target-match",
                "title": "Hellraiser Puzzle Box 3D Model",
                "text": "hellraiser puzzle box",
                "score": 0.0,
                "diagnostics": {},
                "kind": "family_brief",
                "doc_id": "brief:target",
            },
        ]
        matched_ids = {"family-target-match"}
        query = "Hellraiser Puzzle Box 3D Model"
        raw_tokens = tokenize(query)

        reranked = rerank_family_hits(query, raw_tokens, family_hits, matched_ids)

        self.assertEqual(reranked[0]["family_id"], "family-target-match")
        self.assertGreater(reranked[0]["score"], reranked[1]["score"])
        self.assertGreater(
            reranked[0]["diagnostics"]["matched_family_bonus"],
            0,
        )

    def test_exact_title_match_gets_highest_bonus(self) -> None:
        """Exact title match should get a larger bonus than partial match."""
        hits = [
            {
                "family_id": "family-exact",
                "title": "Cosmic Universal Laws",
                "text": "",
                "score": 1.0,
                "diagnostics": {},
                "kind": "family_brief",
                "doc_id": "brief:exact",
            },
            {
                "family_id": "family-partial",
                "title": "Cosmic Laws Overview Plus Extra",
                "text": "",
                "score": 1.0,
                "diagnostics": {},
                "kind": "family_brief",
                "doc_id": "brief:partial",
            },
        ]
        matched_ids = {"family-exact", "family-partial"}
        query = "Cosmic Universal Laws"
        raw_tokens = tokenize(query)

        reranked = rerank_family_hits(query, raw_tokens, hits, matched_ids)
        exact = next(h for h in reranked if h["family_id"] == "family-exact")
        partial = next(h for h in reranked if h["family_id"] == "family-partial")
        self.assertGreater(
            exact["diagnostics"]["matched_family_bonus"],
            partial["diagnostics"]["matched_family_bonus"],
        )

    def test_no_bonus_without_match(self) -> None:
        hits = [
            {
                "family_id": "family-nomatch",
                "title": "Something Else",
                "text": "",
                "score": 5.0,
                "diagnostics": {},
                "kind": "family_brief",
                "doc_id": "brief:nomatch",
            },
        ]
        reranked = rerank_family_hits("query text", ["query", "text"], hits, set())
        self.assertEqual(reranked[0]["diagnostics"]["matched_family_bonus"], 0.0)


def test_build_documents_materializes_expected_surfaces(tmp_path: Path) -> None:
    root = _seed_answer_corpus(tmp_path)

    corpus = build_documents(root)

    assert len(corpus["documents"]) == 8
    assert len(corpus["family_docs"]) == 2
    assert len(corpus["thread_docs"]) == 2
    assert len(corpus["pair_docs"]) == 1
    assert len(corpus["ledger_docs"]) == 3
    assert corpus["thread_family_map"] == {"thread-alpha": ["family-alpha"]}
    assert corpus["family_title_map"] == {"family-alpha": "Alpha Registry Doctrine"}
    assert corpus["family_canonical_thread_map"] == {"family-alpha": "thread-alpha"}
    assert corpus["family_theme_map"]["family-alpha"] == ["alpha", "registry", "governance"]
    assert corpus["family_entity_map"]["family-alpha"] == ["Alpha Engine"]
    assert corpus["entity_alias_map"]["Alpha Engine"] == [
        "registry core",
        "alpha registry",
        "engine",
    ]
    assert any(
        doc["kind"] == "timeline"
        and doc["citations"] == ["family:family-alpha", "thread:thread-alpha"]
        for doc in corpus["ledger_docs"]
    )


def test_expand_query_tokens_uses_synonyms_aliases_and_family_context(tmp_path: Path) -> None:
    root = _seed_answer_corpus(tmp_path)

    corpus = build_documents(root)
    expanded = expand_query_tokens("alpha registry action", corpus)

    assert "implement" in expanded
    assert "task" in expanded
    assert "engine" in expanded
    assert "governance" in expanded
    assert expanded.count("alpha") == 1


def test_search_documents_and_build_answer_produce_grounded_family_answer(tmp_path: Path) -> None:
    root = _seed_answer_corpus(tmp_path)

    retrieval = search_documents_v4(root, "Alpha Registry Doctrine")
    answer = build_answer("Alpha Registry Doctrine", retrieval)

    assert retrieval["family_focus"] == ["family-alpha"]
    assert answer["answer_state"] == "grounded"
    assert answer["confidence"] > 0.8
    assert answer["corpus_facts"][0].startswith("Best matching family is Alpha Registry Doctrine")
    assert "family:family-alpha" in answer["citations"]
    assert "thread:thread-alpha" in answer["citations"]
    assert "action:action-alpha" in answer["citations"]
    assert "question:question-alpha" in answer["citations"]
    assert "pair:pair-alpha-001" in answer["citations"]
    assert answer["inference"][0].startswith("Pair-level evidence surfaces")


def test_action_mode_prefers_ledger_hits_for_answer_construction(tmp_path: Path) -> None:
    root = _seed_answer_corpus(tmp_path)

    retrieval = search_documents_v4(root, "implement alpha registry", mode="action")
    answer = build_answer("implement alpha registry", retrieval, mode="action")

    assert retrieval["hits"]
    assert all(item["kind"] == "action" for item in retrieval["hits"])
    assert answer["answer_state"] in {"grounded", "limited"}
    assert answer["corpus_facts"][0] == "Top action pressure is Implement alpha registry ritual."
    assert answer["citations"] == ["action:action-alpha"]
    assert answer["evidence"][0]["kind"] == "action"


def test_build_answer_abstain_clears_citations_and_evidence() -> None:
    retrieval = {
        "query_tokens": ["obscure", "query"],
        "family_focus": [],
        "family_hits": [
            {
                "kind": "family_brief",
                "doc_id": "family-brief:weak",
                "title": "Weak Match",
                "score": 1.05,
                "citations": ["family:weak"],
                "snippet": "barely related",
                "diagnostics": {
                    "coverage": 0.1,
                    "title_boost": 0.1,
                    "text_boost": 0.1,
                    "vector_score": 0.0,
                    "phrase_boost": 0.0,
                },
                "payload": {"family_id": "weak", "canonical_title": "Weak Match"},
                "family_id": "weak",
            }
        ],
        "thread_hits": [],
        "pair_hits": [],
        "ledger_hits": [],
        "hits": [
            {
                "kind": "family_brief",
                "doc_id": "family-brief:weak",
                "title": "Weak Match",
                "score": 1.05,
                "citations": ["family:weak"],
                "snippet": "barely related",
                "diagnostics": {
                    "coverage": 0.1,
                    "title_boost": 0.1,
                    "text_boost": 0.1,
                    "vector_score": 0.0,
                    "phrase_boost": 0.0,
                },
                "payload": {"family_id": "weak", "canonical_title": "Weak Match"},
                "family_id": "weak",
            }
        ],
    }

    answer = build_answer("obscure query", retrieval)

    assert answer["answer_state"] == "abstain"
    assert answer["citations"] == []
    assert answer["evidence"] == []
    assert "Evidence is too weak or ambiguous" in answer["answer"]


def test_render_and_save_answer_dossier_write_expected_artifacts(tmp_path: Path) -> None:
    root = _seed_answer_corpus(tmp_path)
    retrieval = search_documents_v4(root, "Alpha Registry Doctrine")
    answer = build_answer("Alpha Registry Doctrine", retrieval)

    text = render_answer_text(answer)
    markdown = render_answer_markdown(answer)
    paths = save_answer_dossier(root, answer)

    assert "State: grounded" in text
    assert "Citations" in text
    assert markdown.startswith("# Answer Dossier")
    assert "## Evidence" in markdown
    assert Path(paths["json_path"]).exists()
    assert Path(paths["markdown_path"]).exists()
    saved_answer = json.loads(Path(paths["json_path"]).read_text(encoding="utf-8"))
    saved_markdown = Path(paths["markdown_path"]).read_text(encoding="utf-8")
    assert saved_answer["query"] == "Alpha Registry Doctrine"
    assert saved_markdown.startswith("# Answer Dossier")


def test_expand_query_tokens_does_not_explode_on_single_word_overlap(tmp_path: Path) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)
    _write_json(corpus_dir / "threads-index.json", [])
    _write_json(corpus_dir / "semantic-v3-index.json", {"threads": []})
    _write_json(corpus_dir / "pairs-index.json", [])
    _write_json(corpus_dir / "doctrine-briefs.json", [])
    _write_json(
        corpus_dir / "family-dossiers.json",
        [
            {
                "family_id": "family-noise-1",
                "canonical_title": "How to record every video clip with headless ffmpeg",
                "canonical_thread_uid": "thread-noise-1",
                "stable_themes": ["use", "video", "ffmpeg", "clips"],
                "key_entities": [
                    {
                        "canonical_label": "How to record every video clip with headless ffmpeg",
                        "entity_type": "document",
                    }
                ],
                "vector_terms": {"video": 1.0, "ffmpeg": 1.0, "clips": 1.0},
            }
        ],
    )
    _write_json(
        corpus_dir / "canonical-entities.json",
        [
            {
                "canonical_entity_id": "entity-record",
                "canonical_label": "Record",
                "entity_type": "concept",
                "aliases": ["How to record every video clip with headless ffmpeg"],
            },
            {
                "canonical_entity_id": "entity-doc-noise",
                "canonical_label": "How to record every video clip with headless ffmpeg",
                "entity_type": "document",
                "aliases": ["How to record every video clip with headless ffmpeg"],
            },
        ],
    )
    _write_json(corpus_dir / "entity-aliases.json", [])

    corpus = build_documents(tmp_path)
    expanded = expand_query_tokens(
        "OpenCode archive refuses unless every native prompt and reply is in the published record",
        corpus,
    )

    assert "ffmpeg" not in expanded
    assert "video" not in expanded
    assert "clips" not in expanded


def test_search_ranks_direct_match_and_punctuation_title_first(tmp_path: Path) -> None:
    corpus_dir = tmp_path / "corpus"
    corpus_dir.mkdir(parents=True, exist_ok=True)

    docs = [
        (
            "target",
            "Can a library record marked full hold only the OpenCode prompt?",
            "OpenCode archive refuses unless every native prompt and reply is in the published record.",
            ["opencode", "library", "record", "prompt", "reply", "archive", "published"],
            {"opencode": 1.0, "record": 0.9, "prompt": 0.9, "reply": 0.8},
        ),
    ]
    for i in range(10):
        docs.append(
            (
                f"distractor-{i}",
                f"How to record video clip {i} with shared archive terms",
                f"Shared corpus distractor {i} about video clips, docker, ffmpeg, and unrelated logs.",
                ["record", "video", "clips", "docker", "ffmpeg", "shared"],
                {
                    "video": 1.0,
                    "clips": 1.0,
                    "docker": 1.0,
                    "ffmpeg": 1.0,
                    "shared": 1.0,
                    "logs": 1.0,
                },
            )
        )

    _write_json(
        corpus_dir / "threads-index.json",
        [
            {
                "thread_uid": f"thread-{slug}",
                "title_normalized": title,
                "semantic_summary": body,
                "semantic_v3_themes": themes,
                "semantic_v3_entities": [title],
                "family_ids": [f"family-{slug}"],
                "vector_terms": vec,
            }
            for slug, title, body, themes, vec in docs
        ],
    )
    _write_json(
        corpus_dir / "semantic-v3-index.json",
        {
            "threads": [
                {
                    "thread_uid": f"thread-{slug}",
                    "title": title,
                    "summary": body,
                    "search_text": f"{title} {body}",
                    "family_ids": [f"family-{slug}"],
                    "vector_terms": vec,
                }
                for slug, title, body, themes, vec in docs
            ]
        },
    )
    _write_json(
        corpus_dir / "pairs-index.json",
        [
            {
                "pair_id": f"pair-{slug}-001",
                "thread_uid": f"thread-{slug}",
                "title": title,
                "summary": body,
                "search_text": f"{title} {body}",
                "family_ids": [f"family-{slug}"],
                "vector_terms": vec,
            }
            for slug, title, body, themes, vec in docs
        ],
    )
    _write_json(
        corpus_dir / "doctrine-briefs.json",
        [
            {
                "family_id": f"family-{slug}",
                "canonical_title": title,
                "canonical_thread_uid": f"thread-{slug}",
                "member_count": 1,
                "stable_themes": themes,
                "brief_text": body,
                "search_text": f"{title} {body}",
                "vector_terms": vec,
            }
            for slug, title, body, themes, vec in docs
        ],
    )
    _write_json(
        corpus_dir / "family-dossiers.json",
        [
            {
                "family_id": f"family-{slug}",
                "canonical_title": title,
                "canonical_thread_uid": f"thread-{slug}",
                "member_count": 1,
                "stable_themes": themes,
                "doctrine_summary": body,
                "search_text": f"{title} {body}",
                "key_entities": [{"canonical_label": title, "entity_type": "document"}],
                "vector_terms": vec,
            }
            for slug, title, body, themes, vec in docs
        ],
    )
    _write_json(
        corpus_dir / "canonical-entities.json",
        [
            {
                "canonical_entity_id": f"entity-{slug}",
                "canonical_label": title,
                "entity_type": "document",
                "aliases": [title],
            }
            for slug, title, body, themes, vec in docs
        ],
    )
    _write_json(corpus_dir / "entity-aliases.json", [])

    q_sentence = (
        "OpenCode archive refuses unless every native prompt and reply is in the published record"
    )
    res_sentence = search_documents_v4(tmp_path, q_sentence, limit=3)
    assert res_sentence["family_hits"][0]["family_id"] == "family-target"
    assert res_sentence["hits"][0]["thread_uid"] == "thread-target"

    q_title_no_punct = "Can a library record marked full hold only the OpenCode prompt"
    res_title = search_documents_v4(tmp_path, q_title_no_punct, limit=1)
    assert res_title["family_hits"][0]["family_id"] == "family-target"
    assert res_title["hits"][0]["thread_uid"] == "thread-target"


def test_rerank_family_hits_treats_punctuation_stripped_title_as_exact() -> None:
    hits = [
        {
            "family_id": "family-other",
            "title": "Unrelated High Score Note",
            "text": "high score",
            "score": 13.8,
            "diagnostics": {},
            "kind": "family_brief",
            "doc_id": "brief:other",
        },
        {
            "family_id": "family-question",
            "title": "Can a library record marked full hold only the OpenCode prompt?",
            "text": "OpenCode prompt",
            "score": 0.0,
            "diagnostics": {},
            "kind": "family_brief",
            "doc_id": "brief:question",
        },
    ]
    query = "Can a library record marked full hold only the OpenCode prompt"
    reranked = rerank_family_hits(query, tokenize(query), hits, {"family-question"})
    assert reranked[0]["family_id"] == "family-question"


def _write_version_corpus(
    root: Path, families: list[tuple[str, str, str, dict[str, float]]]
) -> None:
    corpus_dir = root / "corpus"
    _write_json(
        corpus_dir / "threads-index.json",
        [
            {
                "thread_uid": f"thread-{slug}",
                "title_normalized": title,
                "semantic_summary": text,
                "semantic_v3_themes": [],
                "semantic_v3_entities": [],
                "family_ids": [f"family-{slug}"],
                "vector_terms": vector,
            }
            for slug, title, text, vector in families
        ],
    )
    _write_json(
        corpus_dir / "semantic-v3-index.json",
        {
            "threads": [
                {
                    "thread_uid": f"thread-{slug}",
                    "title": title,
                    "summary": text,
                    "search_text": f"{title} {text}",
                    "family_ids": [f"family-{slug}"],
                    "vector_terms": vector,
                }
                for slug, title, text, vector in families
            ]
        },
    )
    _write_json(corpus_dir / "pairs-index.json", [])
    _write_json(
        corpus_dir / "doctrine-briefs.json",
        [
            {
                "family_id": f"family-{slug}",
                "canonical_title": title,
                "canonical_thread_uid": f"thread-{slug}",
                "stable_themes": [],
                "brief_text": text,
                "search_text": f"{title} {text}",
                "vector_terms": vector,
            }
            for slug, title, text, vector in families
        ],
    )
    _write_json(
        corpus_dir / "family-dossiers.json",
        [
            {
                "family_id": f"family-{slug}",
                "canonical_title": title,
                "canonical_thread_uid": f"thread-{slug}",
                "stable_themes": [],
                "doctrine_summary": text,
                "search_text": f"{title} {text}",
                "key_entities": [],
                "vector_terms": vector,
            }
            for slug, title, text, vector in families
        ],
    )
    _write_json(corpus_dir / "canonical-entities.json", [])
    _write_json(corpus_dir / "entity-aliases.json", [])


def test_exact_title_bonus_keeps_single_character_versions(tmp_path: Path) -> None:
    _write_version_corpus(
        tmp_path,
        [
            ("p2", "Python 2", "python", {"python": 1.0}),
            ("p3", "Python 3", "", {}),
        ],
    )
    result = search_documents_v4(tmp_path, "Python 3", mode="family_brief", limit=1)
    assert result["family_hits"][0]["title"] == "Python 3"

    _write_version_corpus(
        tmp_path,
        [
            ("r1", "Release 1", "release", {"release": 1.0}),
            ("r2", "Release 2", "", {}),
        ],
    )
    result = search_documents_v4(tmp_path, "Release 2", mode="family_brief", limit=1)
    assert result["family_hits"][0]["title"] == "Release 2"


def test_normalized_phrase_boost_keeps_single_character_versions() -> None:
    other_version = {
        "kind": "family_brief",
        "doc_id": "brief:p2",
        "title": "Python 2 notes",
        "text": "python 2 release",
        "family_ids": [],
        "vector_terms": {},
    }
    _, diagnostics = score_document("Python 3", tokenize("Python 3"), other_version)
    assert diagnostics["phrase_boost"] == 0.0

    punctuated = dict(other_version, title="Archive notes", text="body")
    _, diagnostics = score_document("archive, notes", tokenize("archive, notes"), punctuated)
    assert diagnostics["phrase_boost"] == 0.8

    prefix_numeral = dict(other_version, title="Python 30 notes", text="python 30 release")
    _, diagnostics = score_document("Python 3", tokenize("Python 3"), prefix_numeral)
    assert diagnostics["phrase_boost"] == 0.0

    matching_version = dict(other_version, title="Python 3 notes", text="python 3 release")
    _, diagnostics = score_document("Python 3", tokenize("Python 3"), matching_version)
    assert diagnostics["phrase_boost"] == 0.8


def _write_alias_corpus(root: Path, aliases: list[str] | None = None) -> None:
    corpus_dir = root / "corpus"
    _write_json(
        corpus_dir / "threads-index.json",
        [
            {
                "thread_uid": "thread-k",
                "title_normalized": "Kubernetes cluster upgrades",
                "semantic_summary": "Kubernetes cluster upgrades are planned quarterly.",
                "semantic_v3_themes": ["cluster", "upgrades"],
                "semantic_v3_entities": ["Kubernetes"],
                "family_ids": ["family-k"],
            }
        ],
    )
    _write_json(
        corpus_dir / "semantic-v3-index.json",
        {
            "threads": [
                {
                    "thread_uid": "thread-k",
                    "title": "Kubernetes cluster upgrades",
                    "summary": "Kubernetes cluster upgrades",
                    "search_text": "Kubernetes cluster upgrades are planned quarterly.",
                    "family_ids": ["family-k"],
                }
            ]
        },
    )
    _write_json(corpus_dir / "pairs-index.json", [])
    _write_json(
        corpus_dir / "doctrine-briefs.json",
        [
            {
                "family_id": "family-k",
                "canonical_title": "Kubernetes operations",
                "canonical_thread_uid": "thread-k",
                "stable_themes": ["cluster", "upgrades"],
                "brief_text": "Kubernetes operations cover cluster upgrades.",
            }
        ],
    )
    _write_json(
        corpus_dir / "family-dossiers.json",
        [
            {
                "family_id": "family-k",
                "canonical_title": "Kubernetes operations",
                "canonical_thread_uid": "thread-k",
                "stable_themes": ["cluster", "upgrades"],
                "doctrine_summary": "Kubernetes operations cover cluster upgrades.",
                "key_entities": [{"canonical_label": "Kubernetes", "entity_type": "tool"}],
            }
        ],
    )
    _write_json(
        corpus_dir / "canonical-entities.json",
        [
            {
                "canonical_entity_id": "entity-k",
                "canonical_label": "Kubernetes",
                "entity_type": "tool",
                "aliases": aliases if aliases is not None else ["k8s"],
            }
        ],
    )
    _write_json(corpus_dir / "entity-aliases.json", [])


def test_exact_alias_query_keeps_grounded_answer_support(tmp_path: Path) -> None:
    _write_alias_corpus(tmp_path)
    retrieval = search_documents_v4(tmp_path, "k8s", limit=3)
    answer = build_answer("k8s", retrieval)
    assert answer["answer_state"] == "grounded"
    assert answer["citations"]
    assert retrieval["hits"][0]["diagnostics"]["coverage"] > 0


def test_exact_alias_distinguishes_version_identifiers(tmp_path: Path) -> None:
    _write_alias_corpus(tmp_path, aliases=["Release 2", "k8s"])
    corpus = build_documents(tmp_path)

    assert exact_alias_label_tokens("Release 2", corpus) == ["kubernetes"]
    assert exact_alias_label_tokens("Release 3", corpus) == []
    assert exact_alias_label_tokens("Release 3 and chapter 2", corpus) == []
    assert exact_alias_label_tokens("k8s", corpus) == ["kubernetes"]

    r2 = search_documents_v4(tmp_path, "Release 2", limit=3)
    assert build_answer("Release 2", r2)["answer_state"] == "grounded"

    r3 = search_documents_v4(tmp_path, "Release 3", limit=3)
    assert build_answer("Release 3", r3)["answer_state"] != "grounded"
    assert r3["hits"] == []

    k8s = search_documents_v4(tmp_path, "k8s", limit=3)
    assert build_answer("k8s", k8s)["answer_state"] == "grounded"


def test_compare_tokens_and_phrase_distinguish_identifier_symbols() -> None:
    assert compare_tokens("C++") == ["c++"]
    assert compare_tokens("C#") == ["c#"]
    assert compare_tokens("C++?") == ["c++"]
    assert compare_tokens("C#,") == ["c#"]
    assert compare_tokens("F#") == ["f#"]

    assert not contains_compare_phrase("C++ guide", "C# guide")
    assert not contains_compare_phrase("C#", "C++ guide")
    assert not contains_compare_phrase("C", "C++ guide")
    assert contains_compare_phrase("C++ guide", "C++ guide?")
    assert contains_compare_phrase("C#", "Use C# in production.")


def test_exact_alias_distinguishes_identifier_symbols(tmp_path: Path) -> None:
    corpus_dir = tmp_path / "corpus"
    _write_json(
        corpus_dir / "threads-index.json",
        [
            {
                "thread_uid": "thread-csharp",
                "title_normalized": "C Sharp runtime notes",
                "semantic_summary": "C Sharp runtime notes cover managed assemblies.",
                "semantic_v3_themes": ["runtime", "assemblies"],
                "semantic_v3_entities": ["C Sharp"],
                "family_ids": ["family-csharp"],
            }
        ],
    )
    _write_json(
        corpus_dir / "semantic-v3-index.json",
        {
            "threads": [
                {
                    "thread_uid": "thread-csharp",
                    "title": "C Sharp runtime notes",
                    "summary": "C Sharp runtime notes",
                    "search_text": "C Sharp runtime notes cover managed assemblies.",
                    "family_ids": ["family-csharp"],
                }
            ]
        },
    )
    _write_json(corpus_dir / "pairs-index.json", [])
    _write_json(
        corpus_dir / "doctrine-briefs.json",
        [
            {
                "family_id": "family-csharp",
                "canonical_title": "C Sharp runtime",
                "canonical_thread_uid": "thread-csharp",
                "stable_themes": ["runtime", "assemblies"],
                "brief_text": "C Sharp runtime notes cover managed assemblies.",
            }
        ],
    )
    _write_json(
        corpus_dir / "family-dossiers.json",
        [
            {
                "family_id": "family-csharp",
                "canonical_title": "C Sharp runtime",
                "canonical_thread_uid": "thread-csharp",
                "stable_themes": ["runtime", "assemblies"],
                "doctrine_summary": "C Sharp runtime notes cover managed assemblies.",
                "key_entities": [{"canonical_label": "C Sharp", "entity_type": "language"}],
            }
        ],
    )
    _write_json(
        corpus_dir / "canonical-entities.json",
        [
            {
                "canonical_entity_id": "entity-csharp",
                "canonical_label": "C Sharp",
                "entity_type": "language",
                "aliases": ["C#"],
            }
        ],
    )
    _write_json(corpus_dir / "entity-aliases.json", [])

    corpus = build_documents(tmp_path)
    assert exact_alias_label_tokens("C#", corpus) == ["sharp"]
    assert exact_alias_label_tokens("C++", corpus) == []

    cpp = search_documents_v4(tmp_path, "C++", limit=3)
    assert cpp["hits"] == []
    assert build_answer("C++", cpp)["answer_state"] != "grounded"

    csharp = search_documents_v4(tmp_path, "C#", limit=3)
    assert csharp["hits"]
    assert build_answer("C#", csharp)["answer_state"] == "grounded"


def test_exact_title_distinguishes_identifier_symbols_and_prefers_literal_title(
    tmp_path: Path,
) -> None:
    _write_version_corpus(
        tmp_path,
        [
            ("csharp", "C# guide", "guide", {"guide": 1.0}),
            ("cpp", "C++ guide", "", {}),
        ],
    )
    result = search_documents_v4(tmp_path, "C++ guide", mode="family_brief", limit=1)
    assert result["family_hits"][0]["title"] == "C++ guide"

    punct_dir = tmp_path / "punct"
    _write_version_corpus(
        punct_dir,
        [
            ("slash", "Alpha / Beta", "alpha beta", {"alpha": 1.0, "beta": 1.0}),
            ("colon", "Alpha: Beta", "", {}),
        ],
    )
    literal = search_documents_v4(punct_dir, "Alpha: Beta", mode="family_brief", limit=1)
    assert literal["family_hits"][0]["title"] == "Alpha: Beta"

    stripped_dir = tmp_path / "stripped"
    _write_version_corpus(
        stripped_dir,
        [
            ("other", "Alpha Beta Overview", "alpha beta", {"alpha": 1.0, "beta": 1.0}),
            ("colon", "Alpha: Beta", "", {}),
        ],
    )
    stripped = search_documents_v4(stripped_dir, "Alpha Beta", mode="family_brief", limit=1)
    assert stripped["family_hits"][0]["title"] == "Alpha: Beta"


def test_normalized_compare_cache_skips_large_bodies_and_fast_path_respects_boundaries() -> None:
    _normalized_compare_text_cached.cache_clear()
    large_prefix = ("filler " * 200) + "Python 30 notes " + ("tail " * 200)
    large_exact = ("filler " * 200) + "Python 3 notes " + ("tail " * 200)
    large_punct = ("filler " * 200) + "Archive, notes " + ("tail " * 200)

    assert not contains_compare_phrase("Python 3", large_prefix)
    assert contains_compare_phrase("Python 3", large_exact)
    assert contains_compare_phrase("archive notes", large_punct)
    assert normalized_compare_text(large_exact).startswith("filler")
    # Only the short needles ("Python 3", "archive notes") are cached; large bodies are not retained.
    assert _normalized_compare_text_cached.cache_info().currsize <= 4


def test_matched_family_rescue_computes_diagnostics_and_snippet(tmp_path: Path) -> None:
    families = [
        (
            f"high-{i}",
            f"Distractor family {i}",
            "target phrase repeated target phrase repeated",
            {"target": 1.0, "phrase": 1.0},
        )
        for i in range(7)
    ]
    families.append(("alpha", "Target Phrase", "Rescued body context for target phrase.", {}))
    _write_version_corpus(tmp_path, families)

    corpus = build_documents(tmp_path)
    raw_tokens = tokenize("Target Phrase")
    expanded_tokens = expand_query_tokens("Target Phrase", corpus)
    initial_hits = rank_documents(
        "Target Phrase",
        expanded_tokens,
        corpus["family_docs"],
        limit=6,
        kind_multiplier={"family_brief": 1.9, "family_dossier": 1.6},
        raw_query_tokens=raw_tokens,
    )
    assert all(hit["family_id"] != "family-alpha" for hit in initial_hits)

    result = search_documents_v4(tmp_path, "Target Phrase", mode="family_brief", limit=3)
    top = result["family_hits"][0]
    assert top["family_id"] == "family-alpha"
    assert top["diagnostics"]["matched_family_bonus"] > 0.0
    assert top["diagnostics"]["phrase_boost"] == 0.8
    assert top["snippet"]


def test_curated_query_synonyms_remain_grounded_in_ledger_modes(tmp_path: Path) -> None:
    root = _seed_answer_corpus(tmp_path)

    retrieval = search_documents_v4(root, "actions", mode="action")
    assert retrieval["hits"]
    assert retrieval["hits"][0]["doc_id"] == "action:action-alpha"
    assert retrieval["hits"][0]["diagnostics"]["synonym_coverage"] == 1.0

    answer = build_answer("actions", retrieval, mode="action")
    assert answer["answer_state"] == "grounded"
    assert "action:action-alpha" in answer["citations"]

    control_retrieval = search_documents_v4(root, "implement alpha registry", mode="action")
    control_answer = build_answer("implement alpha registry", control_retrieval, mode="action")
    assert control_answer["answer_state"] == "grounded"
    assert "action:action-alpha" in control_answer["citations"]

    # Literal query matches still outrank curated-synonym-only matches.
    literal_doc = {"title": "Actions log", "text": "Actions log", "vector_terms": {"actions": 1.0}}
    synonym_doc = {
        "title": "Implement log",
        "text": "Implement log",
        "vector_terms": {"implement": 1.0},
    }
    literal_score, _ = score_document("actions", ["actions", "implement"], literal_doc)
    synonym_score, _ = score_document("actions", ["actions", "implement"], synonym_doc)
    assert literal_score > synonym_score


def test_bounded_literal_fast_path_caps_attempts_and_falls_back() -> None:
    needle = "a" * 200
    long_run = "a" * 1000
    assert _contains_bounded_literal(needle, long_run) is None
    assert not contains_compare_phrase(needle, long_run)
    assert contains_compare_phrase(needle, f"{long_run} {needle}")


def _seed_single_action_corpus(root: Path, action_key: str, title: str) -> Path:
    _seed_answer_corpus(root)
    corpus_dir = root / "corpus"
    ledger = json.loads((corpus_dir / "action-ledger.json").read_text(encoding="utf-8"))
    ledger[0].update(
        {
            "action_key": action_key,
            "canonical_action": title,
            "vector_terms": {},
            "family_ids": [],
            "thread_uids": [],
        }
    )
    _write_json(corpus_dir / "action-ledger.json", ledger)
    for name in ("family-dossiers.json", "doctrine-briefs.json"):
        _write_json(corpus_dir / name, [])
    return root


def test_curated_synonyms_match_at_token_boundaries_in_action_mode(tmp_path: Path) -> None:
    # "same" (a curated synonym of "duplicate") inside "sesame" is not synonym support.
    sesame = _seed_single_action_corpus(tmp_path / "sesame", "sesame", "Harvest sesame seeds")
    retrieval = search_documents_v4(sesame, "duplicate", mode="action")
    assert all(hit["diagnostics"]["synonym_coverage"] == 0.0 for hit in retrieval["hits"])
    answer = build_answer("duplicate", retrieval, mode="action")
    assert answer["answer_state"] == "abstain"
    assert answer["citations"] == []

    # Standalone curated synonyms still count as support.
    for key, title in (("merge", "Merge records"), ("same", "Same as before")):
        root = _seed_single_action_corpus(tmp_path / key, key, title)
        standalone = search_documents_v4(root, "duplicate", mode="action")
        assert standalone["hits"][0]["diagnostics"]["synonym_coverage"] == 1.0
        standalone_answer = build_answer("duplicate", standalone, mode="action")
        assert standalone_answer["answer_state"] == "grounded"
        assert f"action:{key}" in standalone_answer["citations"]


if __name__ == "__main__":
    unittest.main()
