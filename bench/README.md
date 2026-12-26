# Retrieval benchmark

## Memory Lab M0 and Wave 2 baseline ladder

The executable Memory Lab now compares no memory, fixed-budget authorized
history, a frozen static profile, raw append-log exact/lexical search, a stable
observation log with deterministic current-state resolution, a bounded local
file-search control, and current ATC Retrieval V3. Every condition uses the
same sanitized fixture, task limits, character budget, frozen clock, and
provider-neutral `atc.memory-lab.retrieval-adapter.v1` ID-only result contract.
The optional task budget is backward-compatible with M0 adapters; identifier-safe
diagnostics and retention assessments use `atc.memory-lab.report.v2`.
The original M0 fixture remains byte-for-byte frozen under its historical
SHA-256. Wave 2 budgets and static-profile/file-scan controls live in the
separately versioned and separately hashed
`memory_lab_baseline_ladder_config.json`.

```text
python -m bench.memory_lab --repeats 20 --output tmp/memory-lab.json --markdown tmp/memory-lab.md
```

The shared ABI accepts an immutable, already-authorized
`atc.memory-object.v1` snapshot. Adapters declare provider, network, and data
egress behavior; cannot declare canonical-write authority; and return ranked
object IDs plus model/token/cost accounting without returning memory content.
The runner measures task success, evidence-group sufficiency, precision,
reciprocal rank, abstention, forbidden, over-budget, and out-of-contract
outputs, disclosure, repeat determinism, p50/p95/p99 latency, storage, and
reported model/token/monetary usage. Failure cases use task ordinals and closed
reason codes. The frozen evidence rule rejects hard-boundary failures, then
requires an incremental success, recall, or minimum-disclosure gain over the
strongest lower rung before `advance_to_next_fixture`. The labels are bounded
to this retrieval fixture and are not implementation acceptance, CAOS, or
production-promotion decisions.

Reusable reports do not emit object IDs, task names, queries, or content. They
contain aggregate counts plus deterministic ranking fingerprints derived from
fixture ordinals, so unknown-ID contract violations remain measurable without
placing identifiers in report files.

The ATC adapter builds only an isolated synthetic database in the supplied
working directory. The file-search condition builds only an isolated temporary
file corpus under that directory and exercises bounded deterministic scanning;
it is an infrastructure/control baseline, not programmatic action-model or
coding-agent search. Neither condition connects to or modifies an operator's
Core. No external provider, model, service, or competitor package is installed
or executed; future competitors implement the same small adapter protocol.

## Memory reliability evaluation specification

The memory reliability program is specified in
`docs/research/ATC_MEMORY_EVALUATION_PROGRAM.md`, with machine-readable
experiment and promotion contracts in `memory_reliability_spec.json` and
sanitized symbolic event fixtures in `memory_reliability_fixtures.json`.

The specification freezes the broader scientific matrix, experiment order,
stage-level failure taxonomy, contamination controls, statistical plan,
latency/cost budgets, and deterministic oracles. The retrieval-only M0 ABI
above remains the first general comparison surface. Its structural tests run
with:

```text
python -m pytest tests/unit/test_memory_reliability_spec.py
```

Passing those tests proves specification consistency only. It is not evidence
that ATC or any external memory system passes an experiment.

### Bounded E01 longitudinal reference slice

`memory_reliability_lab_e01.py` adds a separate research-only
`atc.memory-reliability-lab.longitudinal-adapter.v1` reset/present/checkpoint
ABI and executes six of the specification's eighteen scenarios:

```text
python -m bench.memory_reliability_lab_e01 --repeats 20 --output tmp/e01.json
```

The conditions are no memory, append-only log search, an in-memory governed
reference, and four one-rule removals covering authority,
currentness/invalidation, applicability, and purge closure. Adapters see
ordered opaque events and task descriptors but never harness oracles. Reusable
reports omit scenario, checkpoint, object, value, topic, project, domain, and
query symbols.

The governed condition is not production ATC. It opens no Core database,
defines no production schema, and exercises no external system or real action.
The fixture and reference rules were co-designed, so its 6/6 result is a
bounded conformance hypothesis. The checked-in 20-repeat aggregate is
`reports/memory_reliability_e01_wave2.json`.

## Wave 2 source-evidence retrieval research

The Wave 2 harness is isolated research for long sanitized imported chats and
source evidence. It freezes the current candidate-scoped `LexicalV3` source
pool at coordinator commit `659c791`, then compares lexical passage selection,
deterministic exact-token MaxSim, and diversity-aware MaxSim. It does not edit
or integrate with the default retrieval runtime.

