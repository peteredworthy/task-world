# Scoped browser checks for static apps

Use this helper when an agent can build a local page but its shell cannot start Chromium. It runs Playwright on the host with a fresh browser for each MCP session. Each project supplies its own HTML, JS, CSS and test cases. The browser helper and its dependencies stay outside the project.

## Prepare a host

From the Task World root, use a recent Node.js runtime, npm and Codex with app-server support.

```sh
npm ci --prefix scripts/browser
node scripts/browser/node_modules/playwright/cli.js install chromium
npm --prefix scripts/browser test
npm --prefix scripts/browser run preflight
```

Run preflight on the same host that will launch the agents. It uses direct stdio and an ephemeral Codex Server thread without starting a model turn. Both load a fixture, fill a field, check the changed text, capture a JPEG and replay a test. Stop before launching a paid job if either fails.

## Connect a task

Use absolute paths from the host. In the implementation task of a trusted routine, add the following server. Commit the routine before selecting it. Keep the normal managed runner sandbox.

```yaml
mcp_servers:
  - name: browser
    command: /absolute/path/to/node
    args: [/absolute/task-world/scripts/browser/server.mjs]
    cwd: worktree
    include_verifier: true
```

Only opt in to verification for tools that are appropriate in a read-only review. The server runs as a host process. Its executable and arguments should come from the operator, never from a generated app. Each reviewer starts independently. The browser renders only local static assets through an intercepted origin with offline networking. It has no personal browser profile and exposes no host shell, URL navigation, filesystem writes or JavaScript evaluation tool. Use a container for untrusted code or an application requiring a live backend.

For direct Codex, supply equivalent per-run overrides with the working directory set to the candidate root.

```sh
codex exec --ignore-user-config --ephemeral --disable apps -s workspace-write \
  -c 'approval_policy="never"' \
  -c 'mcp_servers.browser.command="/absolute/path/to/node"' \
  -c 'mcp_servers.browser.args=["/absolute/task-world/scripts/browser/server.mjs"]' \
  -c 'mcp_servers.browser.cwd="/absolute/candidate"' \
  -C /absolute/candidate "Implement the change in SPEC.md and exercise the browser."
```

## Save and replay browser tests

Ask the builder and verifier to use `preview` to check inputs and inspect screenshots independently. Set `reload: true` after editing, `screenshot: true` for a viewport image, and optionally `width`, `height` and `scrollY`. The tool also reports text, fields, script errors and horizontal overflow. The `steps` argument uses the same format as the test suite. Use a text expectation to wait for debounced results.

Save cases in `browser.tests.json` at the project root and use `run_tests` to replay them. Every case gets a fresh context. A case must have at least one assertion. The host also fails cases on page errors, missing assets or horizontal overflow. Here is a complete example for the bundled fixture.

```json
[
  {
    "name": "Update the field on a phone",
    "width": 390,
    "height": 844,
    "steps": [
      {"visible": "#input"},
      {"click": "#input"},
      {"fill": "#input", "value": "123"},
      {"press": "#input", "key": "Tab"},
      {"expect": "#result", "contains": "Read 123"}
    ]
  }
]
```

Declare the independent host check in the project's `.task-world/config.yaml`. Task World's submission gate assigns a temporary home, so supply the installed Playwright browser cache directory explicitly. The host reads declarative JSON and does not run candidate test scripts through Node.

```yaml
test_command: node --test
host_validation_command: >-
  PLAYWRIGHT_BROWSERS_PATH=/absolute/browser-cache
  /absolute/path/to/node /absolute/task-world/scripts/browser/check.mjs .
test_command_timeout_seconds: 60
```

The strict command requires a page and a valid suite. For an initial spec-only Quick Change, append `--bootstrap` to run a readiness check while the checkout contains only the listed project metadata and documentation. This emits `host readiness only`. The first application file switches the check to the real project. Require an application result on the final tree. Remove the bootstrap option once the first page has shipped.

To grade either output independently, run `node scripts/browser/check.mjs /absolute/candidate`. The printed JSON includes the screenshot hash and passing case names. A green check covers the scripted behaviours. Inspect both viewport screenshots for misleading charts, overlapping canvas labels and missing information.
