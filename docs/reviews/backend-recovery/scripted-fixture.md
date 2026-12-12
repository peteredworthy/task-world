# Scripted workspace fixture

These checks qualify the **test inputs only**. They establish no Task World launch, planning, delivery or model result.

Each [stage directory](../../../tests/fixtures/backend_recovery/solution) holds complete builder output for `main.py` and `test_workspace.py`, stored with an additional `.txt` suffix. The app tests use isolated filesystems and run with `uv run python -m unittest -v test_workspace` in the target.

| Stage | Change | Observation before the change | Passing app tests |
|---|---|---|---|
| 1 | Versions and trash | Versions and trash returned 404. A hidden metadata write succeeded. | 3 |
| 2 | Live byte quota and activity | Setting quota returned 404. | 4 |
| 3 | Tags, transfer and search | Tags and copy returned 404. | 7 |

I seeded a disposable Git project with [seed_repository](../../../scripts/backend_recovery/workspace.py), tested each stage and committed the last pair for fixture validation. The independent `grade_commit` export of tree `e8b8fa7110d47f7aa081180e5fa4fb1138266690` passed all 56 protected cases and all 7 app tests. Two server processes (11746 and 11747) exercised durable metadata, atomic quota rejection, transfer, trash, retention and search. Release evidence must come from a separate, actual run and its own committed tree.