Run the bounded 64-source and 256-source profiles:

```text
python -m bench.source_evidence_retrieval --output bench/reports/source_evidence_retrieval_wave2.json --markdown bench/reports/source_evidence_retrieval_wave2.md
```

Profiles above 256 sources require `--include-large` and remain hard-capped at
1,024 sources. The report measures source-evidence recall, facet coverage,
redundancy, end-to-end cold/warm latency, ephemeral and persistent storage,
repeat determinism, ineligible-corpus score invariance, and policy violations.
The source-pool comparator counts judged evidence available within selected
sources; passage variants must select exact judged evidence messages. Raw
queries and imported text are never emitted in reports.

This experiment has no production authority, packaging changes, hosted or paid
services, native/default dependencies, ANN, learned sparse retrieval, or model
reranker. Neural model late interaction is explicitly `not_exercised` because
no optional model or model runtime is declared for this bounded experiment.

## Wave 2 set selection

The metadata-only set selector has a deterministic sanitized fixture covering
mandatory preferences, marginal semantic/diversity utility, supporting
evidence, compatibility, conflicts, duplicate suppression, upstream
attestations, and character budgets:

```text
python -m bench.set_selection_benchmark
```

The command exits nonzero unless all 11 acceptance gates pass. Candidate keys
and signal labels are opaque; emitted diagnostics contain only closed reason
codes and aggregate numeric/boolean values.

## Optional dense shadow

The dense shadow is disabled by default and emits `not_exercised` unless an
experiment mode is explicit. Measure deterministic non-semantic 384d float32
storage and exact-scan mechanics, including the opt-in 10k latency target, with:

```text
python -m bench.dense_shadow_benchmark --exact-scan-only --profiles 128 1024 10000 --include-10k --output tmp/dense-shadow.json
```

The synthetic runtime does not support semantic claims. A genuine comparison
requires `--enable-local-model --model-path <local-directory>` and a separately
installed Sentence Transformers runtime; loading is CPU-only and
`local_files_only`, so the benchmark never downloads a model. The experiment
is in-memory, noncanonical, outside default packaging, and has no production
ranking authority.

## Retrieval V3 foundation contracts

The V3 foundation harness freezes the production V2 ordering as a named
comparator and adds sanitized lifecycle scenarios plus machine-readable gates.
It does not wire or claim any future temporal, admissibility, compatible-set,
semantic, or shadow implementation.

Run the bounded 1k and 10k comparator profiles:

```text
python -m bench.retrieval_v3_foundation run --output tmp/retrieval-v3-comparator.json
```

The 50k profile remains explicitly opt-in:

```text
python -m bench.retrieval_v3_foundation run --profiles 50000 --include-50k --output tmp/retrieval-v3-50k.json
```

Evaluate a future candidate report against an explicitly supplied comparator
report. Missing metrics produce `not_exercised`, never a pass:

```text
python -m bench.retrieval_v3_foundation compare tmp/retrieval-v3-candidate.json tmp/retrieval-v3-comparator.json
```

Normal comparator runs intentionally contain definitions but no gate results;
only the `compare` command evaluates a candidate.

Run the integrated Retrieval V3 candidate and frozen comparator together:

```text
python -m bench.retrieval_v3_combined --output tmp/retrieval-v3-combined.json
```

The command exits nonzero unless both 1k and 10k profiles pass exact recall,
admissibility precision, temporal precision, semantic coverage, redundancy,
conflict determinism, policy, resurrection, `as_of`, restart/restore, and warm
latency gates. Its output embeds the comparator report so the evidence remains
self-contained. The 50k candidate remains explicitly opt-in and capped by the
same `--include-50k` rule.

The bounded 100-record pytest integration is a functional regression smoke. It
exercises the same quality, policy, lifecycle, and operational-gate wiring, but
its measured shared-host wall clock is diagnostic only and is not accepted as
latency evidence. The warm p95 gate remains fail-closed in this command at the
unchanged 150 ms boundary; claim latency acceptance only from the 1k/10k CLI
run on comparable hardware.

## Packet H-D disposable integration proof

