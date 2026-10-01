"""Versioned owner-approved operational retirement; canonical audit is retained.

Only these historical legacy identities are retired. Graph-mode collisions and
new legacy runs remain operational. This immutable source policy applies to
fresh restoration, replay, and already populated databases without rewriting
canonical history or touching worktrees and branches.
"""

from sqlalchemy import and_, func, not_
from sqlalchemy.sql.elements import ColumnElement

from orchestrator.db.orm.models import RunModel

RETIREMENT_POLICY_VERSION = "architecture-recovery-2026-09-30-v1"
SOURCE_CORPUS_MANIFEST_SHA256 = "cae6fd3c22c612d3129d3b675e0e84ed2777d5c368d24e686c67ea6b9011a7d0"
RETIRED_LEGACY_RUN_IDS: tuple[str, ...] = (
    "04818168-f301-4f0b-b755-ed9c4badf901",
    "09ae96ca-0a20-44cf-9163-2b47fc13919c",
    "0be2ef52-51bb-45c7-b205-472205315c67",
    "0f9a64b0-55c0-4a39-a890-7a05b3020122",
    "131bf95e-c5e7-4d0a-bf6a-207fd93f9aaa",
    "177454dc-b507-4b10-bbbf-5e6af1ce34cd",
    "17a78d9a-d2d6-4c66-8d2f-5552e92212c1",
    "1896282d-8edf-4731-b202-c6ea0b4c0f0a",
    "211353f8-d7ea-4e8f-a60e-9376b46c0c1d",
    "269b9541-1616-4bfb-a2f7-6e69713d1663",
    "2a78847f-cc61-46db-b8f0-ce0203a9a85b",
    "2b7b7410-a950-40c2-990a-00d0bbc579cc",
    "330e0347-41b4-4aa5-9fef-6ab2e2f39f70",
    "3684d00c-f63f-490f-ae71-9a9bf3f35870",
    "3868d26e-f6cc-4863-a5bf-a5b749843feb",
    "38ab0331-469b-4cd8-9ddd-0e3172ac3f30",
    "3ba4a106-d230-4866-88ce-c78d57e4e832",
    "3bd46598-0548-43e0-8db3-dcb5467d44ab",
    "3c391d7e-9ad4-43a3-8cd3-a32f1bba2346",
    "4204d27b-6541-4133-84ad-82d8f2326263",
    "4289fe54-c7eb-4d35-9d94-f01bb40528d2",
    "44f8c410-7dab-43b4-8f2d-9348bb1d83ce",
    "481149a8-8793-4da6-a845-9fd0830c2ab5",
    "4844a202-b6dd-4ce1-b990-a88c7b16d163",
    "52206429-d919-4178-a0e3-bda112506e8b",
    "5505daad-1fc9-46a0-b514-0fd74c8b6d7d",
    "5602fc84-f62e-41ab-9e33-e9ff28a62cac",
    "5ae62a13-cf20-471a-93ee-132613c5024f",
    "5d498e34-7701-4c31-b1ab-6b82a85431df",
    "5f61595c-68d8-469a-bb58-4307f6d0ed9e",
    "672cf982-3513-4469-b267-a07856e4c5a6",
    "6cc4e69c-9ff3-44e6-94f9-b988a2daa4c8",
    "6ce6cda9-45ec-412b-8657-a4a2a7710242",
    "6d335119-7e16-4455-ab17-67980fc893e5",
    "773643ca-8234-4aa3-b00d-f35ec72570d0",
    "7a03f18c-02b1-43f7-b7a1-c3e0e22372c5",
    "7c0fd63e-862d-4663-8bf7-844355d2dc14",
    "7eef8eaf-8fb7-4a70-9bb9-0934fabfb653",
    "7ff67bbe-4184-43de-9bc7-faf66bfc2c4e",
    "81b5f506-dbab-4d81-bc70-a7c73960af79",
    "896aaac4-1b23-4b6e-8154-12265c321bb3",
    "97f6db4e-a525-4b78-afb4-da0fe33c4237",
    "a2f920f6-ef11-4f71-9034-1d31a425df16",
    "a83f8de4-7028-4592-a229-13326b1464d8",
    "ae4bd571-0148-4a93-806e-318c7fe3c763",
    "aeebd6b1-3ef9-4505-9c84-a2ca3d9ba7f8",
    "b449f198-71ff-4da7-87b7-7e052e0c0e48",
    "be99a659-8fa2-44b0-9785-596bd792ef6d",
    "c8ae2eff-b53b-423e-acb1-fe82b90bcf2a",
    "cf4c18c1-b720-49f9-8764-7e3003a09291",
    "d24ac94b-b1b3-4580-9365-7b9a94bce300",
    "d6cf51be-2824-4c91-9a39-5df51f1f9641",
    "df143e53-f50d-43a5-b679-91e01ee0765d",
    "e02a7da8-e665-4bd8-a4a8-a216948a2a91",
    "e3c8089d-0004-4665-9d2b-eeb2183d3c93",
    "faa36935-84da-47eb-ad72-3dbbd03cc1ab",
    "faad2b67-d1e1-47d7-98d9-0d62e578e947",
    "faee8557-3bbb-4e8f-aa65-f548d7d85e6b",
)


def operational_run_predicate() -> ColumnElement[bool]:
    """Exclude exact historical legacy identities before limiting queries."""
    return not_(
        and_(
            RunModel.id.in_(RETIRED_LEGACY_RUN_IDS),
            func.coalesce(RunModel.execution_mode, "legacy") == "legacy",
        )
    )
