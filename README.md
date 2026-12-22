# ScholarLens

[![CI](https://github.com/aakashshahani/ScholarLens/actions/workflows/ci.yml/badge.svg)](https://github.com/aakashshahani/ScholarLens/actions/workflows/ci.yml) ![Python](https://img.shields.io/badge/Python-3.12-blue) ![Next.js](https://img.shields.io/badge/Next.js-16-black) ![FastAPI](https://img.shields.io/badge/FastAPI-0.165-009688) ![License](https://img.shields.io/badge/License-MIT-green) [![Live Demo](https://img.shields.io/badge/Live%20Demo-scholarlens--research.vercel.app-6366f1)](https://scholarlens-research.vercel.app)

> **[Live demo →](https://scholarlens-research.vercel.app)**

Most tools that let you "chat with your PDFs" treat the **paper** as the unit of analysis. ScholarLens treats the **claim**. Every paper is decomposed into discrete, falsifiable claims, embedded, compared across papers, and judged by an LLM that classifies whether two claims contradict, support, or nuance each other. The result is a persistent, claim-level knowledge graph that compounds as your library grows: extracted once, reasoned over indefinitely.

Built because I was spending weeks manually cross-referencing papers for my own lab research and got tired of it.

## In plain English

When researchers read a field, the hard part isn't summarising each paper, it's noticing that paper A says a method works and paper B, run under slightly different conditions, says it doesn't. That usually takes weeks of careful reading.

ScholarLens does that reading for you. Give it a set of papers and it pulls out the specific, testable statements each one makes ("method X improved accuracy by 4 points on task Y"), finds statements from different papers that are about the same thing, and has a language model decide whether they agree, disagree, or only agree under certain conditions. The result is a map of where a field is in tension, with every edge traceable to the sentences behind it, plus research questions that come straight out of those disagreements.

## At a glance

| | |
|---|---|
| **What it does** | Splits papers into claims, finds the claims that disagree, explains why, and proposes hypotheses grounded in those conflicts |
| **How well** | The contradiction judge has no held-out score yet. On the 30 hand-labelled pairs its prompt was tuned on, it reaches macro-F1 0.788 (kappa 0.683). Search reaches nDCG@5 0.98 with a reranker, on a small test of 25 queries with 5 to 7 passages each |
| **What it costs to run** | A rescan judges no pair twice, reading any result is a database read, and a similarity pre-filter plus a cap per scan (50 pairs by default, 120 at most) keeps the number of LLM calls bounded: 10 papers of 10 claims each have ~4,500 cross-paper pairs. How many real contradictions the cap leaves out isn't measured. Every Claude call is now priced and logged per feature, and the shared server key stops at a daily dollar cap |
| **How it's built** | FastAPI + Postgres/pgvector (Supabase), Next.js 16, Claude for judgement, Voyage for embeddings and reranking |
| **How it's checked** | 301 tests against a real pgvector database with the paid APIs faked, ruff, a dependency audit and a frontend build on every push |
| **Security** | Per-user isolation tested route by route, bcrypt passwords, session tokens stored only as hashes, encrypted bring-your-own keys, SSRF and upload hardening |

<p align="center"><img src="frontend/public/screenshots/demo.gif" alt="ScholarLens demo, dashboard, knowledge graph, contradictions, hypotheses, search, monitor" width="780"></p>

---

## Results

Two subsystems are each evaluated on their own hand-built gold set, in an eval harness kept separate from the production database. The table says which numbers are measured, which are in-sample and which are estimates.

| Subsystem | Metric | Result |
|-----------|--------|--------|
| Contradiction judge (LLM) | macro-F1 / Cohen's kappa | 0.788 / 0.683 on the 30-pair negotiation set, the set the prompt was tuned on over 4 iterations, so this is in-sample. 12 cross-domain pairs the prompt never saw are the held-out set; the release gates run on them, and they haven't been scored yet |
| Search reranker | nDCG@5 / MRR | **0.959 to 0.982 / 0.980 to 1.000** on a 25-query graded set with deliberate hard negatives. Each query ranks only 5 to 7 passages, so this is an easy test |
| Two-stage pipeline | LLM calls avoided | 10 papers of 10 claims each have ~4,500 cross-paper claim pairs; a BM25 + dense pre-filter picks the closest, and one scan sends 50 of them to the LLM by default, 120 at most (from the settings and that arithmetic, not a measurement) |
| Parallel analysis | waiting time | 6 analyses per paper run at once, so a paper waits for the slowest one instead of all six in a row, at the same API cost (not timed) |
| Embedding choice | decided by measurement | MiniLM kept over BGE on class separation (+0.274 vs +0.141, measured during development with the old local models), then migrated to Voyage AI to remove ~400MB of torch RAM and stop OOM crashes on a 512MB host |

Two subsystems, two independent gold sets, so a metric never borrows credibility from the other.

---

## Features

- **Parallel paper analysis**: Six structured analyses per paper (summary, methods, findings, limitations, key claims, research gaps) run concurrently via `ThreadPoolExecutor`
- **Two-stage contradiction detection**: BM25 + dense hybrid retrieval pre-filters candidate claim pairs; LLM judge classifies surviving pairs (macro-F1 **0.788**, kappa **0.683** on the 30 negotiation pairs the prompt was tuned on; gold set now 42 pairs across 3 domains with a train/test split, the 12 new pairs not yet scored)
- **Evidence-strength scoring**: each claim is scored on the empirical cues it states (study design, sample size, effect size, p-value, hedging) to compute which side of a contradiction is better supported, a transparent second opinion alongside the LLM's verdict
- **Conflict-grounded hypothesis generation**: Hypotheses cite specific contradiction IDs from the database; novelty scored via cosine distance against the library (no LLM self-assessment)
- **Interactive knowledge graph**: Custom JS force simulation (no D3), paper-colored nodes, degree-scaled, hover tooltips, zero LLM calls on re-render
- **Search + answer in one surface**: pgvector cosine retrieval (HNSW-indexed) feeds a Voyage cross-encoder reranker that re-scores `(query, passage)` relevance; calibrated relevance tiers, no fake percentage scores. Returns passages instantly, with an optional answer written only from the six closest passages (scope to the whole library or one paper). Reranking is API-based, so it adds no local model weight
- **Research monitoring**: Watches Semantic Scholar, OpenAlex, and arXiv for new papers matching configured topics (per-topic cadence: daily/weekly/paused); scores candidates against library embeddings; persists results per topic and sends a Gmail digest, as a standalone memory-bounded cron worker. Beyond keyword topics it surfaces **citation alerts** (new papers citing your library) and **author-follow** (new papers by authors you track) via the Semantic Scholar graph, alerts a corpus-wide search engine structurally can't give, because they're native to *your* collection
- **Insight feed**: Pure DB read on every load; zero LLM calls regardless of library size
- **Quotes checked by code**: claim extraction must return a passage copied from the paper, and code (not the model) checks it is really there, forgiving only what PDF extraction does to text (line breaks, hyphenation, curly quotes). A claim whose quote is not found is kept and shown but never compared, so a contradiction can't rest on text the paper doesn't contain (`utils/quote_check.py`)
- **Test the judge**: label a pair of claims before seeing the model's label, then see both. The page shows how often the judge agrees with you, with a 95% range (Wilson) and Cohen's kappa. Verdicts given with the model's label in view are counted apart, because seeing an answer first pulls people towards it
- **Correct a verdict**: give any pair your own label and a note. Exports and shared reports use your label, and drop the model's reasoning where you overruled it
- **Share a report**: a read-only copy of the contradictions page behind an unguessable link, open without an account until its owner deletes it. It carries no name or email, and "checked" marks only what the owner reviewed
- **Your data**: every citation as BibTeX or RIS, every claim with its quote as a CSV, everything as one JSON file, and account deletion that removes it all in one transaction
- **Paid calls are off unless switched on**: without `SERVER_PAID_APIS=on`, nothing is bought with the server's Claude or Voyage key. Uploads, scans, answers and search say they are paused; saved results stay readable
- **Every model call metered**: one module (`utils/llm.py`) makes every Claude call, prices it from the response's token counts, and logs purpose, model, key and dollars to an `llm_usage` table. Calls on the shared server key stop at `SERVER_DAILY_BUDGET_USD` (default $0.50) with a clear 503, counting calls still in flight, and stop if the ledger can't be read ([ADR 2](docs/adr/0002-budget-fails-closed.md)); a user's own key is logged but never capped. `GET /api/admin/llm-usage` reports cost per feature
- **Multi-user + BYOK**: Per-user library isolation, per-user Anthropic keys encrypted at rest with Fernet. Auth is pluggable via `AUTH_PROVIDER`: built-in bcrypt + httpOnly session cookies (default), or Clerk (JWT verification with link-by-identity that preserves an existing library)

---

## Screenshots

The pictures below are from July 2026, before the December redesign: the features are the same, the layout and page names have changed.

**Contradictions**: every place your papers disagree, claim against claim, with the LLM verdict and a computed evidence-strength second opinion.

<img src="frontend/public/screenshots/conflict-map.png" alt="Contradictions, then called the conflict map" width="720">

**Dashboard**: what is in the library and where papers disagree.

<img src="frontend/public/screenshots/dashboard.png" alt="Dashboard" width="720">

**Knowledge graph**: claim-level force simulation (no D3), paper-colored nodes, contradiction/support/nuance edges, with a debate-cluster view.

<img src="frontend/public/screenshots/knowledge-graph.png" alt="Knowledge graph" width="720">

**Search → answer**: retrieve passages by meaning (reranked), then write an answer from the closest ones on demand.

<img src="frontend/public/screenshots/search.png" alt="Search and answer" width="720">

**Research monitor**: new papers matching your topics, plus citation alerts and author-follow native to your own library.

<img src="frontend/public/screenshots/monitor.png" alt="Research monitor" width="720">

**Hypotheses**: conflict-grounded hypotheses that cite specific contradictions, scored for novelty against your library.

<img src="frontend/public/screenshots/hypotheses.png" alt="Hypotheses" width="720">

**Library**: the corpus and its six structured analyses per paper, with one-click export to BibTeX / RIS / APA.

<img src="frontend/public/screenshots/library.png" alt="Library" width="720">

---

## Architecture

```mermaid
flowchart TB
    subgraph fe["Next.js 16 frontend, App Router, TypeScript"]
        UI["Dashboard, Library, Knowledge graph<br/>Contradictions, Hypotheses, Search, Monitor<br/>command palette + localStorage cache (stale-while-revalidate)"]
    end
    UI -->|REST / JSON| API
    subgraph be["FastAPI backend, auth-gated and per-user scoped"]
        API["API layer"]
        API --> PDF["PDFAnalysisAgent<br/>6 parallel LLM calls per paper"]
        API --> CON["ContradictionAgent<br/>2-stage: BM25 + dense, then LLM judge"]
        API --> HYP["HypothesisAgent<br/>conflict-grounded synthesis"]
        API --> IMP["PaperImporter<br/>Semantic Scholar + OpenAlex + arXiv"]
        API --> MON["MonitoringAgent<br/>topic watch + Gmail digest cron worker"]
    end
    PDF --> DB
    CON --> DB
    HYP --> DB
    IMP --> DB
    MON --> DB
    subgraph data["Supabase: Postgres + pgvector"]
        DB[("users, sessions, papers<br/>chunks, claims, relationships, hypothesis_cache<br/>embeddings: 1024-dim, voyage-3.5-lite")]
    end
```

The sections below walk through each stage in depth.

### 1. PDF ingestion and chunking

Papers are ingested via **PyMuPDF** (`fitz`) with column-aware extraction. The extractor applies several post-processing steps to improve text quality from academic PDFs:

- **Dynamic two-column detection**: word x-positions are bucketed to locate the actual column gutter on each page, then words are ordered down the left column before the right. This replaced a fixed 50%-page split that broke on papers with off-center or single-column layouts.
- Hyphenation repair across line breaks, plus a missing space restored after sentence punctuation (`results.The` becomes `results. The`); deliberately no camelCase or letter/digit splitting, which would corrupt names like `ResNet50`, `GPT4o` and `F1`
- Section detection via regex patterns matching standard academic headings (Abstract, Introduction, Methods, Results, Discussion, Conclusion, References), applied only to heading-like lines (short, with any words after the keyword title-cased) so a body sentence such as "Results show that..." never switches sections
- **References and appendix sections are excluded** from indexing and search, they add citation noise and dilute retrieval quality without carrying claims
- Overlap-preserving chunking at ~500 tokens with a 50-word overlap, flushing on section boundaries so chunks don't span major structural divides

Each chunk is stored in Postgres with its paper ID, section label, page number, and token count. Chunks are embedded and stored in pgvector for semantic retrieval.

Extraction quality sets the ceiling on every downstream feature, so the column-detection work was prioritized accordingly, it propagates through chunking, embeddings, claim extraction, and contradiction detection.

---

### 2. Parallel analysis pipeline

When a paper is uploaded, six structured analyses are produced concurrently via a `ThreadPoolExecutor`. Each is a single targeted LLM call with a specific system prompt:

| Analysis type | What it extracts |
|--------------|-----------------|
| `summary` | Objective, approach, and key results in structured prose |
| `methods` | Study design, sample characteristics, measures, statistical approach |
| `findings` | Quantitative results with effect sizes and confidence levels where reported |
| `limitations` | Author-acknowledged and inferred constraints on generalizability |
| `key_claims` | 4-6 falsifiable claims stated or strongly implied by the paper |
| `research_gaps` | Open questions and directions explicitly or implicitly identified |

They run concurrently, so a paper waits for the slowest of the six rather than the sum of all six, at the same API cost. Each result is saved to Postgres as soon as it arrives; if a run fails midway, the finished analyses survive.

The analyses and claim extraction read the first 32,000 characters of a paper (the model is told the text was cut). Everything after that is still chunked, embedded and searchable, but claims from it aren't extracted, so a long paper's later sections don't take part in contradiction detection.

Analysis content is stripped of LLM scaffolding artifacts (markdown headers, bold markers, uppercase label lines) before being returned to the frontend, so the UI renders clean prose rather than raw prompt structure.

---

### 3. Claim extraction from source text

The contradiction pipeline requires atomic, falsifiable claims. Extracting these from a paper's own summary analyses (the "telephone game" approach) degrades quality because you're comparing the model's paraphrase of a paraphrase. ScholarLens extracts claims directly from the paper's source text instead.

The extraction prompt asks the model to identify claims as self-contained, evidence-grounded statements, each one should be falsifiable in principle and include its supporting evidence where available (effect size, sample size, p-value, experimental conditions).

**Cache behavior:** Claims are extracted once per paper and persisted to a `claims` table. Subsequent contradiction scans, graph builds, and hypothesis generations read from the cache, no re-extraction, no redundant API calls. Cache is invalidated when a paper is re-analyzed or deleted.

---

### 4. Two-stage contradiction detection

Naïvely comparing every claim against every other claim is O(n²) in LLM calls. With 10 papers and 10 claims each, that's 4,500 potential calls. ScholarLens uses a two-stage pipeline that reduces this to a small fraction.

#### Stage 1: Hybrid retrieval pre-filter (cheap)

All claims are embedded using **Voyage AI** (`voyage-3.5-lite`, 1024 dims). Stage 1 runs **two retrievers in parallel** and unions their candidate pairs:

- **Dense (Voyage AI):** cosine similarity between every cross-paper claim pair, computed via numpy matrix multiply then filtered by threshold; pairs above the threshold survive.
- **BM25 (`rank-bm25`):** lexical retrieval over the same claim set, catching pairs that share key terms but sit far apart in embedding space.

Each surviving pair is tagged with a `retrieval_source` (`dense`, `bm25`, or `both`) so coverage from each retriever is measurable. The dense pass alone misses vocabulary-distant but conceptually related claims; BM25 recovers them (e.g. "transformer attention degrades on long sequences" vs "BERT fails beyond 512 tokens"). The two together feed Stage 2.

The dense threshold is exposed as three presets in the UI:
- **Quick** (0.55): fast, may miss conceptually related but vocabulary-distant claims
- **Balanced** (0.50, default): good coverage for most libraries
- **Deep** (0.40): catches more distant relationships, takes longer

**Embedding model history:** The system was originally built with local `sentence-transformers` (MiniLM-L6-v2), then evaluated BGE-base as a potential upgrade (BGE-base compressed similarity scores upward, reducing class separation on the narrow-domain corpus, separation dropped from +0.274 to +0.141, so MiniLM was retained). The current model is **Voyage AI** (`voyage-3.5-lite`), migrated to eliminate the ~400MB torch RAM overhead that caused OOM crashes on Render's free tier. Voyage produces higher-quality embeddings and runs as an API call, removing the local model dependency entirely.

#### Stage 2: LLM judgment (expensive, rare)

Surviving pairs are sent to Claude with a structured prompt that asks for a 4-way classification:

- **contradiction**: the claims make incompatible assertions about the same phenomenon
- **nuance**: the claims partially agree but differ in scope, conditions, or population
- **support**: the claims independently converge on the same finding
- **unrelated**: the surface similarity was misleading; the claims address different things

For each pair the model also produces:
- `category`: methodological / findings / theoretical / scope
- `explanation`: 2-3 sentences on the nature of the relationship
- `stronger_evidence`: which claim has more robust support, or "neither"
- `resolution`: one sentence on how future research could resolve the conflict

**Computed evidence strength.** Alongside the model's `stronger_evidence` verdict, a deterministic score is computed for each claim from the empirical cues it states, study design (RCT > cohort > case study), sample size, effect size, p-value, confidence intervals, and hedging language. It yields a 0-1 strength plus the named signals that produced it, and an `evidence_gap` indicating which side is better supported. This is a transparent second opinion (no model call), surfaced as chips in the Conflict Map; see `utils/evidence_strength.py`.

**Prompt engineering:** The contradiction judge went through four iterations tracked against a formal eval set (see Evaluation section). The current prompt uses a decision tree structure that first distinguishes proxy vs. orthogonal measurements before asking for the contradiction classification, and includes six few-shot examples targeting the nuance/contradiction boundary, the hardest case for the model.

**Cache behavior:** Judged relationships are persisted to a `relationships` table keyed on the sorted pair of claim IDs (`claim_lo`, `claim_hi`). A scan loads every already-judged pair in its scope with one query, so re-running a scan on the same papers costs zero judgment calls for pairs already seen. The upsert is idempotent, running the scan twice produces one row, not two. Genuinely new pairs (and papers that still need claim extraction) are sent to the model a few at a time in parallel: same total cost, much shorter wall-clock time.

---

### 5. Formal evaluation harness

The contradiction engine has a formal eval harness that runs independently of the production database.

**Gold set:** 42 hand-labeled claim pairs across three domains, the original 30 from the negotiation-AI literature plus 12 cross-domain pairs (information-retrieval and LLM-reasoning). The negotiation set covers all four classes (6 contradiction, 9 support, 9 nuance, 6 unrelated), so nuance, the hardest class, gets more pairs; the cross-domain pairs exist to test generalization beyond the domain the prompt was tuned on. A deterministic hash-based train/test split lets you tune prompts on `train` and report on a held-out `test` split, and `run_eval.py` takes `--split` and `--domain` flags, printing per-domain macro-F1 so generalization is visible rather than hidden in one pooled number.

**Harnesses:**
- `eval/run_eval.py` scores **Stage 2** (the LLM judge) by feeding gold pairs straight to `judge_pair(pair, use_cache=False)`, bypassing both the in-memory cache and the DB read/write path. Eval runs never contaminate production data and always hit the LLM fresh.
- `eval/stage1_separation.py` scores **Stage 1 retrieval separation** independently. This split exists because the Stage 2 harness feeds gold pairs directly to the judge, so any retrieval-threshold sweep measured against Stage 2 macro-F1 would produce a flat line, retrieval has to be measured on its own. It is historical: it imports `sentence-transformers` from the MiniLM days, which `requirements.txt` no longer installs.
- `eval/rerank_eval.py` scores the **search reranker** (nDCG/MRR over a separate graded gold set), see the Semantic search section.

**Metrics:** 4-way macro-F1 (treats all classes equally regardless of frequency), Cohen's kappa (agreement corrected for chance), and binary tension F1 collapsing {contradiction, nuance} vs. {support, unrelated}. The table below was measured on the negotiation-AI set (the cross-domain pairs were added afterward to test generalization, not to move these numbers).

| Version | Macro-F1 | Kappa | Binary Tension F1 |
|---------|----------|-------|-------------------|
| Baseline (summary-based claims) | 0.690 | 0.552 | 0.774 |
| Task 2 (grounded claims, evidence fields) | 0.648 | 0.513 | 0.733 |
| Task 2b (nuance prompt v1) | 0.644 | 0.500 | 0.857 |
| **Task 2c (nuance prompt v2, current)** | **0.788** | **0.683** | **0.857** |

Key improvements in Task 2c:
- Contradiction F1: 0.400 → 0.833 (decision tree + proxy-vs-orthogonal distinction)
- Nuance F1: 0.286 → 0.696 (6 few-shot examples targeting boundary cases)
- Kappa 0.683 = substantial agreement on a genuinely hard 4-class problem

**Note on Task 2 regression:** Moving from summary-based to source-text claim extraction initially hurt performance (0.690 → 0.648). The extracted claims were more precise but also more verbose and statistically dense, making the nuance/contradiction boundary harder to navigate without targeted prompt engineering. Tasks 2b and 2c address this, the final result outperforms the summary-based baseline on all metrics.

**Held-out set and release gates.** The original 30 pairs carry `tuned_on` (the prompt was iterated on them), so their score is in-sample and is never the headline. Every run reports tuned and held-out pairs separately, and `eval/gates.py` decides whether a judge change can ship using the held-out pairs only: macro-F1 at least 0.70, Cohen's kappa at least 0.60, tension recall at least 0.90, contradiction recall at least 0.66, and no class below F1 0.40 (a class with fewer than 3 gold pairs is reported, not gated). Each threshold has its reason written next to it. The run also prints a bootstrap 95% interval on macro-F1, because on 12 pairs that interval is wide and the reader should see it, plus what the run cost from the usage ledger. `python eval/run_eval.py --split heldout` scores only the held-out pairs and writes `eval/gate_report.json`.

---

### 6. Hypothesis generation with conflict grounding

The hypothesis agent reads directly from the persisted contradiction results rather than re-reading the papers. This is what makes provenance traceable: a hypothesis cites specific conflict IDs that are verifiable in the database, not inferred from raw text.

**Conflict context preparation:** Relationships are fetched from the `relationships` table and formatted for the model using short sequential labels (`[CONFLICT_1]`, `[CONFLICT_2]`) rather than UUIDs. This prevents UUID strings from bleeding into the model's prose output, a real failure mode where the model echoes identifier strings into its generated rationale. A `label_to_real` mapping converts labels back to real IDs after parsing.

**Post-parse validation:** Cited conflict labels are validated against the actual set of labels passed in. The model occasionally fabricates label references, these are silently dropped. Only verified conflict IDs survive into the stored hypothesis.

**Novelty scoring:** Rather than asking the model to self-assess novelty (unreliable, it tends toward high), novelty is computed as cosine distance between the hypothesis embedding and the nearest chunk in the library via pgvector. All hypothesis statements are batch-embedded in a single Voyage API call, then each is scored against the library using the pre-computed vector. A hypothesis very close to existing library content scores low novelty; one in unexplored territory scores high.

**Runs, not a cache:** every generation is stored permanently in a `hypothesis_runs` table (browsable history in the UI). An identical request (same research question and paper scope) within five minutes returns the stored run instead of calling the model again; anything else generates fresh. `GET /api/hypotheses` returns the latest run (zero LLM calls), and the export endpoints read the same runs. The conflict context handed to the model is capped (contradictions first, newest first) so a large library can't blow up the prompt.

---

### 7. Knowledge graph

The knowledge graph endpoint assembles nodes and edges from the claims and relationships tables. It is **read-only by default** (`compute=false`): edges come straight from the persisted relationships table, zero LLM calls, no writes. Passing `compute=true` runs the live two-stage pipeline to expand coverage deliberately.

Nodes are claims filtered to only those with at least one edge; isolated claims are excluded since they add visual noise without conveying information. Edges are persisted relationships colored by type (red = contradiction, green = support, amber = nuance).

The frontend runs a custom JavaScript force simulation with centering, repulsion, spring, and damping forces, paper-colored rings, degree-scaled nodes, hover tooltips, and a contextual inspector rail. No D3 dependency; the simulation runs entirely in the browser against the JSON payload the backend returns.

---

### 8. Semantic search and relevance tiers

Search runs in two stages. **Stage 1 (retrieve):** the query is embedded via **Voyage AI** (`voyage-3.5-lite`, `input_type="query"`) and pgvector returns a wide candidate pool by **cosine distance** using the `<=>` operator, accelerated by an **HNSW index** (`vector_cosine_ops`) so lookups stay sub-linear as the corpus grows. **Stage 2 (rerank):** those candidates are re-scored by a **Voyage cross-encoder reranker** (`rerank-2.5-lite`), which reads each `(query, passage)` pair jointly, a far better relevance signal than cosine distance for jargon-dense academic text. The reranker is an API call (no local cross-encoder weights, so it stays within the free-tier memory budget) and degrades gracefully to pure vector ordering if unavailable. A self-contained eval (`eval/rerank_eval.py`) measures the lift over a 25-query, ~150-passage graded gold set spanning ~10 research domains with deliberate hard negatives (passages that share the query's terms but answer the wrong question): reranking raises **nDCG@5 from 0.959 to 0.982** and **MRR from 0.980 to 1.000**.

Relevance is still reported as a tier rather than a percentage, using thresholds calibrated for voyage-3.5-lite on narrow-domain academic text:

- **Highly relevant**: distance < 0.35
- **Related**: 0.35 ≤ distance < 0.55
- **Tangential**: distance ≥ 0.55

The previous implementation showed `(1 - cosine_distance) * 100` as a percentage. This implied calibrated precision that doesn't exist; tiers claim only what the model can support. The raw distance is still returned (`relevance_score`) so the frontend can sort or filter, but it isn't shown as a headline number.

**One surface, two depths.** A query first returns ranked passages (fast, no LLM); an *Answer this* action then writes a short answer from the six closest passages (references and appendices left out) via the single-pass RAG endpoint, with those passages shown as its sources. A scope selector restricts both retrieval and the answer to the whole library or a single paper. (Search and the former separate Ask tab are now one surface, a researcher has a question, not a mode to pick.)

---

### 9. Research monitoring

The monitoring agent searches Semantic Scholar, OpenAlex, and arXiv (in that priority order) for papers matching configured keywords, filters out papers already in the library by title-key deduplication, and ranks the rest with the Voyage cross-encoder, reading the topic (its name and keywords) against each abstract. Papers scoring below 0.45 are dropped as off-topic, 0.65 and above is "highly relevant", and at most ten are kept per topic so the digest stays readable. Cosine similarity to the library was the original scorer, but Voyage compresses every academic abstract into a narrow band of similarities, so a cardiology paper scored as high as a negotiation one; it's now only the fallback when the reranker is unavailable (with a stricter 0.5 threshold). Each kept paper also names its nearest paper in your library ("Related to: ..."), found by vector search. Per-source failures are reported explicitly (a `SourceUnavailable` exception and a `sources_failed` field surface an arXiv-down banner rather than silently returning empty results), and queries are sanitised before dispatch. When Gmail credentials are configured, the agent sends an HTML digest email via SMTP after each scan, with honest `email_sent`/`email_error` status reporting.

**Bounded, off-process execution.** The scan streams through topics one at a time, persisting each topic's results to a `monitor_results` table before moving on, so peak memory never holds every topic's results at once, and the page loads instantly from the DB (`GET /api/monitor/results`) rather than re-scanning. The whole scan runs as a standalone, memory-bounded cron worker (`python -m jobs.run_monitor`) so the heavy work stays off the web process, the source of the original OOM kills on Render's free tier. An in-process APScheduler fallback exists for single-dyno deploys, gated by `ENABLE_INPROCESS_MONITOR`. Each saved topic carries a **cadence** (daily / weekly / paused) that the worker honors, so high-traffic topics don't flood the digest.

**Citation alerts & author-follow.** Beyond keyword topics, the monitor surfaces two alerts that are native to a *personal* library and have no equivalent in a corpus-wide search tool: papers that newly **cite** the user's library (each library paper with a DOI or arXiv id is resolved on the Semantic Scholar citation graph, then its citers are pulled and deduped against the library) and new papers by **followed authors** (resolved by name via S2 author search). Both run as background jobs and feed the same one-click "add to library" path.

---

### 10. Persistence and cost control

The cost model for a naive implementation is brutal: every page load re-extracts claims, re-judges relationships, re-generates hypotheses. ScholarLens uses a two-table Postgres cache (`claims`, `relationships`) with these guarantees:

- A claim is extracted at most once per paper
- A relationship is judged at most once per claim pair (idempotent upsert keyed on sorted claim ID pair)
- The insight feed is a pure DB read, zero LLM calls per load regardless of library size
- The knowledge graph reads from cache by default, no new LLM calls on re-render
- Cached hypotheses are returned via `GET /api/hypotheses`, zero LLM calls on revisit

Cache invalidation: deleting a paper cascades its claims (FK) and purges their relationships; re-analyzing a paper explicitly clears stale claims and relationships before re-running.

The frontend mirrors this with localStorage caching (24-hour TTL, version-based busting, library-fingerprint cache-busting) for papers, contradiction results, graph payloads and monitor results, so results survive tab switches and full page reloads. Every data-fetching tab uses a stale-while-revalidate pattern: cached data renders instantly, a background fetch updates it silently. The dashboard fires all API calls in parallel via `Promise.allSettled`.

---

### 11. Security, authentication, and multi-tenancy

ScholarLens is multi-user: every account has its own private library, and the backend is hardened against the common web-app attack classes.

**Authentication.** Pluggable via `AUTH_PROVIDER`. The default is **email + password**: passwords hashed with **bcrypt** (never plaintext); on login the server issues an opaque 256-bit session token in an **httpOnly + Secure + SameSite** cookie, httpOnly so JavaScript can't read it (defangs token theft via XSS), Secure so it's only sent over HTTPS, SameSite configurable via env var (`none` in production for cross-origin Vercel→Render requests). Sessions live server-side in a `sessions` table, stored as a SHA-256 digest of the token rather than the token itself (a leaked copy of the table can't be replayed as a cookie), and rotate on each login. Where browsers block third-party cookies (a Vercel frontend talking to a Render API), the same token is also kept client-side and sent as an `Authorization: Bearer` header; logout revokes the server session either way, and an expired session drops the UI back to the sign-in screen. Setting `AUTH_PROVIDER=clerk` instead verifies a **Clerk** session JWT (RS256 via the JWKS endpoint, issuer-checked) and resolves it to the internal user, linking by clerk-id first, then **verified** email, so an existing library is preserved across the switch and an unverified address can never inherit another user's data. Either way a single FastAPI dependency (`get_current_user`) gates every protected endpoint, and the internal `user_id` stays the durable key for all data, so the provider can change without re-keying anything.

**Per-user data isolation.** Every paper carries a `user_id`; claims and relationships inherit ownership through their paper. Direct-object endpoints (`GET`/`DELETE /api/papers/{id}`) verify ownership and return `404` (not `403`) for another user's resource, so the API never reveals that an id exists. Aggregate features, search, contradictions, hypotheses, graph, insights, monitor, are scoped to the caller's paper IDs, closing the IDOR (insecure direct object reference) bug class.

**BYOK (bring-your-own-key).** Each user can store their own Anthropic key, encrypted at rest with **Fernet** (the encryption key lives in the environment, never the database). That user's LLM calls then run on their key; users without one fall back to the server key. The plaintext key is never returned to the client (settings shows a boolean + mask) and is validated without spending tokens via `models.list()`.

**Abuse protection.** Expensive endpoints carry **rate limits** (`slowapi`, keyed per account when signed in and per IP otherwise), uploads, contradiction/hypothesis generation, search, monitor, and login (brute-force defense), plus a global backstop. Uploads are validated by **magic bytes** (`%PDF-`), size-capped via a bounded read, and written under a generated UUID filename so a hostile client filename can't escape the upload directory (**path-traversal** defense); the file is deleted once its text is extracted. Paper import downloads are **SSRF**-guarded: every hostname must resolve only to public addresses, each redirect hop is re-validated, and the body is streamed under the same size cap. Monitor digests can only be emailed to the account's own addresses. Admin endpoints are gated behind an environment token and fail closed when unset. All DB queries are parameterized (no SQL injection); rendered text relies on React's default escaping, and the few hand-built HTML strings (analysis markdown, the printable hypothesis report) escape every model-generated value first (no XSS); the localStorage cache is namespaced per user and cleared on logout. Row Level Security is enabled on every table so Supabase's public PostgREST API exposes nothing.

---

### 12. Read-only demo library

`POST /api/auth/demo` signs a visitor into a shared demo account with a short session of their own, so someone can look around a fully analysed library without creating an account. The account is read-only by construction rather than by convention: the auth dependency refuses any write or token-spending request from it (search, the read-only graph and the insight feed are the exceptions), graph compute is ignored, its rate limits key on each visitor's IP instead of the shared account, and its password is random and never stored anywhere. `python -m jobs.seed_demo` builds the library from nine open-access papers that disagree with each other (whether language models can correct their own reasoning, and when chain-of-thought helps). Until that account exists, `GET /api/auth/demo` reports no demo and the frontend hides the button.

---

## Testing

`tests/` has 301 tests that run the real FastAPI app against a real Postgres with pgvector, because ownership checks, the relationship upsert and vector search are all SQL. Only the paid APIs are replaced: a fake Anthropic client answers each agent's prompt in the shape that agent parses and counts its calls, and a fake Voyage client produces deterministic bag-of-words embeddings. Counting calls is what lets the tests check the cost promises above directly.

- **Isolation:** another user's paper is a 404 on every route, aggregates (search, conflicts, graph) come back empty, jobs are private (and kept in Postgres, so a finished result survives a restart), and `/api/health` leaks nothing about other libraries.
- **Accounts:** cookie flags, rotation on login, bearer fallback, logout and expiry, sessions not stored in plaintext, BYOK keys encrypted and never returned, Opus never run on the server key.
- **Hostile input:** PDFs built to use up memory or time, odd characters and malformed AI answers, renamed non-PDFs, wrong extensions, oversized uploads, traversal filenames, and PDF links that resolve to private, loopback, link-local or IPv6 loopback addresses.
- **Pipeline:** a real PDF (generated with PyMuPDF) goes through upload, analysis, claim extraction and a contradiction scan; a rescan makes no new judge or extraction calls; reading every results page makes no LLM call at all; deleting a paper removes its claims, relationships and vectors.
- **Demo:** visitors can read and search but get a 403 for every write or paid action.

```bash
docker run -d -p 55432:5432 -e POSTGRES_PASSWORD=test -e POSTGRES_DB=scholarlens_test pgvector/pgvector:pg16
pytest tests -q
```

CI runs the same suite against a pgvector service container, plus ruff, pip-audit, and eslint, `tsc` and a production build for the frontend.

---

## Things that went wrong

- **The extraction "upgrade" made the judge worse first.** Extracting claims from the paper's source text instead of from its summaries was obviously the right call, and macro-F1 dropped from 0.690 to 0.648. The new claims were more precise but denser, which blurred the line between a contradiction and a nuance. It took two prompt iterations (a decision tree and boundary-case few-shot examples) to get to 0.788.
- **The better embedding model separated classes worse.** BGE-base looked like an upgrade over MiniLM until I measured it: it compressed every similarity upward, and the gap between related and unrelated claim pairs fell from +0.274 to +0.141. MiniLM stayed until the move to Voyage.
- **Out of memory on a 512 MB host.** Local sentence-transformers held about 400 MB of torch, and the in-process monitor competed with requests for the rest. Embeddings moved to an API, the monitor moved to its own cron worker, and the in-memory caches got hard caps.
- **UUIDs leaking into prose.** The hypothesis model echoed the conflict IDs it was given into its rationale. It now sees short labels (`[CONFLICT_1]`) that are mapped back after parsing, and any label it invents is dropped.
- **One-line PDFs made giant chunks.** The chunker checked its size limit once per extracted line, so a PDF that extracted a page as a single line became one chunk thirteen times the target size. The test suite caught it; long lines are now fed in pieces.
- **Session tokens sat in the database in plaintext.** Anyone able to read the sessions table could have signed in as every logged-in user. Found in an audit, fixed by storing only a SHA-256 digest; old rows were deleted, which signed everyone out once.
- **Stale dependencies.** The first dependency audit in CI found published advisories in Next.js, Starlette, PyJWT (which verifies Clerk sessions here) and python-multipart (which parses every upload). All are patched and the audit now runs on every push.

---

## Tech stack

| Component | Choice | Why |
|-----------|--------|-----|
| LLM | Claude (Anthropic API) | Tool use support, strong structured extraction, cost-effective; BYOK for per-user keys |
| Backend | FastAPI | Async, typed, automatic OpenAPI docs at `/api/docs` |
| Frontend | Next.js 16 + TypeScript + Tailwind v4 | App Router, server components, Turbopack |
| Embeddings | Voyage AI voyage-3.5-lite (1024 dims) | API-based, eliminates ~400MB torch RAM overhead on Render free tier |
| Reranker | Voyage rerank-2.5-lite | Cross-encoder second stage on search; API-based so it adds no local model weight |
| Vector index | pgvector HNSW (`vector_cosine_ops`) | Sub-linear nearest-neighbour lookups; falls back to exact scan on older pgvector |
| Lexical retrieval | rank-bm25 | Hybrid Stage-1 pass alongside dense retrieval; recovers vocabulary-distant claim pairs |
| Vector store | pgvector (Supabase) | Native Postgres extension, `<=>` cosine operator, no separate vector DB process |
| Database | Postgres via psycopg2 (Supabase) | Persistent, FK cascades, scales beyond SQLite |
| Auth | bcrypt + httpOnly sessions, or Clerk | Pluggable via `AUTH_PROVIDER`; Clerk adds passkeys / email-passcodes / OAuth and verifies a JWT, linking to the existing user row so libraries are preserved |
| Key encryption | cryptography (Fernet) | Encrypts per-user Anthropic keys at rest |
| Rate limiting | slowapi | Per-IP limits on expensive endpoints + login brute-force defense |
| PDF parsing | PyMuPDF (`fitz`) | Fast, column-aware extraction with dynamic gutter detection |
| Email | Gmail SMTP | HTML digest delivery for monitoring agent |
| Deploy | Render (backend) + Vercel (frontend) + Supabase (DB) | Free tier stack, persistent DB survives redeployments |

---

## Quick start

You'll need Python 3.12+, Node.js 20.9+ (Next.js 16's minimum), an Anthropic API key, a Voyage AI key, and a Supabase project (free tier) or any Postgres with the pgvector extension.

### Backend

```bash
git clone https://github.com/aakashshahani/ScholarLens.git
cd ScholarLens

python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env              # then fill in the values below
# ANTHROPIC_API_KEY=sk-ant-xxxxx
# DATABASE_URL is already set to the local database: docker compose -f docker-compose.dev.yml up -d
# FERNET_KEY=<generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())">
# VOYAGE_API_KEY=pa-...          (required, get from voyageai.com)
# SEMANTIC_SCHOLAR_KEY=...       (optional, higher rate limits)
# CONTACT_EMAIL=you@example.com  (optional, OpenAlex "polite pool" for faster imports)
# OPENALEX_API_KEY=...           (optional, free key; exempts search from OpenAlex's anonymous rate limit)
# GMAIL_USER=...                 (optional, for email digests)
# GMAIL_APP_PASSWORD=...         (optional, Gmail app password)
# AUTH_PROVIDER=password         (optional, "password" default, or "clerk")
# CLERK_ISSUER=...               (only if AUTH_PROVIDER=clerk, backend only, see clerk_auth.py)
# CLERK_JWKS_URL=...             (only if AUTH_PROVIDER=clerk)
# ENABLE_INPROCESS_MONITOR=true  (optional, false to use the standalone cron worker)

uvicorn api:app --reload --port 8000
```

Deploying, backups, rollback and troubleshooting are in [OPERATIONS.md](OPERATIONS.md).

Behind a reverse proxy, the limits on login and register need the visitor's real address. Set `CLIENT_IP_HEADER` to a header your proxy always overwrites. On Render it is `CF-Connecting-IP`, and the app picks it by itself. Don't rely on `X-Forwarded-For` unless your proxy replaces what the visitor sent: if it only adds to it, a made-up address gets past the limit. Signed-in requests are limited per account.

API docs at `http://localhost:8000/api/docs`.

### Frontend

```bash
cd frontend
echo "NEXT_PUBLIC_API_URL=http://localhost:8000" > .env.local
npm install
npm run dev
```

App at `http://localhost:3000`.

---

## Project structure

```
scholarlens/
  api.py                    Puts the FastAPI app together: middleware, error answers, routers
  auth.py                   Auth: bcrypt passwords, sessions, Fernet key encryption, get_current_user
  clerk_auth.py             Clerk JWT verification + identity linking (used when AUTH_PROVIDER=clerk)
  config/
    settings.py             Config, env vars, relevance tiers, security / auth / rate-limit settings
  db/
    database.py             Postgres data layer (psycopg2): users, sessions, papers, claims, relationships, caches
    library_store.py        Reviews, shared reports, whole-library export, account deletion
  routes/                   One file per part of the app (auth-gated, per-user scoped)
    auth.py                 Accounts, sessions, the demo login, settings
    papers.py               Listing, uploading, analysing, tagging, citing and deleting papers
    search.py               Semantic search and Ask
    contradictions.py       Scans, their results, feedback, export
    hypotheses.py           Generation, saved runs, feedback, export
    imports.py              arXiv, Semantic Scholar and OpenAlex search and import
    monitor.py              Topics, followed authors, citations, the email digest
    graph.py                Knowledge graph and clusters
    insights.py             The dashboard's insight feed
    library.py              Reviews, shared reports, library export, account deletion
    system.py               Health checks, admin maintenance, job polling
  server/
    services.py             The database, the agents and the rate limiter, created once
    access.py               Ownership checks, the admin gate, the free-tier limits
    background.py           Background jobs: start one per user and feature, finish, fail safely
    caches.py               Insight and Ask caches
    middleware.py           Request size limits, clean 500s
    scheduler.py            Daily monitor scan and nightly clean-up
  agents/
    pdf_analyst.py          Parallel 6-type analysis pipeline + single-pass RAG (ask)
    contradiction_agent.py  Two-stage pipeline (BM25+dense → LLM judge), eval harness support
    hypothesis_agent.py     Conflict-grounded hypothesis synthesis with batch novelty scoring
    paper_import.py         Semantic Scholar + OpenAlex + arXiv import + dedup + retry
    monitoring_agent.py     Topic monitoring + Gmail email digest
  jobs/
    run_monitor.py          Standalone monitor worker (Render Cron Job, off the web process)
    link_account.py         One-shot helper to link a pre-Clerk account without losing papers
    seed_demo.py            Builds the read-only demo library from nine open-access papers
  utils/
    pdf_parser.py           PyMuPDF extraction, dynamic column detection, section-aware chunking
    vector_store.py         pgvector wrapper, embed/search/rerank, HNSW index, cosine via <=>
    bm25_index.py           Lexical retrieval index for the hybrid Stage-1 pass
    evidence_strength.py    Computed evidence-strength scoring from a claim's stated cues
    citations.py            A paper as BibTeX, RIS, APA, Chicago or MLA
    agreement.py            Judge vs reader agreement: Wilson range, Cohen's kappa
  eval/
    gold_claims.json        42 claim pairs across 3 domains, train/test split (contradiction judge)
    run_eval.py             Stage 2 scoring (macro-F1, kappa, binary tension); --split / --domain
    stage1_separation.py    Stage 1 retrieval-separation harness
    gold_search.json        25-query graded set with hard negatives (search reranker)
    rerank_eval.py          Search reranking eval (nDCG / MRR), standalone (no DB)
  tests/                    301 tests: real pgvector, fake Anthropic/Voyage that count their calls
  .github/workflows/ci.yml  ruff, pytest, pip-audit, eslint, tsc, next build, npm audit
  frontend/
    src/
      app/                  Next.js pages
      components/           Left rail, command palette, shared UI
      lib/
        api.ts              Typed API client
        cache.ts            localStorage cache, per-user namespaced, TTL + version busting
  data/                     Runtime uploads (gitignored)
```

---

## API reference

All endpoints except `/api/health` and the `/api/auth/{register,login,logout}` routes require an authenticated session cookie. Library/aggregate endpoints are scoped to the authenticated user.

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Bare health check for Render probe |
| GET | `/api/ready` | 503 when the database doesn't answer; shows the running commit |
| GET | `/api/monitor/email` | Whether this server can send digest emails |
| GET | `/api/health` | System status; paper count and library fingerprint for the signed-in user |
| POST | `/api/auth/register` | Create account, set session cookie |
| POST | `/api/auth/login` | Authenticate, rotate + set session cookie |
| GET | `/api/auth/demo` | Whether this server has a demo library |
| POST | `/api/auth/demo` | Sign in to the read-only demo library (short session) |
| POST | `/api/auth/logout` | Clear the current session |
| POST | `/api/auth/logout-all` | Revoke every session for the user |
| GET | `/api/auth/me` | Current authenticated user |
| GET | `/api/settings` | User settings (model, digest email, library name, masked key) |
| PUT | `/api/settings` | Update settings / store BYOK key (Fernet-encrypted) |
| POST | `/api/settings/test-key` | Validate an Anthropic key without spending tokens |
| GET | `/api/papers` | List papers with analysis types and claim count |
| GET | `/api/papers/{id}` | Paper detail, analyses (scaffolding stripped), chunk count |
| POST | `/api/papers/upload` | Upload PDF, deduplication before ingest, background analysis |
| POST | `/api/papers/upload-batch` | Upload up to 20 PDFs in one request |
| DELETE | `/api/papers/{id}` | Delete paper, cascade claims + relationships |
| POST | `/api/papers/{id}/reanalyze` | Re-run analyses, invalidate claim/relationship cache |
| GET | `/api/papers/{id}/status` | Analysis completion status for polling |
| GET | `/api/papers/{id}/export` | Export a citation (BibTeX / RIS / APA / Chicago / MLA) |
| GET | `/api/tags` | List the user's paper tags |
| POST | `/api/papers/{id}/tags` | Add a tag to a paper |
| DELETE | `/api/papers/{id}/tags/{tag}` | Remove a tag from a paper |
| GET | `/api/jobs/{id}` | Poll a background job (scan / hypotheses / monitor / ask) |
| POST | `/api/search` | Semantic search, pgvector retrieve + cross-encoder rerank, relevance tiers |
| POST | `/api/ask` | RAG Q&A grounded in retrieved passages (returns the sources) |
| GET | `/api/contradictions/count` | Cached relationship counts, zero LLM calls |
| GET | `/api/contradictions` | List persisted contradiction results (with evidence-strength), zero LLM calls |
| POST | `/api/contradictions` | Run two-stage contradiction scan |
| POST | `/api/contradictions/{id}/feedback` | Record agree / disagree / flag on a relationship |
| PUT | `/api/contradictions/{id}/review` | Set or clear your own label and note |
| GET | `/api/review/next` | A pair to label blind, without its verdict |
| POST | `/api/review/{id}` | Save a blind label (once), then return the verdict |
| GET | `/api/review/score` | How often the judge agrees with you |
| GET / POST / DELETE | `/api/reports` | List, create or delete (`/{id}`) shared reports |
| GET | `/api/shared/{token}` | Read a shared report, no account needed |
| GET | `/api/library/citations` | Every paper as BibTeX or RIS |
| GET | `/api/library/claims` | Every claim as a CSV |
| GET | `/api/account/export` | All of your data as JSON |
| POST | `/api/account/delete` | Delete the account and everything in it (email and password required) |
| GET | `/api/contradictions/export` | Export contradiction report (markdown / json) |
| GET | `/api/hypotheses` | Return most recent cached hypotheses, zero LLM calls |
| POST | `/api/hypotheses` | Generate conflict-grounded hypotheses |
| GET | `/api/hypotheses/runs` | List past generation runs (and `/runs/{id}` for one) |
| GET / POST | `/api/hypotheses/feedback` / `/api/hypotheses/{hyp_id}/feedback` | Read / persist 👍👎 votes per hypothesis |
| GET | `/api/hypotheses/export` | Export hypotheses (markdown / json) |
| POST | `/api/graph` | Build claim knowledge graph (`compute=false` read-only by default) |
| GET/POST | `/api/graph/clusters` | List or detect debate clusters |
| POST | `/api/insights` | Synthesized insight feed, pure DB read |
| POST | `/api/import/search` | Search Semantic Scholar / OpenAlex / arXiv |
| POST | `/api/import/lookup` | Lookup by arXiv ID, DOI, or URL |
| POST | `/api/import/add` | Import paper, dedup check before PDF download |
| POST | `/api/monitor/scan` | Run monitoring scan (background job) with optional email digest |
| GET | `/api/monitor/results` | Latest persisted scan results, pure DB read |
| GET/POST/DELETE | `/api/monitor/topics` | List, create, or delete saved monitor topics |
| PATCH | `/api/monitor/topics/{id}` | Update a topic's cadence (daily/weekly/paused) or active state |
| GET/POST/DELETE | `/api/monitor/authors` | List, follow, or unfollow authors |
| POST | `/api/monitor/citations` | Find recent papers citing your library *(background job)* |
| POST | `/api/monitor/author-scan` | Find new papers by followed authors *(background job)* |
| POST | `/api/monitor/test-digest` | Trigger an immediate scan + send a test digest |
| POST | `/api/admin/fix-abstracts` | Re-fetch truncated abstracts *(admin, token-gated)* |

Full interactive docs at `/api/docs`.

---

## Roadmap

**Done**

Core pipeline: 6-type parallel analysis, two-stage contradiction detection (macro-F1 0.788, kappa 0.683 on the 30-pair negotiation-AI set the prompt was tuned on; gold set expanded to 42 pairs across 3 domains with a train/test split), computed evidence-strength scoring, evidence-grounded claim extraction, BM25+dense hybrid retrieval, hypothesis generation with batch novelty scoring and persisted feedback, research monitor (keyword topics + citation alerts + author-follow, per-topic cadence) with Gmail digest, unified search-and-answer with HNSW-indexed retrieval + cross-encoder reranking and on-demand synthesis, insight feed as a pure DB read, read-only knowledge graph with debate clusters and gated compute path, Semantic Scholar + OpenAlex + arXiv import with dedup.

Security and multi-user: pluggable auth, email + password (bcrypt, httpOnly session cookies) or Clerk JWT verification with verified-email linking, per-user library scoping and IDOR-safe ownership checks, BYOK with Fernet key encryption, model selection with server-side ceiling, upload hardening (magic-byte check, size cap, path-traversal-safe UUID filenames), per-IP rate limiting, parameterized queries throughout.

Frontend: dashboard with parallel API loading, login/register gate, settings panel (BYOK key management, model picker), per-user localStorage cache namespacing, stale-while-revalidate across all tabs.

Quality: 301 tests against a real pgvector database with the paid APIs faked, ruff, and CI that also audits every pinned dependency and builds the frontend; a read-only demo library.

Infrastructure: migrated from SQLite + ChromaDB to Supabase Postgres + pgvector (HNSW index, self-healing connection pool). Deployed on Render (backend) + Vercel (frontend). Daily monitor as a standalone, memory-bounded cron worker (9am UTC, per-user topics, Gmail digest), with an in-process APScheduler fallback.

---

## About

Built by Aakash Shahani, CS graduate from the University of South Florida (December 2025). Research assistant at the USF CSSAI lab studying whether LLMs can improve negotiation skills in humans. ScholarLens started after spending weeks manually reading and comparing dozens of papers for that research, the work of analyzing, searching, and cross-referencing papers seemed like exactly the kind of thing that should be automated.
