# Workspace delivery trials

The [scripted trial](../../../../scripts/backend_recovery/trial.py) starts a disposable server, seeds a fresh Git repository and installs an unchanged copy of the committed `feature-delivery` YAML. The CLI requests a new grant, creates and starts the run. The local Codex app-server invokes tools against the disposable worktree. Only its loopback model knows the [scripted solutions](../scripted-fixture.md). The test selects later work from function names printed by the approved check on the preceding accepted tree. Inventory, worker and review prompts are distinct. The protected test suite never provides repair guidance.

This is a controlled demonstration. The predetermined replies and known implementation do not measure a model's independent planning ability. The real-trial count is zero.

## Final source and reviewable result

There were nine scripted attempts in all, including the seven development attempts below. Attempts 8 and 9 ran from clean targets on source `efb1db568d8372c717f3f7533d56e7cdc70b64588ad6dc260e167a06b7de9623` with identical launch arguments and approved public commands. Each installed the same YAML in a separate temporary Git repository. The two installations have different commit IDs. Both trials completed without intervention, rejected answers, repeated units, outstanding duties, queued work or orphaned owners. All 14 leases in each trial were released. The public result matched a cold read.

| Observation | Attempt 8, [filed launch](current/E1-f1f85e8c6a794fd47e681d11a0851c83c697fae108c05dc886f841675075a93b.json) and [grade](current/E2-93b78d4adfe1d179e23c61ef76406f01f8a8f2cbcf6cb39faaf185c85f086988.json) | Attempt 9, [repeat delivery](delivery/trial.json) and [clone receipt](delivery/clone.json) |
|---|---|---|
| Run | `544a1e77-12e7-4ff8-9327-6064b7a3d4a7` | `770fd285-09bf-4726-818a-e8c04db51846` |
| Branch | `orchestrator/run-544a1e77-12e7-4ff8-9327-6064b7a3d4a7` | `orchestrator/run-770fd285-09bf-4726-818a-e8c04db51846` |
| Commit | `5589b9f02f224727f6aeb09f73ef6911b9743dd3` | `3209e5f59c3362ad644259d5b52cca1d9859d5ed` |
| Routine commit | `ed5d6a49b1a02ee1308e374ad22b8e24a1accf26` | `1b5316d03a6ba4fd0d40c44bc6ec9450da14c141` |
| Wall time including independent grade | 60.72 s | 60.72 s |
| Public command time | 1,677 ms | 1,635 ms |
| Protected and app tests | 56/56 and 7/7 | 56/56 and 7/7 |
| Restart PIDs | 99500 → 99501 | 1706 → 1707 |

The protected grader exported each exact branch commit into isolated roots. No test skipped or retried. After writing versioned and tagged content, it restarted the app and confirmed durable metadata, atomic quota refusal, move, copy, trash, retention and search. Both deliveries changed only `main.py` and `test_workspace.py`. The [patch](delivery/workspace.patch) shows all 597 insertions and 80 deletions.

Each trial used one inventory turn, three planner turns, three builder turns, three independent reviewer turns and one final audit. All 11 input hashes matched the acknowledged turns in each trial. No turn ID was shared across trials. Three deterministic acceptance commands ran per trial. The metrics reported zero input, output and cached tokens with no priced model usage records. Cost is unknown. The local loopback used no paid inference.

### How the work changed

| Previous work | New evidence and decision in attempt 8 | Added work and accepted tree |
|---|---|---|
| Empty | The inventory of `main.py` found file operations without durable histories. | `history` implemented snapshots, trash and restores. Tree `a36dec450137cadfa30daf75ad8d2501ba044f07`. |
| History | Check `check-exec-fe8e4ff3b7fc4d96b12d116dcce5817f` listed both restore paths and no reservation function. | Added `quota` after `history` to cover both restores and record activity. Tree `9be7e5a54facf45cdb3136d03256037ccbf9903a`. |
| History and quota | Check `check-exec-74935f8a4a05438d9177679ffdec1880` now listed reservation and activity, with no transfer operation. | Added `organize` after `quota` for transfer, tags and search. Tree `e8b8fa7110d47f7aa081180e5fa4fb1138266690`. |

