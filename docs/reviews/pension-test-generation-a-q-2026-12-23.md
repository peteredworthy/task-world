# Review: independent test generation, experiments A–Q

23 December 2026

The experiments test a consequential question for Task World: can an agent independently produce acceptance tests that expose defects in another agent's work? On this pension simulator, the answer is **sometimes, but none of the K–Q suites detected any of the ten tracked defect occurrences**. They did become effective against a small panel of seeded changes. That is useful evidence about those changes, not evidence that the applications were correct.

The best explanation supported by the record is a combination of missed scenarios, weak or premature assertions, and unsupported assumptions about the interface. These are all parts of the **test-oracle problem**: deciding what should happen, under which conditions, and whether an assertion actually observes it. Additional planning, review, coverage, parallelism, and interaction prompts helped with specific panel faults or false alarms, but none was demonstrated to solve that broader problem.

This review covers A–Q and notes the subsequent P/Q repeats and R experiments because they materially change how the last comparison should be read. It also compares the results with research and production work available through 23 December 2026.

## What was measured

The common task was an iteration of a local pension simulator that added Social Security and later earnings. Four frozen candidate applications were built from the same task: direct CLI, standalone Codex Server, Task World with an intent-only request, and Task World with additional guidance. Test authors generally used fresh, isolated `gpt-6.1-terra` sessions and did not receive the scored applications or known findings. Later authors could inspect a separate exercise implementation with the same brief and data; it was a useful practice system, **not a certified reference implementation**. Exact inputs and methods differ by trial.

This series evaluates test authoring, not every way Task World can find defects. In an earlier pension trial, an independent verifier found a chart-scale error, the builder repaired it, and a fresh verifier checked the repair. That single pair demonstrates a useful review-and-repair cycle without establishing its general success rate. [Earlier Task World trial](../../output/pension-benchmark/terra-verified/REPORT.md).

The fixed real-defect rubric contains six distinct issues across ten application/issue pairs: a lost credit when entering an equivalent historical contribution, phone overflow, a hidden stale validation error, missing source links, a hidden later benefit increase, and obscured wage-offset timing. A hit means a failing test actually exposed the issue on an affected application. The rubric and adjudication count unsupported failed assertions separately. Multiple failed tests can share one cause; a defect on two applications counts as two occurrences. See the [original rubric](../../output/pension-benchmark/test-authors/rubric.json).

From E onward, the experiments also used 16 one-at-a-time mutations of the separate practice application. A mutation counted as detected only if a test passed on the control and failed on the mutated copy. F received feedback from this same panel before it was scored. Other authors did not receive the mutation list, but later experimental design was informed by previous results. The panel and four applications therefore became development evidence for the overall series, even when individual authors remained blind.

| Trial | Main idea | Tracked real occurrences | Unsupported failures on four apps | Panel mutations |
|---|---|---:|---:|---:|
| A | Ask for comprehensive acceptance tests | 0/10 | 2 | — |
| B | Ask for boundaries, equivalences, invariants, and interactions | 2/10 | 2 | — |
| C | Ask for plausible implementation mistakes | 2/10 | 4 | — |
| D | Separate test design and implementation | 2/10 | 12 | — |
| E | Risk assessment, path inventory, then test authoring | 0/10 | 8 | 13/16 |
| F | Improve E using mutation feedback | 0/10 | 2 | 16/16 |
| G | Layered testing guidance and access to practice code | 0/10 | 8 | 10/16 |
| H | Independent review and one revision of G | 0/10 | 10 | 13/16 |
| I | One author follows a five-part plan | 2/10 | 13 | 14/16 |
| J | Five parallel authors follow the same plan | 0/10 | 31 | 14/16 |
| K | Function inventory and coverage feedback | 0/10 | 8 | 14/16 |
| L | Fresh interaction pass extends K | 0/10 | 8 | 14/16 |
| M | Test at the lowest suitable layer, with coverage feedback | 0/10 | 9 | 15/16 |
| N | Fresh interaction pass extends M | 0/10 | 11 | 15/16 |
| O | Ask for whole-outcome and value-association checks, extending M | 0/10 | 10 | 15/16 |
| P | Add a UI inventory to the interaction pass, extending M | 0/10 | 10 | 15/16 |
| Q | Require exact evidence for repeated-component associations, extending M | 0/10 | 10 | 15/16 |

