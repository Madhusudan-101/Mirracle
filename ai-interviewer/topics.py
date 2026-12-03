# topics.py
# A bank of interview topics per domain (~15-20 each) and a deterministic
# selector that picks a varied subset for each practice session.
#
# The LLM never chooses topics. The seed (derived from user_id + attempt
# count) makes the selection reproducible but different each session.
# Previously-used topic IDs are avoided so consecutive practice interviews
# feel fresh.
from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence


@dataclass(frozen=True)
class Topic:
    id: str
    text: str


# ── Topic banks ──────────────────────────────────────────────────────────

TOPIC_BANK: Dict[str, List[Topic]] = {
    "ai_ml": [
        Topic("aiml-supervised-vs-unsupervised", "Supervised vs unsupervised vs reinforcement learning, with a concrete example of when each is used in a real product."),
        Topic("aiml-overfitting", "How to detect and address overfitting in a model they built; listen for specific techniques (regularization, cross-validation, dropout, more data)."),
        Topic("aiml-productionizing", "Taking a model from prototype/notebook to production: challenges like data drift, latency, or scaling."),
        Topic("aiml-model-tradeoffs", "Tradeoffs between a large pretrained model (e.g. a transformer) versus a smaller custom model, and how to decide."),
        Topic("aiml-evaluation-metrics", "Evaluation metrics beyond accuracy: precision, recall, F1, AUC, and when each matters."),
        Topic("aiml-embeddings", "Embeddings and vector search: how they work, when to use them, and practical tradeoffs (dimensionality, similarity measures)."),
        Topic("aiml-transfer-learning", "Transfer learning and fine-tuning: when to use a pretrained model vs training from scratch, and how to adapt it."),
        Topic("aiml-data-pipelines", "Designing a data pipeline for ML: data collection, cleaning, feature engineering, and versioning."),
        Topic("aiml-gradient-descent", "Gradient descent variants (SGD, Adam, learning rate scheduling) and when each is appropriate."),
        Topic("aiml-regularization-deep", "Regularization techniques in depth: L1 vs L2, dropout, batch normalization, and their effects on the loss landscape."),
        Topic("aiml-model-interpretability", "Model interpretability: SHAP, LIME, attention visualization, and when interpretability is essential."),
        Topic("aiml-data-drift", "Detecting and handling data drift in production ML systems: monitoring, alerts, and retraining strategies."),
        Topic("aiml-distributed-training", "Distributed training: data parallelism, model parallelism, and the communication overhead tradeoffs."),
        Topic("aiml-nlp-fundamentals", "NLP fundamentals: tokenization, word embeddings, attention mechanisms, and the transformer architecture."),
        Topic("aiml-recommender-systems", "Recommender systems: collaborative filtering, content-based, and hybrid approaches with real-world tradeoffs."),
        Topic("aiml-ab-testing-ml", "A/B testing ML models in production: online vs offline evaluation, statistical significance, and guardrail metrics."),
    ],
    "web_dev": [
        Topic("web-url-to-render", "What happens between typing a URL and the page fully rendering on screen."),
        Topic("web-rest-vs-graphql", "REST vs GraphQL: tradeoffs and when to pick one over the other."),
        Topic("web-debugging-story", "A challenging bug or performance issue they debugged in a web app, and how they found and fixed it."),
        Topic("web-realtime-architecture", "Frontend architecture for a real-time collaborative app and keeping multiple users' views in sync."),
        Topic("web-caching-layers", "Caching strategies: browser cache, CDN, server-side, and cache invalidation challenges."),
        Topic("web-auth-patterns", "Authentication patterns: session-based vs JWT, OAuth2, and security tradeoffs of each."),
        Topic("web-performance-optimization", "Frontend performance: critical rendering path, code splitting, lazy loading, and Core Web Vitals."),
        Topic("web-state-management", "State management in complex SPAs: local vs global state, when to use a state library, and reactivity patterns."),
        Topic("web-accessibility", "Building accessible web applications: ARIA, keyboard navigation, screen reader testing, and common pitfalls."),
        Topic("web-css-architecture", "CSS architecture at scale: BEM, CSS modules, utility-first (Tailwind), and when each approach works best."),
        Topic("web-websockets-sse", "Real-time communication: WebSockets vs SSE vs long polling, with concrete use cases for each."),
        Topic("web-security-xss-csrf", "Web security: XSS, CSRF, CSP, and how to defend against each in a modern frontend."),
        Topic("web-testing-strategies", "Frontend testing strategies: unit, integration, e2e, and how to decide what level to test at."),
        Topic("web-ssr-csr-ssg", "Server-side rendering vs client-side rendering vs static generation: tradeoffs and when to use each."),
        Topic("web-api-versioning", "API versioning strategies, backward compatibility, and migration patterns."),
        Topic("web-micro-frontends", "Micro-frontends: when they help, the integration patterns, and the operational overhead."),
    ],
    "dsa": [
        Topic("dsa-two-sum", "Finding two numbers in an array that add up to a target value (two-sum), and its time complexity."),
        Topic("dsa-data-structure-tradeoffs", "Comparing a hash map, a balanced BST, and a heap, with a scenario where each is the best choice."),
        Topic("dsa-hardest-problem", "The hardest algorithmic problem they solved, their approach, and how they optimized it."),
        Topic("dsa-cycle-detection", "Detecting a cycle in a linked list using only O(1) extra space (Floyd's algorithm)."),
        Topic("dsa-bfs-dfs", "BFS vs DFS: when to use each, their space/time complexity, and a problem suited to each."),
        Topic("dsa-dynamic-programming", "A dynamic programming problem they solved: how they identified the subproblems and built up the solution."),
        Topic("dsa-greedy-vs-dp", "When a greedy approach works vs when you need dynamic programming, with concrete examples."),
        Topic("dsa-graph-algorithms", "Graph algorithms: shortest path (Dijkstra, Bellman-Ford), MST, and when each applies."),
        Topic("dsa-sorting-tradeoffs", "Sorting algorithm tradeoffs: quicksort vs mergesort vs heapsort, stability, and worst-case guarantees."),
        Topic("dsa-sliding-window", "The sliding window technique: how it works, when to apply it, and its complexity savings."),
        Topic("dsa-binary-search-variants", "Binary search beyond sorted arrays: rotated arrays, finding boundaries, and search space problems."),
        Topic("dsa-stack-queue-applications", "Real applications of stacks and queues: expression evaluation, BFS, monotonic stacks."),
        Topic("dsa-trie-applications", "Tries: when they outperform hash maps, autocomplete, and prefix matching problems."),
        Topic("dsa-backtracking", "Backtracking: generating permutations, subsets, or solving constraint-satisfaction problems."),
        Topic("dsa-union-find", "Union-Find (disjoint sets): path compression, union by rank, and practical problems it solves."),
        Topic("dsa-bit-manipulation", "Bit manipulation tricks: checking powers of 2, counting set bits, XOR techniques."),
    ],
}


# How many technical topics to pick (excluding intro and closing).
TOPICS_PER_SESSION = 4


def _make_seed(raw_seed: str) -> int:
    return int(hashlib.sha256(raw_seed.encode()).hexdigest()[:16], 16)


def select_topics(
    domain: str,
    seed: str,
    used_topic_ids: Sequence[str] = (),
) -> List[Topic]:
    """Pick TOPICS_PER_SESSION topics from the bank, avoiding recently used ones.

    Deterministic for the same seed. Falls back to the full bank if too many
    topics have been used (never returns fewer than TOPICS_PER_SESSION).
    """
    bank = TOPIC_BANK.get(domain, [])
    if not bank:
        return []

    rng = random.Random(_make_seed(seed))
    used = set(used_topic_ids)

    fresh = [t for t in bank if t.id not in used]
    if len(fresh) < TOPICS_PER_SESSION:
        fresh = list(bank)

    rng.shuffle(fresh)
    return fresh[:TOPICS_PER_SESSION]
