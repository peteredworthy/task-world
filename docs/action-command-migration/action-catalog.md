# Action catalog contract

`ActionSpec` is the only definition of an action that a runner can receive. A catalog resolves specifications for one authenticated actor and one execution context, then transport renderers consume that resolved result. It does not create a universal runner interface: the binding carries the delivery mechanics that differ among Codex Server, OpenHands, CLI subprocess, and graph execution.

```python
ActionSpec(
    name: ActionKind,
    payload_model: type[BaseModel],
    target_model: type[Target],
    actor_policy: ActorPolicy,
    validity_policy: ValidityPolicy,
    idempotency_policy: IdempotencyPolicy,
    phases: frozenset[Phase],
    bindings: Mapping[RunnerKind, DeliveryBinding],
    aliases: tuple[ActionAlias, ...],
)
```

`DeliveryBinding` identifies how the selected runner completes the action, for example a Codex dynamic-tool callback, an OpenHands native tool, a scoped MCP method, a CLI operator fallback, or a graph macro. It includes the rendered input schema, callback/context binder, prompt text if any, and dispatch key. It must not use prompt text as evidence that delivery exists.

## Resolution rules

`Catalog.resolve(actor, target, phase, runner, execution_context)` returns an action only when all of these are true:

1. The action has a command handler and strict payload/target model.
2. The actor is authorized and the target belongs to its run/task/execution.
3. The target state and expected revision/attempt/interaction fences permit the action.
4. The selected runner has a concrete binding capable of delivering the action in this execution context.
5. The phase or node contract authorizes the action.

Renderers receive only resolved actions. Direct ingress for an unresolved action goes through the handler and returns `Unsupported` or `Rejected`; it cannot silently succeed. Alias normalization occurs before authorization and dispatch. A catalog implementation rejects ambiguous aliases and duplicate canonical names at construction.

## Current duplication to retire behind renderers

| Current concern | Evidence | Catalog replacement |
| --- | --- | --- |
| Graph planner names and contract narrowing | `src/orchestrator/runners/planner_tools.py:13-35,98-154` | Graph binding plus node-contract policy |
| MCP schemas and hard-coded dispatch | `src/orchestrator/api/mcp/tools.py:26-61,214-243` | MCP renderer and binding dispatch key |
| MCP server phase registration | `src/orchestrator/api/mcp/server.py:35-104` | Resolved MCP registration set |
| OpenHands/CLI MCP phase scope | `src/orchestrator/runners/mcp_scope.py:10-70` | Scoped MCP binding renderer |
| Codex dynamic schemas and callback allowlist | `src/orchestrator/runners/agents/codex/common.py:380-407,951-1009,1342-1383` | Codex dynamic-tool binding |
| CLI prompt and fallback language | `src/orchestrator/runners/agents/claude_cli/agent.py:307-318,415-490,642-733` | CLI delivery binding and explicit operator fallback |
| OpenHands tool construction | `src/orchestrator/runners/agents/openhands/agent.py:417-434,701-771` | OpenHands native/MCP binding |

## Binding constraints that the catalog must preserve

- Reliable-plan roots require `construct_reliable_plan_region`; preflight validates its schema and rejects missing support. See `src/orchestrator/runners/planner_tools.py:37-50,157-217`.
- Node `available_tools` may narrow graph authorization and may not grant an unauthorized action. See `src/orchestrator/runners/planner_tools.py:105-123`.
- Codex callback invocations outside its allowed set reject. See `src/orchestrator/runners/agents/codex/common.py:1363-1383`.
- OpenHands Docker rejects graph MCP. See `src/orchestrator/runners/agents/openhands/docker_agent.py:124-138`.
- MCP server construction rejects unknown allowed-tool names. See `src/orchestrator/api/mcp/server.py:70-75`.
- Existing v1/v2 callback field parsing, legacy graph constructor names, CLI REST/MCP modes, and non-orchestrator MCP servers remain compatibility aliases until clients migrate.

## Representative resolved actions

| Canonical action | Codex Server | OpenHands | CLI subprocess | Graph |
| --- | --- | --- | --- | --- |
| `request_clarification` | Dynamic callback with task/attempt binder | Native or scoped MCP tool | Scoped MCP only when reply delivery exists; otherwise omit | Execution/lease-bound graph bridge |
| `answer_clarification` | External REST/MCP adapter | External REST/MCP adapter | External REST/MCP adapter | Graph interaction adapter |
| `submit_task` | Dynamic callback | Native/scoped MCP | Scoped MCP callback | Graph callback command |
| `complete_verification` | Dynamic callback | Native/scoped MCP | Scoped MCP callback | Graph decision/callback command |
| `resolve_recovery` | Dynamic callback when runner supports it | Native/scoped MCP when supported | Operator fallback or omitted, never callback-advertised without delivery | Recovery command with graph fences |

The table specifies binding differences, not different application actions.
