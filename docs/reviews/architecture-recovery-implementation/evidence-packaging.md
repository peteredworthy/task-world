# Evidence packaging for integration

All accepted application source bytes remain identical to final gate 15 and the final Astra review. Review bindings describe the original pre-commit state.

The secret scanner reported 2,585 findings in retained evidence. These were checksum-only JSON entries, four React variable assignment lines in bundled render probes, and a report line naming an API JSON artifact. The exact verified lines were added to the repository’s existing false-positive rules. No credential pattern or evidence directory is excluded; all hooks remain enabled. Evidence bytes and their original hash bindings remain unchanged.

The historical `verifier-core-pass1-evidence/architecture_import_probe.py` is archived as `architecture_import_probe.py.txt`. Its bytes are unchanged. Historical bindings and logs retain its original filename; this packaging note supplies the filename mapping. The file represents an earlier probe, rather than an executable production module.