The four 2/10 results all concern the same phone-overflow defect on two apps. D also exposed two instances of a separate off-mode `fraMonths` issue, whose classification depends on whether that field is required when benefits are off. Those are not part of the ten. A dash means the comparable panel result was not reported in the cited series. Counts of unsupported failures are failed test executions, not distinct underlying mistakes. Sources: [A–C](../../output/pension-benchmark/test-authors/README.md), [D](../../output/pension-benchmark/test-design/README.md), [E](../../output/pension-benchmark/test-risk/README.md), [F](../../output/pension-benchmark/test-mutation/README.md), [G](../../output/pension-benchmark/test-layered/README.md), [H](../../output/pension-benchmark/test-reviewed/README.md), [I–J](../../output/pension-benchmark/test-split/README.md), [K–L](../../output/pension-benchmark/test-inventory/README.md), [M](../../output/pension-benchmark/test-lowest/README.md), [N](../../output/pension-benchmark/test-interactions/README.md), [O](../../output/pension-benchmark/test-associations/README.md), [P](../../output/pension-benchmark/test-ui-inventory/README.md), and [Q](../../output/pension-benchmark/test-repeated-evidence/README.md).

## What the experiments discovered

### A good panel score can coexist with missed real defects

F detected all 16 mutations after receiving feedback about that panel, reduced unsupported failures from eight in E to two, and still detected none of the ten tracked application defects. In particular, its conversion mutation changed division into multiplication. Tests caught that large error but missed the historical floating-point boundary: in 1978, the equivalent contribution of $50.50 divided by the supplied rate `0.0505` produces `999.9999999999999` in JavaScript. Three apps then lost a credit. In the recorded scenario that changed the displayed benefit from $374 per month to zero. The actual boundary probe was performed after scoring and did not contribute to F's result. [F record](../../output/pension-benchmark/test-mutation/README.md) · [historical boundary](../../output/pension-benchmark/server-trial/README.md).

This is a gap in the distribution of examples, not proof that mutation testing lacks value. F demonstrates that feedback can teach the suite to catch the particular changes it was shown. It does not estimate performance against unfamiliar errors or numerical representations.

### Reaching code and naming a risk are not the same as checking an outcome

K and M reached all 36 inventoried practice functions, yet both missed the ten tracked occurrences. K exercised more measured branch outcomes than M, while M caught one additional mutation. The measurement excluded loops and individual logical operands, so it was not complete branch coverage in the general sense. Either way, entering a renderer could not show that each percentile label was paired with the right result. [K/M record](../../output/pension-benchmark/test-lowest/README.md).

The P/Q repeats make this especially concrete. All six authors started from M, caught 15 of 16 mutations, and missed the swap of early and late depletion labels. Five of the six notes identified the need for distinct values or explicitly described the association gap, but none added a test that caught the swap. The extra Q instruction permitted reporting a gap, and the logs do not establish when the first Q author recognized it. These observations show a difference between *recognizing* a gap and *closing* it; they do not isolate the cause. [P/Q repeats](../../output/pension-benchmark/test-pq-repeats/README.md).

### Assertions can hide the behavior they were meant to test

Several tests assumed that entering a contribution must populate a wage field, even though the brief allowed the user to switch between entry methods. Others required annual rows even when the brief allowed an equivalent summary. In some cases those assertions failed before later checks could reach the benefit or timing behavior. A passing test can also be weak: D checked later work, but the guided app's calculated increase was not visible in its summary and D passed. [D inspection](../../output/pension-benchmark/test-design/README.md) · [Q adjudication](../../output/pension-benchmark/test-repeated-evidence/README.md).

This does not mean every rejected assertion is unimportant. The classification is relative to the frozen brief and the recorded adjudication; some interface contracts are genuinely ambiguous. A useful verification system needs to preserve that ambiguity and show the actual assertion, inputs, observed result, and requirement behind each claim.

### More stages and more authors have costs without a demonstrated general payoff here

D's two authoring stages used 1.99–2.30 times B's token cost for any fixed nonnegative combination of the recorded token-category rates, yet detected the same two tracked occurrences. D also found the separate off-mode issue noted above. In the one I/J comparison, five parallel authors wrote 54 tests versus 19, used about 1.52 million reported tokens versus 476,446, and detected the same 14 mutations; I found the two phone occurrences and J found none. J finished the planning-and-authoring phase slightly faster under parallel execution, but generated more unsupported failures. These are individual observations, not estimates of general superiority. [D](../../output/pension-benchmark/test-design/README.md) · [I/J](../../output/pension-benchmark/test-split/README.md).