Both runs accepted the same three successive trees. The receipts retain the previous and amended work lists, cited record IDs, objectives, dependencies, scopes, check outputs and review IDs. Each decision created a new task unit. The scripted branch conditions and builder file contents live exclusively in the harness. These choices demonstrate how the backend accepts and executes a decision. Independent planning remains unverified.

### Inspect or reproduce the tree

Attempt 9 used the same [trial function](../../../../scripts/backend_recovery/trial.py) with a temporary caller that saved both Git refs before disposal. The local bundle is `tmp/backend-recovery/review/workspace.bundle` with SHA-256 `7cc32532e252990bf182197555d3a93709800acfcd4a1b15457688a69f830d65`. It retains original Git author metadata, so only the patch and receipts are included alongside this document. Bundle verification reported complete history. A fresh clone passed `git fsck --full`, had a clean working tree and matched both the recorded baseline and the run branch. The review branch belongs to the disposable example project.

The following commands reproduce the same tree without the local bundle. Verified by applying the saved patch to a new seeded repository and comparing the index tree to both finalization receipts.

```sh
D=$(mktemp -d /tmp/review-workspace.XXXXXXXX)
uv run python -m scripts.backend_recovery seed "$D/target"
git -C "$D/target" apply --index "$PWD/docs/reviews/backend-recovery/release/delivery/workspace.patch"
git -C "$D/target" write-tree
# e8b8fa7110d47f7aa081180e5fa4fb1138266690
```

## Development history

[Redacted observations](development-attempts.json) preserve the exact source, fixture and definition digests, launch arguments, IDs, planning changes, recorded failures and original receipt hashes for the seven development attempts. The original files remain under `tmp/backend-recovery/attempt-1.json` through `attempt-7.json`. These precede the final source capture. Each used its own disposable target. No failed run was resumed to produce a pass.

| Attempt | Run | Elapsed | Observation and correction |
|---|---|---:|---|
| 1 | No run | 3.71 s | CLI lacked `--qualify`. Added server qualification for the exact launch. |
| 2 | `ee4d64bb-06a9-460b-a052-b17e1079c4b4` | 67.76 s | Completed, but the branch response lacked `final_commit`. Added branch receipt readback. |
| 3 | `b6a103b5-ed51-4d85-a3c7-4da2e84a7a0a` | 59.06 s | The archival blockers endpoint returned 503 on a normal server. The typed result now reports current outstanding duties. |
| 4 | `d4b62942-df2d-48d4-89e7-ba4f7e34689f` | 66.32 s | First clean scripted output. Independent reconstruction matched its tree. Predates the inventory reader and full transport checks. |
| 5 | `18c6d0a1-37b4-4bd5-aef6-89d98d44f9bd` | 305.96 s | The inventory version duplicated the full specification and generated a 42,352-byte event. Activation blocked. The compiler removed mirrors and the preflight now checks event sizes. |
| 6 | `89e2ab5e-6577-4efa-8459-7986b666139c` | 61.78 s | Completed. Collector requested an agent trace for a deterministic check and received 404. It now counts checks separately. |
| 7 | `6eae5c69-46c6-4e5e-8ae4-2f9f3b31bda8` | 74.19 s | All 11 actual turns matched their acknowledgements. 56 protected tests, seven application tests and the two-process restart passed. |

The two successful development commits had the same output tree, `e8b8fa7110d47f7aa081180e5fa4fb1138266690`. The [independent product probes](../validation.md) included 105 activity events, combined search filters, metadata preservation and repeated restore collisions. The [later validator](../independent.md) inspected attempt 7 and deliberately corrupted the report to test false acceptance.
