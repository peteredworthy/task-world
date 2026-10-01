# Independent report validation

Read-only source/evidence review of the deeper architecture report. I ran the
two no-model evidence scripts against disposable state; no live DB or model was
used, and no pytest suite was run.

## Corrections before treating the evidence labels as final

- **D02's persistence and prompt-loss mechanism is reproduced, with a producer
  boundary limit.** I independently ran `implementation_notes_probe.py` in the
  assigned worktree. It reports that the production batch-decision compiler
  emits the note, an in-memory projection retains it and the rendered prompt
  includes it, while a fresh `GraphEventStore` read retains the full event but
  the rebuilt projection and worker prompt omit it. The probe also attempts
  `GraphController.submit_patch`; that proposal is rejected because the fixture
  has no accepted plan artifact. The worker `node_created` event used for the
  store round trip is then appended directly through `GraphEventStore`, so the
  probe isolates and proves the persistence boundary but does not prove an
  accepted controller proposal or plan artifact currently produces this worker
  in a live run. Phrase the current issue as a reproducible retention loss for
  a canonical node-creation event carrying a compiler-produced field; keep the
  producer-to-accepted-run reachability claim qualified.

  I also independently ran `registry_coverage.py`: it reports 24 event types
  with projection omissions, 114 event-type/field occurrences, and zero
  required top-level omissions. The 114 figure is an occurrence count, not 114
  distinct fields or 114 defects. It supports the bounded audit statement, not
  a broad bug count.

- **D01 demonstrates a supported runtime path, with an important reachability
  bound.** `semantic_policy_probe.py` uses real `GraphController` callback and
  patch commands, SQLite persistence/readback, and artifact validation, so the
  callback/admission result is more than a direct helper test or a seeded
  projection assertion. The report itself accurately discloses that the
  compiled fixture gets a semantic output port added before seeding. That means
  it proves policy behavior for a valid accepted callback record, not that an
  ordinary compiled routine or model-backed worker currently emits that
  record. Keep the explicit callback-path qualification and avoid broadening
  “live” to ordinary routine execution. The probe also calls the real
  `GraphController.evaluate_final_gate` and records the blocker-set difference:
  inline `batch_id` and unrelated benchmark artifacts produce
  `final_gate_batch_contract_mismatch`, while reference content and the `id`
  alias case do not. That is runtime evidence of final-gate behavior. Every arm
  still has other blockers, so it does not establish a successful completion
  bypass.

- **D03's paired control is valid for the claimed catch-location comparison.**
  In the current source, deleting the bound Agent makes
  `resolve_agent_binding` raise `AgentNotFoundError` during
  `assemble_graph_dispatch_context`, before `dispatch` enters its typed catches.
  The probe performs deletion through `AgentService`, then runs the production
  driver/outbox and observes three delivery attempts, zero runner starts, and a
  runtime-death failure record. Its second case raises the public
  `AgentConfigError` from a concrete factory's `create_runner`; dispatch catches
  it and calls `_invalid_execution_contract`, with one delivery attempt and zero
  starts. This is a valid injected control case, not evidence that every
  `AgentConfigError` follows that path. The exact finding should remain scoped
  to missing-agent context assembly versus a caught runner-configuration
  failure. The report correctly notes no HTTP request was made.

- **D04 is a repaired historical race plus a future-extension risk, not a
  current race finding.** The report says the pending-stop guards remain and
  describes the two interleaving tests as evidence that the known race is
  protected now. Retain that qualification wherever D04 is summarized; its
  “latent risk” is about future commands omitting transaction-time authority
  checks. It does not support listing stop-versus-continuation as a reproduced
  current defect.

## Supported conclusions

The source and probe evidence support the narrower architecture diagnosis:
several execution meanings are decided at handoffs between independent
contracts. D01 shows an accepted artifact's payload representation and role
can affect unrelated admission in the supported callback path. D02's
independent round-trip probe reproduces retained-event versus projection/prompt
loss, while leaving controller acceptance of the producer proposal unproven.
D03's driver probe shows failure disposition changes across context assembly
and runner construction. D04's source/tests document the extra transaction
guard required when signal authority changes without graph-position change.
These support stabilization work on shared authority/retention/disposition
contracts. They do not establish a general production frequency, an ordinary
model-run incidence rate, or a need to replace the graph engine.