Packet H-D is a local evidence reconciliation for Packet F local workspace
capture, the PR #78 registered-source admission contract, public Memory Truth,
and Retrieval V3. PR #79 merged it to protected main; it is not released.
It is not production wiring, a release gate, complete Packet H, or Phase 2
acceptance. It does not exercise Packet E scheduler, Packet G reference host,
ZF-010 automatic formation, or the full Wave 4 E–G composition, and it does not
satisfy continuous or scheduled Packet F acceptance. Each public H-A/H-B/H-C
run path obtains its root and capability only from the shared fresh
runner-owned temporary-root context. Its lexical construction authority is not
exposed by the modules; this is a construction/ownership rule, not a hostile
in-process security boundary. The context builds a sanitized fixture in a
fresh temporary Core vault, prints bounded content-free aggregate JSON, and
removes its state on exit.

Run the four documented forms from the checkout root:

```text
python -m bench.packet_h
python bench/packet_h.py
python -m bench.packet_h_truth
python -m bench.packet_h_retrieval
```

The three CLI modules insert this checkout's repository root and
`packages/allthecontext/src` at the front of `sys.path` and fail closed if
imported `allthecontext` does not resolve under that checkout source.

H-A (`packet_h`) rejects fake temporary ownership, redirecting `Path` subclasses,
mutated or mismatched roots, nonempty roots, and symlink/reparse roots; it
returns only capability-owned canonical roots. The lstat/reparse branch is
covered by a focused synthetic-stat test; live privileged symlink/reparse
creation is not separately exercised. It gates the local-only posture (partial
coverage and partial availability, denied network, and empty egress), then
processes four fact-bearing upserts plus one deterministic no-fact upsert,
yielding four structural records whose candidate/record evidence must match the
code-owned registered-source string. It also checks crash/restart/replay
idempotency and fail-closed overflow with zero candidate or record output, and
closes every CoreStore in a `finally` block before teardown. H-B
(`packet_h_truth`) observes Core through public Memory Truth; it gates the same
local-only posture and all-applied evidence, compares complete public state plus
stable identities across list/detail and replay, binds exact withdrawal to the
public source-reference identity of the deleted provider item, requires deleted
listing/status and stable restart/replay, scans public string fields in native,
resolved, POSIX, and JSON-escaped path forms, and exposes bounded content-free
aggregate JSON. H-C (`packet_h_retrieval`) calls the shared authoritative H-A
validator before retrieval. It recomputes the required acceptance semantics,
verifies the identifier digest, cleanly rejects malformed object trees, and
permits additional true boolean predicates only when digest-bound and never as
a bypass for required predicates. Returned search and bootstrap items used for
acceptance must be structural, and adapter deletion refuses absolute or `..`
relative paths before unlink. It then checks 4/4 structural
recall/provenance/exact-get consistency, a 256-character bootstrap budget,
three negative-query exclusions, real adapter deletion exclusion, and
deterministic repeats.

Reconstruction base is protected main after PR #78
(`e735d0dde301c64500acd1d404a2bbb6aab6724a`). The three Packet H test files
passed 61 tests in 32.15 seconds. Four CLIs passed with `PYTHONPATH` removed
so the checkout-source `sys.path` guard is active: `python -m bench.packet_h`
(0.86s), `python bench/packet_h.py` (0.91s), `python -m bench.packet_h_truth`
(1.01s), and `python -m bench.packet_h_retrieval` (1.62s).
Ruff check and Ruff format `--check` passed for the six Packet H Python files.
`python -m mypy packages/allthecontext/src` passed (91 source files).
`git diff --check` and `scripts/check_docs.py` passed. Full repository pytest
was intentionally not run in that reconstruction. The exact PR #79 pre-merge
head `34a0f96` had all 12 hosted required checks green, including 1,693 tests
on Windows and 1,693 on Ubuntu, CodeQL, security, dashboards, and desktop
artifacts.

These are reproducible disposable proof reports, not frozen benchmark baselines,
so no Packet H receipt is checked in under `baselines/`.

The lane does not claim scheduled/continuous capture, startup integration,
installed-provider/client support, archive import, OAuth/network support,
ranking/schema changes, release readiness, or native macOS support. It is not
complete Packet H, Phase 2, production/CoreService/startup wiring, scheduled or
continuous Packet F product acceptance, provider/client support, release
acceptance, private-data evidence, or macOS support. macOS remains
unsupported/deferred.

## Synthetic retrieval usefulness

This developer-facing harness measures whether production search, bootstrap, and
get packaging return useful current context for a provider. It is not a ranking
quality, latency, Memory Lab, or beta-acceptance gate. The corpus is synthetic
and sanitized. The runner builds a throwaway vault through public observation,
delete, and forget APIs, then scores the production `RetrievalEngine` facade.

```text
python -m bench.retrieval_usefulness --output tmp/retrieval-usefulness.json --markdown tmp/retrieval-usefulness.md
```

