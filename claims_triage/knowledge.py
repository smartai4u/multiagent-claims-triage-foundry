"""Local knowledge base: the same markdown files that are uploaded to the Foundry vector store.

In Foundry mode the Anomaly & Coverage Agent retrieves rules with the hosted file_search tool.
In mock mode this small TF-IDF retriever stands in for it, so grounding still comes from the
documents and not from the prompt or the code.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_TOKEN = re.compile(r"[a-z0-9_]+")
_STOP = set("a an the and or of to for in on is are be by with as at it this that from must may not no".split())


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP]


@dataclass
class Chunk:
    rule_id: str
    title: str
    text: str
    source: str


def parse_knowledge_files(knowledge_dir: Path) -> list[Chunk]:
    """One chunk per '## <RULE-ID> <title>' section. Used by the local retriever and the index build."""
    chunks: list[Chunk] = []
    for path in sorted(knowledge_dir.glob("*.md")):
        for block in re.split(r"(?m)^## ", path.read_text(encoding="utf-8"))[1:]:
            heading, _, body = block.partition("\n")
            rule_id, _, title = heading.strip().partition(" ")
            chunks.append(Chunk(rule_id, title.strip(), " ".join(body.split()), path.name))
    return chunks


class LocalKnowledgeBase:
    backend = "local-tfidf"
    advisory_min_score = 0.2  # TF-IDF cosine threshold for "related pattern" hits in mock mode

    def __init__(self, knowledge_dir: Path):
        self.chunks = parse_knowledge_files(knowledge_dir)
        docs = [Counter(_tokens(c.rule_id + " " + c.title + " " + c.text)) for c in self.chunks]
        df = Counter(term for doc in docs for term in doc)
        n = len(docs) or 1
        self._idf = {t: math.log((1 + n) / (1 + d)) + 1 for t, d in df.items()}
        self._vectors = [self._vec(doc) for doc in docs]

    def _vec(self, counts: Counter) -> dict[str, float]:
        vec = {t: c * self._idf.get(t, 0.0) for t, c in counts.items()}
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {t: v / norm for t, v in vec.items()}

    def get(self, rule_id: str) -> Chunk | None:
        return next((c for c in self.chunks if c.rule_id.upper() == rule_id.upper()), None)

    def search(self, query: str, top_k: int = 3, min_score: float = 0.08) -> list[tuple[Chunk, float]]:
        q = self._vec(Counter(_tokens(query)))
        scored = [(c, sum(w * v.get(t, 0.0) for t, w in q.items())) for c, v in zip(self.chunks, self._vectors)]
        scored.sort(key=lambda x: x[1], reverse=True)
        return [(c, round(s, 3)) for c, s in scored[:top_k] if s >= min_score]
