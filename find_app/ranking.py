"""Score file-level keyword and vector matches, keeping the underlying evidence."""
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from itertools import zip_longest

from .documents import HAN, WHOLE_SIGNATURE

WORDS = re.compile(rf"[{HAN}]+|[^\W_{HAN}]+")
CANDIDATES = 100
MIN_COSINE = 0.45
MAX_GAP = 0.15
RERANK_COUNT = 30
RERANK_PASSAGES = 3
PASSAGE_CANDIDATES = 6


def normalize(string):
    return unicodedata.normalize("NFKC", string).casefold()


def search_terms(value, query=False):
    terms = []
    for match in WORDS.finditer(normalize(value)):
        word = match.group()
        if re.fullmatch(rf"[{HAN}]+", word):
            if not query or len(word) == 1:
                terms.extend(word)
            terms.extend(word[i:i + 2] for i in range(len(word) - 1))
        else:
            terms.append(word)
    return terms


@dataclass(frozen=True)
class Result:
    path: str
    text: str
    keyword: bool
    cosine: float | None
    exact: bool
    rerank_score: float | None = None
    modified: int = 0
    is_dir: bool = False
    highlights: tuple = ()
    missing: bool = False
    size: int | None = None
    block: str = ""
    vector_context: tuple[str, bytes] | None = None
    external: bool = False
    whole_file: bool = False
    vector_floor: float = MIN_COSINE
    vector_gap: float = MAX_GAP
    chunk_mode: str = ""

    @property
    def source(self):
        if self.cosine is None:
            return "关键词"
        return "关键词 + 向量" if self.keyword else "向量"


@dataclass(frozen=True)
class Match:
    passage: int
    score: float


def semantic_weight(query):
    if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", query):
        return 0.05
    if re.fullmatch(r"[a-z0-9_.:/-]+", query) and re.search(r"[0-9_.:/-]", query):
        return 0.10
    if re.fullmatch(r"[a-z]+", query):
        return 0.40
    if len(query) <= 7 and not re.search(r"如何|怎么|为什么|[?？]", query):
        return 0.60
    return 0.85


def literal_pattern(query):
    # Preserve identifier and IP boundaries, including the final octet.
    left = r"(?<![a-z0-9_])" if re.match("[a-z0-9_]", query) else ""
    right = r"(?![a-z0-9_])" if re.search("[a-z0-9_]$", query) else ""
    return re.compile(left + re.escape(query) + right)


def distinct_passages(pairs, limit=RERANK_PASSAGES):
    """Keep the first of overlapping windows or repeated paragraphs."""
    seen = []
    for value, text in pairs:
        text = normalize(text)
        if not text.strip():
            continue
        shingles = {text} if len(text) < 5 else {text[i:i + 5] for i in range(len(text) - 4)}
        if any(len(shingles & old) >= 0.8 * min(len(shingles), len(old)) for old in seen):
            continue
        seen.append(shingles)
        yield value
        if len(seen) == limit:
            return


def aggregate(matches, bodies):
    if len(matches) == 1:
        return matches[0].score
    scores = list(distinct_passages((hit.score, bodies[hit.passage][1]) for hit in matches))
    return 0.8 * matches[0].score + 0.2 * sum(scores) / len(scores) if scores else matches[0].score


def fuse(db, query, lexical, semantic, directory=None, *,
         evidence=None, evidence_limit=RERANK_COUNT, vector_floor=MIN_COSINE):
    passage_ids = {hit.passage for hits in lexical.values() for hit in hits}
    passage_ids.update(hit.passage for hits in semantic.values() for hit in hits)
    if not passage_ids:
        return []
    # Two independent recall routes can exceed older SQLite's 999-variable limit.
    ids = tuple(passage_ids)
    bodies = {}
    for start in range(0, len(ids), 900):
        batch = ids[start:start + 900]
        placeholders = ",".join("?" for _ in batch)
        rows = db.execute(f"""
            SELECT p.id,f.path,p.body,f.modified,f.size,f.signature FROM passages p JOIN files f ON f.id=p.file_id
            WHERE p.id IN ({placeholders})
        """, batch)
        for pid, path, text, modified, size, signature in rows:
            relative = str(Path(path).relative_to(directory)) if directory else path
            bodies[pid] = (relative, text, modified, size, signature)
    query = normalize(query)
    literal = literal_pattern(query)
    tokens = set(list(dict.fromkeys(search_terms(query, query=True)))[:64])
    weight = semantic_weight(query)
    best_bm25 = max((hits[0].score for hits in lexical.values()), default=0)
    ranked = []
    for file_id in lexical.keys() | semantic.keys():
        words = lexical.get(file_id, [])
        keyword = words[0] if words else None
        vectors = semantic.get(file_id, [])
        path, body, modified, size, signature = bodies[keyword.passage if keyword else vectors[0].passage]
        title = normalize(Path(path).name)
        exact_title = query in {title, normalize(Path(path).stem)}
        # A literal occurrence can be in a secondary hit, e.g. after an overview.
        matching_body = next((bodies[hit.passage][1] for hit in (*words, *vectors)
                              if literal.search(normalize(bodies[hit.passage][1]))), None)
        exact = exact_title or bool(literal.search(title)) or matching_body is not None
        lexical_score = 0.0
        if keyword:
            present = set(search_terms(title)) | set(search_terms(body))
            coverage = len(present & tokens) / max(len(tokens), 1)
            strength = keyword.score / best_bm25 if best_bm25 > 0 else 0
            lexical_score = coverage * (0.6 + 0.4 * strength)
            if not exact and (coverage < 0.4 or weight <= 0.1):
                keyword = None
                lexical_score = 0.0

        vector_score = 0.0
        cosine = None
        if vectors:
            cosine = vectors[0].score
            vector_score = aggregate(vectors[:PASSAGE_CANDIDATES], bodies)
            vector_body = bodies[vectors[0].passage][1]
            if not exact and (not keyword or weight >= 0.5):
                body = vector_body
        if matching_body is not None:
            body = matching_body
        if not keyword and not vectors:
            continue
        score = weight * vector_score + (1 - weight) * lexical_score
        if exact:
            score += 1.0
        if exact_title:
            score += 0.5
        result = Result(path, body, bool(keyword) or exact, cosine, exact, modified=modified, size=size,
                        external=directory is None and Path(path).is_absolute(),
                        whole_file=signature in {"whole", WHOLE_SIGNATURE}, chunk_mode=signature.partition(":")[0])
        ranked.append((score, result, file_id))
    ranked.sort(key=lambda pair: (-pair[0], pair[1].path))
    if evidence is not None:
        for _, item, file_id in ranked[:evidence_limit]:
            if item.whole_file:
                continue
            # Give the primary match first choice, then alternate the two recall routes.
            texts = [item.text]
            words = lexical.get(file_id, ())
            vectors = (hit for hit in semantic.get(file_id, ()) if hit.score >= vector_floor)
            for word, vector in zip_longest(words, vectors):
                for hit in (word, vector):
                    if hit:
                        texts.append(bodies[hit.passage][1])
            evidence[item.path] = tuple(dict.fromkeys(texts))
    return [item for _, item, _ in ranked]
