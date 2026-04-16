"""
Core DocuBot class responsible for:
- Loading documents from the docs/ folder
- Building a simple retrieval index (Phase 1)
- Retrieving relevant snippets (Phase 1)
- Supporting retrieval only answers
- Supporting RAG answers when paired with Gemini (Phase 2)
"""

import os
import glob
import logging

logger = logging.getLogger(__name__)


class DocuBot:
    def __init__(self, docs_folder="docs", llm_client=None):
        self.docs_folder = docs_folder
        self.llm_client = llm_client
        logger.info("Loading documents from '%s'", docs_folder)
        self.documents = self.load_documents()   # list of (chunk_id, text)
        logger.info("Loaded %d chunks from %s", len(self.documents), docs_folder)
        self.index = self.build_index(self.documents)
        logger.info("Built inverted index with %d unique tokens", len(self.index))

    # -----------------------------------------------------------
    # Document Loading
    # -----------------------------------------------------------

    def chunk_text(self, text):
        """Split a document into paragraphs on blank lines, drop empties."""
        return [p.strip() for p in text.split("\n\n") if p.strip()]

    def load_documents(self):
        """
        Read every .md and .txt file in docs_folder, split each into
        paragraphs, and return a flat list of (chunk_id, text) tuples.
        chunk_id format: "filename::para_0", "filename::para_1", etc.
        """
        chunks = []
        if not os.path.isdir(self.docs_folder):
            logger.warning("Docs folder '%s' not found, no documents loaded", self.docs_folder)
            return chunks
        for path in glob.glob(os.path.join(self.docs_folder, "*.*")):
            if not (path.endswith(".md") or path.endswith(".txt")):
                continue
            try:
                with open(path, "r", encoding="utf8") as f:
                    text = f.read()
            except OSError as exc:
                logger.error("Failed to read '%s': %s", path, exc)
                continue
            filename = os.path.basename(path)
            for i, para in enumerate(self.chunk_text(text)):
                chunks.append((f"{filename}::para_{i}", para))
            logger.debug("Loaded %s (%d chunks)", filename, len(self.chunk_text(text)))
        return chunks

    # -----------------------------------------------------------
    # Index Construction (Phase 1)
    # -----------------------------------------------------------

    def build_index(self, documents):
        """
        Inverted index: maps each lowercase word to the chunk IDs that contain it.
        { "token": ["AUTH.md::para_2", ...], "database": ["DATABASE.md::para_1"] }
        """
        index = {}
        for chunk_id, text in documents:
            for word in set(text.lower().split()):
                index.setdefault(word, [])
                if chunk_id not in index[word]:
                    index[word].append(chunk_id)
        return index

    # -----------------------------------------------------------
    # Scoring and Retrieval (Phase 1)
    # -----------------------------------------------------------

    def _content_words(self, query):
        """Return lowercase query words that are 3+ characters (filters stop words)."""
        return [w for w in query.lower().split() if len(w) >= 3]

    def score_document(self, query, text):
        """
        Count how many times each content word from the query appears in text.
        More occurrences = higher score = more relevant.
        """
        words = self._content_words(query)
        if not words:
            return 0
        text_lower = text.lower()
        return sum(text_lower.count(w) for w in words)

    def retrieve(self, query, top_k=3, min_score=3):
        """
        Find the top_k most relevant chunks for a query.
        Chunks scoring below min_score are dropped — that's the guardrail.
        Returns a list of (chunk_id, text) sorted best-first.
        """
        words = self._content_words(query)
        if not words:
            return []

        # Use the index to narrow down to chunks that share at least one word
        candidates = set()
        for w in words:
            if w in self.index:
                candidates.update(self.index[w])

        if not candidates:
            return []

        # Score each candidate and keep only those above the threshold
        scored = [
            (self.score_document(query, text), chunk_id, text)
            for chunk_id, text in self.documents
            if chunk_id in candidates
        ]
        scored = [(s, cid, t) for s, cid, t in scored if s >= min_score]
        scored.sort(reverse=True, key=lambda x: x[0])

        results = [(cid, t) for _, cid, t in scored[:top_k]]
        logger.info("Query: '%s' | Candidates: %d | Above threshold: %d | Returned: %d",
                     query, len(candidates), len(scored), len(results))
        return results

    def retrieve_with_confidence(self, query, top_k=3, min_score=3):
        """
        Same as retrieve but also returns a confidence score (0.0 to 1.0)
        based on how well the top results matched the query.
        """
        words = self._content_words(query)
        if not words:
            return [], 0.0

        candidates = set()
        for w in words:
            if w in self.index:
                candidates.update(self.index[w])

        if not candidates:
            return [], 0.0

        scored = [
            (self.score_document(query, text), chunk_id, text)
            for chunk_id, text in self.documents
            if chunk_id in candidates
        ]
        scored = [(s, cid, t) for s, cid, t in scored if s >= min_score]
        scored.sort(reverse=True, key=lambda x: x[0])

        results = [(cid, t) for _, cid, t in scored[:top_k]]

        # Confidence: ratio of query words found in top result vs total query words
        if results:
            top_text = results[0][1].lower()
            hits = sum(1 for w in words if w in top_text)
            confidence = round(hits / len(words), 2)
        else:
            confidence = 0.0

        logger.info("Query: '%s' | Confidence: %.2f | Returned: %d",
                     query, confidence, len(results))
        return results, confidence

    # -----------------------------------------------------------
    # Answering Modes
    # -----------------------------------------------------------

    def answer_retrieval_only(self, query, top_k=3, min_score=3):
        """Mode 2: return raw matching chunks, no LLM."""
        logger.info("Retrieval-only mode for query: '%s'", query)
        snippets = self.retrieve(query, top_k=top_k, min_score=min_score)
        if not snippets:
            logger.warning("No snippets above threshold for query: '%s'", query)
            return "I do not know based on these docs."
        return "\n---\n".join(f"[{cid}]\n{text}\n" for cid, text in snippets)

    def answer_rag(self, query, top_k=3, min_score=3):
        """Mode 3: retrieve first, then let the LLM synthesize from those chunks only."""
        if self.llm_client is None:
            raise RuntimeError(
                "RAG mode requires an LLM client. Provide a GeminiClient instance."
            )
        logger.info("RAG mode for query: '%s'", query)
        snippets = self.retrieve(query, top_k=top_k, min_score=min_score)
        if not snippets:
            logger.warning("No snippets above threshold for query: '%s' — refusing to answer", query)
            return "I do not know based on these docs."
        return self.llm_client.answer_from_snippets(query, snippets)

    # -----------------------------------------------------------
    # Helper for naive LLM mode
    # -----------------------------------------------------------

    def full_corpus_text(self):
        """Concatenate all chunks into one string for Phase 0 naive generation."""
        return "\n\n".join(text for _, text in self.documents)