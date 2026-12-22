# ScholarLens: case study

Live demo: https://scholarlens-research.vercel.app. Code: this repository. Built for my own lab research, used by me; no outside users have been measured.

## The decision it supports

A researcher reading a field has to decide which findings actually conflict, and which side of a conflict is better supported, before designing a study or writing related work. Doing that by hand means reading every paper against every other one, which took me weeks per topic. ScholarLens answers one question per pair of claims: do these contradict, support, qualify each other, or not relate at all, and why.

## One technical tradeoff: a cheap filter in front of the expensive judge

Ten papers with ten claims each give about 4,500 cross-paper pairs. Judging all of them with the model is too slow and too expensive, so a first stage (BM25 keyword search unioned with embedding similarity) keeps only pairs that look like they are about the same thing, and a scan sends 50 of those to the model by default, and never more than 120.

What that buys: a scan costs a bounded number of calls, a rescan costs nothing for pairs already judged (they are stored keyed by claim ids), and reading results is a database read.

What it costs: recall. A real contradiction between two claims worded so differently that neither retriever pairs them never reaches the judge, and on a large library the cap means one scan does not cover everything. BM25 was added because the embedding pass alone missed vocabulary-distant pairs; the threshold presets (Quick, Balanced, Deep) let the user trade cost for coverage. `eval/stage1_separation.py` measures how well the first stage separates related from unrelated pairs.

## Where the model sits, and what code decides

The model does four things: extracts claims from a paper, judges a pair of claims, names clusters of related claims, and writes hypotheses. Code decides everything that can be checked:

- **Quotes.** Each extracted claim must come with a passage copied from the paper. Code checks that the passage is really there (`utils/quote_check.py`), forgiving only what PDF extraction does to text. A claim whose quote is missing is shown but never compared.
- **Labels.** The judge's answer must be one of four labels; anything else is stored as "unrelated", so a malformed answer can never create a contradiction.
- **Evidence strength.** Which side of a conflict is better supported is also computed from the cues each claim states (study design, sample size, effect size, p-value), as a second opinion next to the model's view.
- **Hypothesis citations.** A hypothesis may only cite conflict labels that were actually given to the model; invented ones are dropped. Novelty is a cosine distance against the library, not the model rating itself.
- **Money.** Every call goes through one module (`utils/llm.py`) that prices it from the response's token counts and logs it. The shared server key stops at a daily dollar cap; a user's own key is logged but never capped.

## Measured results

| What | Result | How |
|---|---|---|
| Contradiction judge, 30 negotiation pairs | macro-F1 0.788, Cohen's kappa 0.683 | `eval/run_eval.py`. In-sample: the prompt was tuned on these pairs over four iterations |
| Search reranker, 25 graded queries with hard negatives | nDCG@5 0.959 to 0.982, MRR 0.980 to 1.000 | `eval/rerank_eval.py` |
| Embedding choice | MiniLM kept over BGE on class separation (+0.274 vs +0.141) | measured during development, before the move to Voyage |
| Tests | 268 passing against a real Postgres with pgvector, paid APIs faked | `pytest`, run in CI on every push |

## Not measured

- **The judge on pairs it was not tuned on.** 12 cross-domain pairs are the held-out set and the release gates (`eval/gates.py`) run on them, but they have not been scored yet. Until they are, 0.788 is an in-sample number and should be read as one.
- **Cost per action in production.** The usage ledger that will answer "what does one upload or one scan cost" was just added; it has no production data yet.
- **How often real papers fail the quote check,** and whether it removes more good claims than bad ones.
- **Time saved for a researcher,** or any outcome for a user other than me.
- **The call savings of the two-stage design.** "Over 90% of pairs never reach the model" is arithmetic for a library of 10 papers, not a measurement.

## Limits

Claims are extracted from the first 32,000 characters of a paper. The judge is one model call per pair with no second opinion. The gold sets are small (42 judge pairs, 25 search queries) and labeled by one person. See the README's "Things that went wrong" for what broke along the way.
