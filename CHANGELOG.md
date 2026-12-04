# Changelog

All notable changes to Engram are recorded here. Engram uses
[semantic versioning](https://semver.org/); each version maps to a git tag and a
published container image.

## [0.6.0] — 2026-11-11

The night-shift release: every recall result now says whether it is something
seen or something inferred, old log families fold into weekly memories behind a
recall canary, and repeated lessons turn into draft rules for a human to
approve. Also a fix to the MCP server that hid two tools from live clients.

**Hermes Agent.** This is the version the engram memory plugin for
[Hermes Agent](https://github.com/NousResearch/hermes-agent) (released at the
same time, plugin version 0.1.0) is built for: it relies on the seen/inferred
labels and `recall(exclude_ids=...)` below. It was tested inside real Hermes
Agent v0.23.1. The plugin also works with 0.5.x servers, without the labels.

### Upgrading from 0.5.x
- No data migration. `schema.sql` is unchanged since 0.5.1.
- The container now checks the vector size on every start (see Fixed, below).
  A gemini/openai brain at the default 768 starts as before. A bedrock brain
  hand-resized to 1024 before this release also starts: its still-empty vector
  columns are resized to match. A brain whose stored vectors do not match
  `ENGRAM_EMBED_DIM` will NOT start, and the log says what to set.
- Bedrock users who installed boto3 by hand can drop that: use the `bedrock`
  extra or the image.

### Fixed
- **The Docker image could not use Bedrock embeddings.** boto3 was not
  installed, so `ENGRAM_EMBED_PROVIDER=bedrock` crashed with `No module named
  'boto3'` (our own AMI image had it added by hand, which hid the bug). boto3 is
  now an optional extra, pinned `boto3>=1.34.0,<2.0.0`: `pip install
  engram[bedrock]` or `requirements-bedrock.txt`, which the Dockerfile and CI
  install. `tests/test_bedrock_deps.py` checks the pin, that the Dockerfile
  installs it, and that the Bedrock client can be built.
- **A new Bedrock brain could not store anything.** `schema.sql` creates the
  vector columns as `vector(768)`, but Titan V2 writes 1024, and nothing resized
  them, so every write failed with "expected 768 dimensions, not 1024". On every
  start, after the schema, the container now runs `python3 -m
  path_memory.schema_dim`: every vector column in an EMPTY table that differs
  is set (with its HNSW index) to `ENGRAM_EMBED_DIM`, which covers a new brain
  and a brain whose `memories.embedding` was resized by hand; if a column that
  differs holds data, it refuses to start, changes nothing, and says what to do
  (set `ENGRAM_EMBED_DIM` back to the brain's size, or start a new brain). It
  never resizes a column with data. Tests: `tests/test_schema_dim.py`.
- **Installing from source failed.** `pyproject.toml` named a build backend
  that does not exist (`setuptools.backends.legacy:build`), so `pip install`
  of a checkout stopped with `BackendUnavailable`; it had been wrong since 0.1.0
  (the Docker image installs from requirements files, which hid it). Now
  `setuptools.build_meta`.
- **`supersede` reported success for a memory that does not exist.**
  `supersede(999999, ...)` returned `ok: true` and changed nothing. It now
  returns `ok: false` with an error naming the missing id (also when both ids
  are the same); `Memory.supersede` raises `ValueError`. Tests in
  `tests/test_mcp_tools.py`.
- **`open_loops` and `close_loop` were never registered on a running MCP
  server.** They were defined below the `if __name__ == "__main__":` block, and
  `mcp.run()` blocks, so a live server listed 7 tools without them (since
  0.5.0). Importing the module, as tests do, registered them, which is why
  nothing caught it. Now above the start-up block, with a test that checks the
  source order (`tests/test_mcp_tools.py`).

### Added
- **MCP `recall(exclude_ids=...)`**: pass the ids the conversation has already
  been shown; they are left out and the freed slots go to memories it has not
  seen. For clients that recall on every turn (on one brain, about half of
  per-turn recall slots were repeats).
- **MCP `think` tool** — an agent's tentative idea, stored as node_type
  `thought` with the ids that prompted it and an open status in its metadata.
  Recall always labels it `inferred` ("agent thought: unverified idea, not a
  fact"), so a hunch is never served back later as an observation.
- **Seen vs inferred on every recall result** (`path_memory/evidence.py`). Each
  result carries `evidence` = `seen` (a raw ingested item, or a row with a source
  link / URI / exchange id, or a first-hand note) or `inferred` (anything with
  `derived_from`, dreaming-pass output, summary-shaped rows), plus
  `evidence_why`. Derived from existing columns: no schema change. Shown by
  `pm recall` and returned by the MCP `recall` tool. A brain adds its own
  summary families with `extra_subject_patterns` or `ENGRAM_INFERRED_SUBJECT_RE`.
- **`recall(exclude_ids=...)`** — treat given memories as archived for one call,
  so "what would recall return without these" can be measured without a write.
- **Night shift prunes** (`path_memory/prune.py`, `pm prune`). Folds templated
  log families older than 14 days into one deterministic weekly memory per
  family-week (inferred, `derived_from` = the originals) and ARCHIVES the
  originals — never deletes. Dry run by default; `--apply` is gated by a recall
  canary run before and after (general probes from the `pm bench --health`
  population plus probes of the folded rows); if any answer is lost nothing is
  archived and the new folds are themselves archived. Families are data (JSON).
  The dreaming pass reports foldable counts (`ENGRAM_DREAM_PRUNE`, default
  `count`; `apply` must be chosen explicitly).
- **Night shift promotes** (`path_memory/promote.py`). Finds lessons /
  corrections that recur in 3+ memories on 2+ separate days (embedding
  similarity; derived rows never count) and writes DRAFT rules / skill steps,
  each citing its source ids, to a proposals file for human approval. Live specs
  are read only to mark what is already covered; the tool refuses to overwrite a
  file without its marker line. Drafts are cached by member set.
- **Rotation bridge** (`path_memory/bridge.py`, needs numpy). Fits a linear map
  (ridge least squares or orthogonal Procrustes) between two embedding spaces
  from paired memories and evaluates it on held-out pairs (self@k, neighbourhood
  overlap@k vs re-embedding, shuffled-pairs control). On one real brain
  (gemini-embedding-001 768-d -> Titan v2 1024-d, held-out 1000): 300 pairs
  self@10 0.81, 1000 pairs 0.97, 3577 pairs 0.99 (control 0.00).

### Changed
- **Optional Bedrock route for background calls** (`path_memory/llm.py`). When
  `ENGRAM_BEDROCK_GUARD` points at a folder holding a `bedrock_guard` package
  (spending caps, ledger, kill switch), background LLM calls go Bedrock (via
  the guard) -> subscription CLI, and the API-key route is skipped. Unset (the
  default), nothing changes. Short background calls no longer ask for thinking.
- **Engram Capture 0.2.0** (browser extension): optional host permissions
  narrowed to `https://*/*` plus `http://localhost` / `http://127.0.0.1`; no
  hard-coded contributor default; privacy page matches the code; `tools/build_zip.py`
  and `tools/cws_publish.py` (Chrome Web Store API, credentials from SSM only).
- **AMI recipe**: `provision.sh` upgrades to the newest Amazon Linux release
  (`--releasever=latest`) and installs `dnf-utils` for the security watch;
  `smoke-test.sh` adds checks for listeners beyond loopback, the security watch,
  effective sshd config and key-shaped content baked into the image.

### Deprecated
- **The old `dream_state` table and its one-time migration** into per-project
  `dream_watermarks` (`path_memory/dream.py::_ensure_state`) are kept in this
  release, so a brain upgraded straight from 0.3.x or earlier still carries its
  reading position across and no user data is dropped in a minor release.
  Removal is planned for 1.0.

## [0.5.1] — 2026-08-18

A small follow-up folding four commits made after the 0.5.0 tag into a published
image — no behaviour change to the served engine, but the container was running
0.5.0 code while `main` had moved on.

### Added
- **Graph-warming harness and the `--warm` demo** (`tests/bench/warm_graph.py`,
  `pm demo-theatre --warm`). Engram's use-built association graph is inert on a
  freshly-seeded brain, so the differentiator — memories linked by USE rather
  than meaning — cannot be shown on a cold demo. `--warm` simulates a few weeks
  of task-shaped work (queries authored as real jobs, independently of the
  bench's ground truth) and shows the same query before and after: on the
  theatre brain, 114 queries lay down 242 edges, and spreading activation then
  surfaces memories cosine never returns (a funding-deadline query reaches the
  newly-appointed chartered-accountant trustee). The warming is visible in the
  harness; nothing is pre-baked.
- **Question-generator overlap gate** (`tests/bench/build_questions.py`) — the
  prompt's "do not reuse the answer's distinctive words" rule is now enforced in
  code, with an ASCII-folding fix so accented words like "façade" are not
  invisible to the checker.
- **chrome-agent capture-testing tooling** (`browser-capture/tools/`).

### Fixed
- **Embedding selection and failures now name the provider** (`path_memory/embed.py`).
  `auto` picking a vendor silently meant a stale key produced a bare 401 from a
  provider the operator did not know was in play. Selection now announces itself
  once per process, and a failure carries the provider, model and how it was
  chosen. Diagnosability only — `assert_brain_compatible()` already prevented
  any corruption.

## [0.5.0] — 2026-08-18

The "measure the claim" release. Engram's distinctive bet — that recall improves
because of use — was scored for the first time, against ground truth the ranker
did not generate. It was failing.

Everything below was measured before it was changed, and the measurements are
mapped to their decisions in [`docs/WHAT_WE_MEASURED.md`](docs/WHAT_WE_MEASURED.md).
Three things were deliberately NOT changed despite sounding like improvements —
`success_bonus` stays at 0, and two of the three fan-out lenses are kept in the
code though retired from use — because the evidence said so. What is honest
about this release is as much what it declined to ship as what it shipped.

### Added
- **Recall form — lossless at rest, lossy on the way out** (`recall_form`
  column, `path_memory/recall_form.py`). Recall never injected whole memories;
  it injected `body[:220]`. Curated bodies average 767 characters and p90 is
  2,256, so a typical memory arrived 90% missing with the cut made by POSITION
  rather than importance — one real finding injected its date and a preamble
  while the measured numbers it existed to record sat at character 2,100 and
  never reached the context. A memory now carries a short form used ONLY for
  injection. **The embedding stays on the full body**, so findability is
  provably untouched — a memory is found exactly as often and ranked exactly as
  high; only what gets shown changes. Supplied at write time via
  `remember(recall_form=...)` when the writer knows what mattered, or written
  offline by the dreaming pass, most-recalled-first. The length cap is enforced
  in code, not requested in a prompt: asked for 400 characters the model
  averaged 768 across the first 89 real memories, which would have made the
  feature cost context rather than save it.
- **Open loops — what was concluded and never done** (`open_loops`,
  `path_memory/open_loops.py`, `pm open` / `pm close`, MCP `open_loops` /
  `close_loop`). A brain that records diagnoses but cannot say which were acted
  on is a filing cabinet. A cheap regex narrows candidates, a model judges
  whether the memory states something explicitly *not done*, and a budget bounds
  the pass — the same shape as the dreaming pass, which now runs it hourly.
  Loops close on evidence only: supersession, or an explicit close. **Silence is
  never completion** — a loop ages, it never expires. Surfaced in the
  session-start context rather than behind a command, because a list you must
  opt into is a list that rots.
- **Recall events — shown is not used** (`recall_events`, `path_memory/events.py`).
  Recall strengthened everything it returned, so the association graph was
  learning what the ranker likes rather than what turned out to be worth having
  — and with an always-on recall hook, that is a closed loop. Every recall now
  logs what it showed (with ranks and scores); what was *used* is attributed
  afterwards, by an agent reporting it (`mark_used` MCP tool) or by an offline
  rule reading what followed. `NULL` used means "not yet judged" and is
  deliberately distinct from `[]`, "judged, and nothing shown helped" — the one
  outcome nothing else can detect, a recall that fails while looking like it
  worked. `Memory.used()` is the reinforcement path; `Memory.success()` remains
  as its WorldTownGuide-lineage alias.
- **`success_bonus` ranking term — built, wired, and OFF (0.0).** It stays off
  until the bench says it earns its place. That restraint is the direct lesson
  of `USE_BONUS`, which was shipped at 0.5 on reasoning alone and spent months
  making recall worse than no ranking at all. Capture runs from day one so data
  accrues; `pm bench --use-signal` reports when there is enough to answer, and
  the `+use-signal` rung answers it. The term saturates rather than scaling
  linearly — the signal is "has this ever helped", not "how many times".
- **A demo that shows what a vector store cannot do** (`pm demo-theatre
  --verify`). 213 memories from a fictional theatre — a domain engram was never
  tuned on — demonstrating collapse ("how many answers are there?" rather than
  "give me five"), supersession ("is this still true?"), and temporal re-tensing
  judged against today. It ships as DATA, not a generator, so every question in
  it stays verified. It also prints what it does NOT show: on a cold brain
  engram's retrieval is good but not categorically better than a competent
  vector store, and the use-built association graph only appears after weeks of
  real use.
- **The recall bench** (`path_memory/bench.py`) — a policy ladder that fixes the
  corpus, query and embedding and varies exactly one thing: the ranking policy.
  Ground truth comes from `[[id]]` wikilinks between memories, the only
  relevance labels in a brain that the ranker had no vote in; cases split
  easy/hard by pair cosine, because the hard pairs are the only place
  association can prove anything similarity has not already done. See
  [`docs/RECALL_MEASUREMENT.md`](docs/RECALL_MEASUREMENT.md).
- **Health probe** (`pm bench --health`) — the cheap canary: can a memory still
  be found by its own subject line? Runs inside the engine, so it embeds through
  the same provider as the corpus by construction, and returns a verdict rather
  than a number. Its threshold is measured against a simulated fault (healthy
  hit@10 0.88; query vectors in a foreign space 0.00), not chosen.
- **`recall(policy=...)`** — override individual ranking terms without forking
  the function. For the bench; not a general tuning surface.

### Changed
- **Two of the three fan-out lenses are retired.** Generation and retrieval now
  default to the `questions` lens alone. Measured across three experiments and
  two ground truths with a paired bootstrap: on direct lookup — the lens's own
  design brief — `questions` is worth +0.055 MRR (p=0.015) and takes hit@1 from
  0.627 to 0.707, while `thematic` (+0.005, p=0.184) and `vantages` (+0.002,
  p=0.399) changed 4–10 results out of 150. Questions-only (0.7993) even edged
  all-three-merged (0.7968), because perspective merging is `max()` — an inert
  lens cannot help the right memory it fails to match, but can still promote a
  wrong one it happens to match. This is a **3× cut in the cost of a write**
  with no measured retrieval loss. Both retired lenses stay defined and their
  stored rows are never deleted; `ENGRAM_LENSES=all` restores the historical
  three. Honest caveat: `vantages` targets alias-shaped queries and no
  experiment probed those, so it was retired for being inert on what was
  tested, which is not the same as disproven.

### Fixed
- **Use-history was making recall WORSE.** Held out (n=73): shipped scored MRR
  0.241 against plain cosine's 0.308. Probed with a memory's exact subject line
  (n=120), the shipped ranking returned it first 13.3% of the time versus
  cosine's 85.8%. Root cause was the *shape* of the transform, not its
  coefficient: weight was normalised against the pool maximum, and on a
  heavy-tailed distribution (mean 0.19, max 5.83, 15% non-zero) that gave a
  handful of memories nearly the whole bonus on every query — the same
  popularity-beats-relevance defect fixed in 0.4.0, surviving at lower
  amplitude because only the coefficient had ever been revisited. Now rank-
  normalised (outlier-immune, and the order of use is all the design ever
  claimed) with `USE_BONUS` 0.5 → 0.1. New: MRR 0.344, and **+55% MRR on the
  hard pairs** the association graph exists for.
- **`increment_weight=False` now gates edge writes, not just node weights.** A
  read-only recall was still laying down permanent association edges, so
  mindspace's transcript search had been building the graph it is documented
  never to touch — and no benchmark can score a graph that every scoring run
  alters.

## [0.4.0] — 2026-08-08

The "brain that maintains itself" release: engram now compresses its own
corpus offline, ships as a bootable AWS image, and — at last — authenticates
its MCP endpoint.

### Added
- **MCP bearer-token auth** — set `ENGRAM_MCP_TOKEN` (24+ chars) and every
  request to the MCP endpoint must carry `Authorization: Bearer <token>`.
  Constant-time comparison, gates `/sse` and `/messages/` alike. Unset keeps
  the historical open behaviour (loopback-only!) with a loud warning. This was
  the blocking feature for any deployment beyond one machine.
- **The dreaming pass** (`pm dream` / `path_memory.dream`) — an hourly,
  budget-capped consolidation pass that READS new memories with a model,
  discovers the subjects they are about (topics), backfills those topics across
  the whole corpus by literal match, writes topic summaries and per-hour period
  digests back as first-class memories (`origin='recycle'`, chained by
  supersession), and promotes repeatedly re-formed collapse doorways into
  topics. Per-project watermarks mean an hour with nothing new costs zero model
  calls.
- **Collapse doorways** (`path_memory.boundary`) — a clean collapse resolution
  is persisted as a keyed doorway (members, centroid, example query); repeated
  resolution is the evidence the dreaming pass uses for promotion. Naming
  happens offline in the pass, never on the read path.
- **Project registry** — `projects` / `project_aliases` / `memory_projects`
  with slug canonicalisation (transliteration + hash fallback for non-Latin
  names), many-to-many memory↔project links with roles, and alias resolution in
  BOTH `Memory.save` and `recall`, so a memory is recallable under the same
  name it was written with.
- **Browser-capture ingest endpoint** (`ingest_server.py`, port 8081) — the
  authenticated surface the Engram Capture extension posts conversations to;
  bearer token required, server-side secret scrub, idempotent by exchange id.
- **Pluggable embedding providers** — Gemini (`gemini-embedding-001`) or
  OpenAI (`text-embedding-3-small`), both 768d, selected by
  `ENGRAM_EMBED_PROVIDER`/available key; vectors from different models are
  never mixed.
- **Provenance and tiers** — memories carry `tier` (curated / transcript /
  insight / decision / project), `origin`, `source_system`, `source_uri`,
  `exchange_id`, `derived_from` / `derived_depth` for summaries, and a
  versioned credential redaction pass at the save boundary.
- **AWS Marketplace deployment** (`deploy/aws/`) — AMI build pipeline,
  CloudFormation template (no inbound ports; SSM port-forward access),
  first-boot instance-unique credentials (DB password, ingest token, MCP
  token), SSM Parameter Store key loading, login guide (`get_started`,
  `engram-help`).
- **Demo brain + starter brain** — `demo_company.py` seeds a fictional
  company whose 14 test questions double as an end-to-end install self-test
  (`--verify`); `seed_starter.py` seeds engram's own documentation as
  memories so a fresh brain answers its first question.

### Fixed
- **Use-history can no longer outrank relevance.** Ranking was additive with
  weight at 0.7 vs cosine at 0.1; warming one cluster hijacked every later
  query. Relevance is now the base and use-history a bounded (≤1.5×)
  multiplier.
- **Collapse no longer invents cliffs in flat fields** — a drop must clear an
  absolute floor (5% of the top score, measured) as well as the relative gap,
  and normalisation spans the whole candidate pool.
- **Transaction poisoning in `Memory.save`** — perspective-lens failures roll
  back to a savepoint instead of poisoning the transaction after commit-less
  returns of phantom ids.
- **Schema is applied on every container start** — upgrades no longer run new
  code against an old schema; `schema.sql` is fully idempotent.
- **Folded-JSON redaction is reported, not silent** — `recall_json` names
  redacted or unparsable leaves instead of returning placeholders dressed as
  data; `fold_json(redact=False)` opts out deliberately.
- Dreaming-pass correctness: per-project watermarks (no project starved by the
  largest), read-but-empty batches advance, unregistered projects register
  instead of rolling back the pass, deterministic member selection stops
  identical re-summaries, round-robin reading spends the whole budget.

### Changed
- `mcp>=1.2.0,<2.0.0` and all majors capped after an unpinned `mcp` 2.0 broke
  the published image.

## [0.3.0] — 2026-06-25

### Added
- **Collapse** — `recall(collapse=True)`: adaptive result sizing. Instead of
  returning a fixed top-`limit` padded with weak matches, recall resolves the
  relevance field into keep/drop by finding the natural *cliff* in the scores
  and returning only what sits above it — so a question with three real answers
  comes back as three, not five. When nothing falls off a cliff (everything is
  relevant) it simply returns the top `limit`, so it's safe to leave on. Opt-in,
  default off; exposed through the MCP `recall` tool. See the README's
  *Collapse* section for the intuition.

## [0.2.0] — 2026-06-24

### Added
- **Creativity** — `recall(creativity=0..1)`: a structured-serendipity dial. At
  `0` you get the precise best matches; turn it up and recall swaps a growing
  share of the result *tail* for **near-miss memories** — semantically adjacent
  but not the obvious answer — to spark connections the literal query would
  miss. Sparks are flagged `serendipity=true`, treated as prompts rather than
  facts, and deliberately never strengthen the use-built graph.

## [0.1.0] — 2026-06-24

Initial public release — an open-source, self-organising memory *brain* an AI
agent attaches to. 100% AI-coded (Claude), human-inspired (David Dand).

### Added
- **The brain.** Memories indexed from **multiple perspectives at once** (their
  themes, the questions they answer, the names they go by); an **association
  graph** grown from how memories are actually used, with **spreading
  activation** to surface what's linked by use rather than only by meaning;
  **retrieval-strengthening and temporal decay** so importance emerges from use,
  not assignment; **project scoping**; **supersede / distillation** (a corrected
  memory ranks below its replacement without erasing it); and **temporal
  anchoring** (calendar-aware tense, re-derived live, not frozen at write time).
- **MCP server** (SSE transport, widest client compatibility) exposing six
  tools: `remember`, `recall`, `recall_with_associations`, `supersede`,
  `remember_json`, `recall_json`. Point any MCP-capable agent at
  `http://<host>:8080/sse` — no glue code.
- **JSON fold / unfold** — `remember_json` folds a whole JSON blob into
  individually recallable memories (one per leaf, keyed by dotted path);
  `recall_json` reassembles the original object with types intact.
- **Self-organising consolidation loop** — edge compaction and decay run on
  their own inside the container, so the graph keeps tidying itself.
- **Agent persona prompt** ([`AGENT_PROMPT.md`](AGENT_PROMPT.md)) — the
  integration step that turns *"the brain is plugged in"* into *"the agent
  thinks with it."*
- **Pre-loaded demo brain** (`ENGRAM_SEED_DEMO=1`) for an instant try-out, plus
  a container image and `docker-compose` quickstart.

[0.6.0]: https://github.com/gsn2dd/engram/releases/tag/v0.6.0
[0.5.1]: https://github.com/gsn2dd/engram/releases/tag/v0.5.1
[0.5.0]: https://github.com/gsn2dd/engram/releases/tag/v0.5.0
[0.3.0]: https://github.com/gsn2dd/engram/releases/tag/v0.3.0
[0.2.0]: https://github.com/gsn2dd/engram/releases/tag/v0.2.0
[0.1.0]: https://github.com/gsn2dd/engram/releases/tag/v0.1.0
