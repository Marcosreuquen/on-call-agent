from collections import Counter
from math import log

from app.domain.incidents import Evidence
from app.retrieval.documents import documents, tokens


def local_search(query: str) -> list[Evidence]:
    docs = documents()
    terms = set(tokens(query))
    corpus = [Counter(tokens(f"{doc.section} {doc.content}")) for doc in docs]
    if not corpus or not terms:
        return []
    average = sum(counts.total() for counts in corpus) / len(corpus)
    frequencies = {term: sum(term in counts for counts in corpus) for term in terms}
    weights = {term: log(1 + (len(corpus) - frequency + 0.5) / (frequency + 0.5))
               for term, frequency in frequencies.items()}
    ranked = []
    k1, b = 1.2, 0.75
    for doc, counts in zip(docs, corpus, strict=True):
        length_ratio = counts.total() / average
        score = sum(weights[term] * counts[term] * (k1 + 1) /
                    (counts[term] + k1 * (1 - b + b * length_ratio)) for term in sorted(terms))
        if score:
            title_weight = sum(weights[term] for term in sorted(terms.intersection(tokens(doc.section))))
            ranked.append((score + title_weight, doc.id, doc))
    ranked.sort(key=lambda entry: (-entry[0], entry[1]))
    return [Evidence(ref=doc.ref, text=doc.content, source="rag_local_bm25") for _, _, doc in ranked[:3]]
