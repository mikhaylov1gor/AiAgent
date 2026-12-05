"""Local sparse word/trigram vectors. Cosine retrieval needs no external model."""
import json
import math
import re
from collections import Counter


def vector(text):
    features = Counter()
    for word in re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")):
        features["w:" + word] += 2
        padded = "^" + word + "$"
        features.update("g:" + padded[i:i + 3] for i in range(len(padded) - 2))
    norm = math.sqrt(sum(weight * weight for weight in features.values()))
    return {term: weight / norm for term, weight in features.items()}


def clean_fact(text):
    text = " ".join(text.split())
    if not text or len(text) > 1000 or not vector(text):
        raise ValueError("Факт должен содержать слова и занимать до 1000 символов.")
    return text


def remember(conn, owner, text):
    text = clean_fact(text)
    conn.execute("INSERT INTO ui_facts(owner,text,vector) VALUES (?,?,?) ON CONFLICT(owner,text) DO NOTHING",
                 (owner, text, json.dumps(vector(text), ensure_ascii=False)))


def recall(conn, owner, query, limit=5):
    query_vector = vector(query)
    matches = []
    for row in conn.execute("SELECT text,vector FROM ui_facts WHERE owner=? ORDER BY id DESC", (owner,)):
        stored = json.loads(row["vector"])
        score = sum(weight * stored.get(term, 0) for term, weight in query_vector.items())
        if score > 0.06:
            matches.append((score, row["text"]))
    matches.sort(key=lambda hit: hit[0], reverse=True)
    return [text for _, text in matches[:limit]]
