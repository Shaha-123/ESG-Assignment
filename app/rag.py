"""Hybrid retrieval: char-n-gram TF-IDF (or embeddings if ESG_EMBED=1 and sentence-transformers is installed) fused with BM25
via reciprocal-rank fusion, with period / facility / document filters."""
import os, re, numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from rank_bm25 import BM25Okapi

def tok(t): return re.findall(r"[a-z0-9]+", t.lower())

class Index:
    def __init__(self, chunks):
        self.chunks = chunks
        texts = [c["text"] for c in chunks] or ["empty"]
        self.emb = None
        if os.getenv("ESG_EMBED") == "1":
            try:
                from sentence_transformers import SentenceTransformer
                self.model = SentenceTransformer("all-MiniLM-L6-v2")
                self.emb = self.model.encode(texts, normalize_embeddings=True)
            except Exception:
                self.emb = None
        self.tf = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True).fit(texts)
        self.M = self.tf.transform(texts)
        self.bm = BM25Okapi([tok(t) or ["_"] for t in texts])

    def scores(self, query):
        dense = (self.M @ self.tf.transform([query]).T).toarray().ravel()
        if self.emb is not None: dense = dense + self.emb @ self.model.encode([query], normalize_embeddings=True)[0]
        return dense, np.asarray(self.bm.get_scores(tok(query) or ["_"]))

    def search(self, query, k=5, year=None, facility=None, doc_ids=None):
        if not self.chunks: return []
        dense, sparse = self.scores(query)
        ok = [i for i, c in enumerate(self.chunks)
              if (not doc_ids or c["doc_id"] in doc_ids)
              and (not year or not c["meta"].get("ctx_year") or c["meta"].get("ctx_year") == year or year in c["text"])
              and (not facility or facility.lower() in c["text"].lower())]
        fused = {}
        for arr in (dense, sparse):
            for r, i in enumerate(sorted(ok, key=lambda i: -arr[i])[:50]): fused[i] = fused.get(i, 0) + 1 / (60 + r)
        top = sorted(fused, key=lambda i: -fused[i])[:k]
        return [dict(self.chunks[i], score=round(fused[i], 4), cosine=round(float(dense[i]), 3)) for i in top]