K's coverage-guided revision improved its own draft from 13 to 14 panel detections and reduced unsupported failures from 15 to eight. H's separate review and revision improved G's panel score from 10 to 13 but increased unsupported failures from eight to ten. Such stages can produce useful changes, but their value must be judged by actual defects found, false-alarm handling, and cost rather than by the existence of a review artifact. [K](../../output/pension-benchmark/test-inventory/README.md) · [H](../../output/pension-benchmark/test-reviewed/README.md).

### Subsequent R is important but does not settle the question

After Q, three R trials split discovery from implementation and instructed the implementer to test or account for each gap. R3 caught the remaining percentile-label mutation; R1 and R2 did not. All three discovery reports identified the missing check, and all three still missed the ten known occurrences. R's additions produced ten unsupported failures across the three trials, versus one across the three P runs and three across the three Q runs. R also changed the handoff, gap-accounting instruction, number of sessions, and token budget together, so the result cannot attribute R3's gain to any one of those changes. The recorded R analysis recommends retaining a single session as the default for this task and testing the close-or-explain obligation independently. [R record](../../output/pension-benchmark/test-split-discovery/README.md).

## How others are approaching the same problem

**Google: derive explicit contracts before generating tests.** A 2026 study asks an agent to document preconditions, postconditions, and undefined behavior before test generation. Across 90 historical production bugs, the authors report a 9.8 percentage-point improvement in bug detection over their direct-generation baseline at five attempts per bug. Their metric relies on historical buggy/fixed pairs and assesses boundaries relevant to the target bug, not the entire product. This supports testing a focused contract step, but it does not contradict D's disappointing result: D asked for a broad test design on one feature, not the same intervention or evaluation. [Google Research](https://research.google/pubs/grounding-ai-agents-in-contracts-an-empirical-evaluation-of-spec-driven-test-generation/) · [study details](https://arxiv.org/html/2608.17177v2).