The command creates an isolated vault under a temporary directory, or under
`--work-dir` when supplied. It refuses the live Core data directory and any
folder that already contains `core.sqlite3`, and fails closed if
`allthecontext` resolves outside this checkout. It never opens operator context.

The compact scorecard covers current-fact recall, stale/conflict exclusion,
withdrawn exclusion, sensitivity respect, provenance completeness, budget
compliance, truthful bootstrap truncation metadata, and provider-facing
packaging. The 17 synthetic cases include sparse location/latest intent and
budget-accounting checks. Hard gates require every case to pass, zero forbidden
leaks, zero budget or packaging violations, and repeat determinism. The checked-in baseline is
[`baselines/retrieval_usefulness_v1.json`](baselines/retrieval_usefulness_v1.json).
A nonzero exit means a gate failed. This result is not implementation
acceptance and grants no beta credit.

## Retrieval V1/V2 benchmark

This directory freezes the Retrieval V1 evaluation corpus and measurements used
to assess Retrieval V2. The `run` command now measures the current Retrieval V3
engine on that corpus. All records are deterministic, synthetic, sanitized,
offline, and independent of models, embeddings, network services, and native
extensions.

Run the normal 1k and 10k profiles from the repository root with the active
project environment:

```text
python -m bench.retrieval_benchmark run --output tmp/retrieval-candidate.json
```

The default profiles are bounded for routine developer and CI use. The 50k
profile is opt-in and capped:

```text
python -m bench.retrieval_benchmark run --profiles 50000 --include-50k --output tmp/retrieval-50k.json
```

Compare a candidate report to the checked-in V1 baseline, or supply another
schema-1 report with `--baseline PATH`:

```text
python -m bench.retrieval_benchmark compare tmp/retrieval-candidate.json
```

Exit 0 requires valid reports with **both 1k and 10k** and passing gates on
every common profile. A partial comparison prints diagnostics for the overlap
and exits 1, as does a failed gate. Exploratory profiles such as 50k are
validated and marked skipped when only one report includes them. Unreadable
or invalid reports exit 2. The CLI checks the fixture digest, measurements and
frozen judgments, then rescores the reported IDs. Cold, warm and mutation
timings must each satisfy `p50_ms <= p95_ms` in both reports. These checks
establish consistency without proving a run occurred.

The candidate must return zero forbidden results, preserve exact Recall@5,
reach at least 1.10 times baseline MRR and at most half the baseline multi-term
empty rate. The 10k warm p95 limit is inclusive at
`max(150 ms, 1.25 × baseline p95)`. Equality passes for both MRR and latency.
For example, a baseline p95 of 120.07 ms permits 150.0875 ms.
Comparing V1 to itself fails the two improvement gates. The historical
Retrieval V2 Phase 1 results and separate V3 gates are documented in
`docs/architecture/RETRIEVAL.md`.

## Metric definitions

- Recall@1/3/5, MRR, and nDCG@5 use the checked-in graded gold judgments.
- Empty-result rate covers all queries; multi-term empty rate covers both the
  partial-match and vocabulary-gap multi-term cases.
- Unauthorized-result count includes denied-client, other-client allowlist,
  deleted, expired, and superseded IDs declared forbidden by the fixture.
- Temporal precision is relevant current results divided by all top-five
  results for the temporal query.
- Context coverage is the fraction of mandatory/relevant bootstrap gold records
  compiled under budget. Redundancy is the fraction of selected context beyond
  the first member of a declared near-duplicate group.
- Cold latency is the first measured call for each query after database build.
  Warm latency aggregates five immediate repetitions. Both include SQLite
  connection and audit-write cost. They are p50/p95 wall-clock measurements.
- Index size is the checkpointed SQLite file size. Initial indexing reports
  elapsed time and throughput for deterministic bulk fixture construction;
  mutation p50/p95 uses the production correction and FTS reindex path.

## Limitations

This is a regression benchmark, not a user-distribution simulation. Its small
gold set emphasizes known V1 failure modes and does not estimate real-world
relevance. The cold measurement does not flush the operating-system page cache,
and latency varies with hardware, filesystem, SQLite, Python, and concurrent
load. The checked-in baseline records its environment; compare performance on
similar hardware and rerun enough times to investigate borderline results.
Bulk scale setup writes the canonical/FTS tables directly so fixture generation
does not dominate the run. Policy-rejected fixtures intentionally remain in the
FTS table so the ranker-spy invariant can catch any boundary regression, while
mutation cost exercises the public storage path. The 50k profile is for local
investigation and is not part of normal CI.
