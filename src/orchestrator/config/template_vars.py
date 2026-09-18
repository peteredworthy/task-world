"""Pure ``{{key}}`` placeholder substitution against a flat variables dict.

Deliberately dependency-free (no IO, no subprocess) so the graph kernel
(``src/orchestrator/graph/`` — see AGENTS.md kernel-purity rule) can import
it directly instead of hand-rolling its own copy. For file-content
interpolation (``{{file:path}}``) use
``orchestrator.workflow.agent.templates.resolve_template`` instead, which
layers that IO-based behavior on top of the same plain-variable pass.
"""

from __future__ import annotations

import re
from typing import Any


_PLAIN_VARIABLE = re.compile(r"\{\{([^{}]+)\}\}")


def resolve_plain_variables(template: str, variables: dict[str, Any] | None) -> str:
    """Replace every ``{{key}}`` with ``str(variables[key])``.

    Keys with no matching entry in *variables* are left as literal
    ``{{key}}`` text rather than raising, so partially-configured run
    contexts don't crash command resolution.
    """
    if not variables:
        return template

    def replacement(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(variables[key]) if key in variables else match.group(0)

    return _PLAIN_VARIABLE.sub(replacement, template)