**Meta: separate hardening from finding defects in the current change.** Meta's ACH generates concern-specific mutations and then tests to catch them; it is intended to harden against regressions. Its later JiTTests work instead generates tests for the actual proposed change, using both an intent-aware workflow and a behavioral-difference workflow. Rule-based checks, model assessors, and human review help triage the resulting failures. In the initial report, engineers confirmed eight of 41 reported candidate catches, including four assessed as potentially serious. The paper's 4× and 20× generation figures concern candidate or “weak” catches, not confirmed bugs. This resembles our distinction between a test that distinguishes versions and a substantiated product defect. [ACH](https://arxiv.org/abs/2501.12862) · [JiTTests paper](https://arxiv.org/abs/2601.22832) · [production description](https://engineering.fb.com/2026/10/29/security/catching-bugs-before-they-land-jittestings-human-on-the-loop-approach-at-full-scale/).

**Researchers: measure real bug detection as well as coverage and mutation.** One 2026 preprint studied 6,066 faulty implementations across five models and four Python benchmarks. It reported that generated inputs often reached faults while their assertions rarely detected them; the authors also caution that their function-level results may not generalize to larger applications. Another preprint found lower detection when tests were generated after exposure to faulty code than when generated independently, 14% versus 25% in its evaluated conditions. These are independent studies with different tasks and methods; neither gives a rate for Task World. They do make the experiment's oracle and independence concerns plausible beyond this one simulator. [Coverage and fault detection](https://arxiv.org/abs/2609.09315) · [coding before testing](https://arxiv.org/abs/2607.05139).

**Benchmark designers: use reproducible buggy/fixed pairs and specified properties.** IBM's TDD-Bench Verified evaluates tests written from issue descriptions by whether they fail before a fix and pass afterward; its paper reports 449 real-world issues. That offers a useful additional axis, though an issue description that identifies a bug makes a different task from discovering an unknown defect. PBT-Bench tests whether agents can derive properties from documentation and target difficult input regions; its 100 curated problems are seeded cases in Python libraries, not direct evidence about this UI. Both motivate more varied, independently checked problems rather than another optimization of the existing 16 mutations. [TDD-Bench Verified](https://github.com/IBM/TDD-Bench-Verified) · [PBT-Bench](https://arxiv.org/abs/2605.15229).

One additional caution: a 2026 preprint auditing feedback-driven test generation found that using one supposedly correct implementation as the oracle could inflate measured improvement, particularly for invalid or underspecified inputs. Agreement among implementations helps identify disagreements but is not itself proof of the intended behavior. That is directly relevant to the shared practice implementation in these experiments. [Oracle audit](https://arxiv.org/abs/2608.19626).

## Implications for Task World

1. **Preserve independent expectations.** Before the implementation is available, derive a small set of high-consequence requirements, valid input domains, representative examples, and independently checkable properties from the original request. Keep each expectation linked to its source and mark inference or ambiguity. A separate context helps reduce shared mistakes, but A–Q shows that independence alone is insufficient.
2. **Exercise outcomes at their actual boundaries.** For numerical rules, vary meaningful dimensions, not just nearby values at one chosen year. In this case, compare equivalent wage and contribution routes across historical rates and caps, with valid inputs on both sides of the credit threshold, using independently computed expectations. Include a browser journey because contribution conversion happens before the pure projection interface. Clear or deliberately set competing fields so their documented precedence is part of the case.
3. **Check relationships, not just existence.** For repeated cards or markers, use a scenario with distinguishable expected values and bind each label to its value. A count of three values cannot detect a permutation. For optional presentations, check the required information through an available display rather than requiring an unmandated layout.
4. **Use coverage, mutation, and diff-aware generation as discovery aids.** They can expose untested code and concrete behavior changes. Keep feedback mutations separate from a held-out panel, and do not call a behavioral difference a defect until its expectation is grounded in the original contract or independently established evidence. Preserve failing tests and evidence for adjudication; do not silently discard inconvenient failures.
5. **Treat a green generated suite as bounded evidence.** A failure should identify its contract, inputs, actual result, expected result, and whether it is a product defect, unsupported expectation, ambiguity, or execution problem. A requirement that could not be observed should remain explicitly unverified. Use an independently checked failure to drive repair and verify the corrected behavior on the submitted candidate.
6. **Spend extra effort where the decision warrants it.** A fresh review, a second author, or extra test generation can be useful for high-consequence or ambiguous behavior. The experiments do not justify making every one a default stage. Count uncached input, cached input, output, elapsed time, failed-test triage, and human review separately; token totals alone are not a bill.

These recommendations are hypotheses and design principles informed by the evidence, not demonstrated improvements to Task World's production reliability.

## A stronger next comparison

The next experiment should answer one question rather than tuning another prompt against the same 16 changes. A focused comparison would hold the Q workflow, author access, model, tools, and budget constant, and change only the obligation to **implement each material testable gap or record a concrete reason to defer it**. This is the specific confound left by R. Compare that with the existing Q-style gap-reporting instruction, with a predeclared scoring rubric and independent repetitions. If a longer budget is allowed for either arm, add an equal-budget control and report the cost.

Before running it:

- Treat the current pension applications and mutation panel as development material. Freeze fresh, held-out defects and independently reviewed behavioral expectations across several tasks, including numerical boundaries, stateful interactions, and visible UI associations. Reserve separate mutations for feedback and final evaluation.
- Include reproducible buggy/fixed pairs where possible, several valid implementation or presentation variants, and cases where the request is genuinely ambiguous. Keep the fixing change, protected cases, and grading evidence away from the author. A practice implementation or majority vote is a useful comparison, not the sole authority on correctness.
- Run multiple independent author sessions per arm and task. Report per-task outcomes and uncertainty; repeated runs on one fixed application are not independent samples of new tasks. Preserve exact prompts, author access, candidate identities, all failures, and session costs.
- Predefine the primary measures: independently confirmed defect/implementation pairs detected, unique unsupported assumptions and their affected executions, and unresolved or invalid tests. Report severity, mutation performance on both feedback and held-out panels, implementation compatibility, runtime, tokens by category, and human adjudication separately. A test failing on a buggy version and passing on a fix is evidence, but still review whether it encodes the intended contract.
- Include an equal-budget independent resampling control if testing a feedback loop. That distinguishes the value of the feedback from simply taking another model attempt. Do not promote a new workflow on a mutation gain alone.

The property-based, historical-rate idea can be evaluated as a separate factor after the close-or-defer comparison; otherwise new instructions, a second author, expanded domain generation, and additional budget would be confounded again. The existing post-hoc [reviewed regression suite](../../output/pension-benchmark/test-risk/README.md) remains useful to demonstrate observability, but it was written after the findings were known and cannot establish blind discovery performance.

## Evidence check for this review

I inspected the archived protocols, original prompts, rubrics, reports, and results. Using the installed Node 26.7.0, I ran the offline comparison scripts for K/M, the six P/Q trials, and the later R trials into temporary output files; each reconstructed JSON file matched its archived result byte for byte. These checks validate the recorded aggregation and receipts, not a fresh execution of the browser suites or independent rediscovery of the defects. No model calls or application changes were made for this review.

## Token accounting: A–Q

The recorded A–Q test-authoring workflows used **8,017,051 tokens**. The four scored application-builder sessions used **1,383,344 tokens**, or **0.17× the testing total**, with testing set to 1×. Each model session is counted once, including shared plans and inherited suites. The comparison counts uncached input, cached input, and output once each; reasoning is included in output.

| Token category | Testing A–Q | Four scored builds | Builds as a multiple of testing |
|---|---:|---:|---:|
| Uncached input | 643,448 | 96,968 | 0.15× |
| Cached input | 7,235,704 | 1,261,597 | 0.17× |
| Output | 137,899 | 24,779 | 0.18× |
| **Total** | **8,017,051** | **1,383,344** | **0.17×** |

The individual builder sessions used 317,031 tokens for Direct CLI, 480,671 for standalone Codex Server, 266,323 for Task World intent, and 319,319 for Task World guided: a mean of **345,836 per scored build**. These are full builder-session counts; they include the builders' own test-writing and browser activity and cannot be split precisely into implementation and testing. The [four build receipts](../../output/pension-benchmark/server-trial/results.json) also record earlier independent candidate reviews, which are excluded from the A–Q test-authoring total.

For a per-strategy comparison, the following table charges each strategy for the full test suite it would need, even if it reused earlier work. “New testing” records what was actually incurred when the series ran. The last column divides the mean cost of one scored build by that row's full testing total, so testing is 1× in every row.

| Trial | Full testing tokens | New testing tokens incurred | One average build / testing |
|---|---:|---:|---:|
| A | 261,916 | 261,916 | 1.32× |
| B | 266,680 | 266,680 | 1.30× |
| C | 250,112 | 250,112 | 1.38× |
| D | 538,242 | 538,242 | 0.64× |
| E | 361,140 | 361,140 | 0.96× |
| F | 673,047 | 311,907 | 0.51× |
| G | 380,586 | 380,586 | 0.91× |
| H | 704,122 | 323,536 | 0.49× |
| I | 476,446 | 476,446 | 0.73× |
| J | 1,520,497 | 1,502,340 | 0.23× |
| K | 885,389 | 885,389 | 0.39× |
| L | 1,115,637 | 230,248 | 0.31× |
| M | 807,527 | 807,527 | 0.43× |
| N | 1,108,923 | 301,396 | 0.31× |
| O | 1,180,256 | 372,729 | 0.29× |
| P | 1,200,319 | 392,792 | 0.29× |
| Q | 1,161,592 | 354,065 | 0.30× |

F includes E; H includes G; I and J share a plan; L includes K; and N–Q each include M. The new-testing column counts the shared work once. Full-suite rows are hypothetical standalone costs and must not be summed as actual spend. Sources: [A–J usage](../../output/pension-benchmark/test-split/results.json), [K/L usage](../../output/pension-benchmark/test-inventory/results.json), [M usage](../../output/pension-benchmark/test-lowest/results.json), [N/O usage](../../output/pension-benchmark/test-associations/results.json), and [P/Q usage](../../output/pension-benchmark/test-repeated-evidence/results.json).

The four later P/Q repeat sessions add 1,329,672 testing tokens, making testing 9,346,723 and the four scored builds 0.15× that total. The subsequent R sessions add a further 1,978,733, making testing 11,325,456 and the four scored builds 0.12×. These are outside the original A–Q total. The earlier practice application used by the mutation panel was built separately for 362,082 tokens; including it raises the five build sessions to 1,745,426, or 0.22× the original A–Q test-authoring total. The prior four candidate-review sessions used another 845,340 tokens and are also outside that original testing total. See [P/Q repeats](../../output/pension-benchmark/test-pq-repeats/results.json), [R](../../output/pension-benchmark/test-split-discovery/results.json), and the [earlier practice build](../../output/pension-benchmark/social-security/results.json).

These are recorded token volumes, not dollar costs. Cached input, uncached input, and output can have different prices. The totals exclude the creation of the common earlier baseline, unmetered human analysis, and any other work not captured in these receipts.
