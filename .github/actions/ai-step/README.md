# AI step

Small reusable building block for CI: run an AI call with a
caller-supplied prompt and input, bind the output to a JSON Schema,
expose the schema-conforming JSON as a step output. Downstream steps
parse with `fromJSON(steps.<id>.outputs.result)` and branch on typed
fields.

The contract is the schema. When the model returns schema-conforming
JSON, the action exposes it on `result` and sets `conclusion=success`.
The action never hard-fails the pipeline: provider errors, timeouts,
and non-JSON output all degrade to `conclusion=failed` with an empty
`result`, a one-line `reason` output, a `::warning::` in the log, and
exit code 0. The caller knows
what a failed or empty result means for their pipeline, and decides
whether to continue or `exit 1`.

## When to use this vs `ai-pr-review`

- **`ai-pr-review`** — job-shaped reusable workflow for reviewing PRs.
  Owns checkout, commenting, sticky summaries, provenance footer.
- **`ai-step`** — step-shaped primitive for any AI-in / JSON-out flow.
  No PR awareness, no checkout, no write permissions. Classify a diff,
  extract fields from a changelog, pick a reviewer, summarize release
  notes — anywhere you want the model's answer as typed JSON a later
  step can branch on.

## Effort → model

| Effort | Anthropic            | OpenAI          |
|--------|----------------------|-----------------|
| low    | `claude-haiku-4-5`   | `gpt-5.4-mini`  |
| medium | `claude-sonnet-4-6`  | `gpt-5.3-codex` |
| high   | `claude-opus-4-7`    | `gpt-5.4`       |

## Usage

```yaml
jobs:
  classify-diff:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          repository: loft-sh/github-actions
          ref: ai-step/v1
          sparse-checkout: .github/actions/ai-step
          persist-credentials: false

      - id: diff
        run: |
          {
            echo 'text<<EOF'
            git diff origin/main...HEAD
            echo 'EOF'
          } >> "$GITHUB_OUTPUT"

      - id: classify
        uses: ./.github/actions/ai-step
        with:
          provider: anthropic
          effort: low
          prompt: |
            Classify this diff. Return JSON matching the schema.
          input: ${{ steps.diff.outputs.text }}
          output-schema: |
            {
              "type": "object",
              "required": ["severity", "areas"],
              "properties": {
                "severity": { "type": "string", "enum": ["low","medium","high"] },
                "areas":    { "type": "array",  "items": { "type": "string" } }
              }
            }
          anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}

      - if: steps.classify.outputs.result != '' && fromJSON(steps.classify.outputs.result).severity == 'high'
        run: echo "needs human review"
```

## How it works

The action installs the `anthropic` or `openai` Python SDK on the
runner, then calls the provider's chat API directly with its native
structured-output binding:

- **Anthropic** → Messages API with `output_config.format.schema`
- **OpenAI** → Chat Completions with `response_format.json_schema.schema`

No `claude-code-action`, no `codex-action`, no bun install. End-to-end
call is ~15s including SDK install; the LLM call itself is 2–4s. The
action never hard-fails: API errors, empty responses, and non-JSON
content all degrade to `conclusion=failed` with the upstream body
preserved in the CI log, unless `log-output` is `false`. Caller decides
how to react.

### Schema compatibility

Strict structured-output modes on both providers reject some JSON
Schema features:

- `minimum`, `maximum`, `minLength`, `maxLength`, `pattern` — rejected
- recursive schemas, `$ref` across documents — rejected
- objects: `additionalProperties` must be `false` (the action sets this
  automatically on any object node where it's missing, so you don't
  have to repeat it in every nested schema)

Structured output guarantees the **shape** of the result (fields
present, types match, enums respected). It does NOT guarantee semantic
correctness of the values — that's the model's reasoning. Validate
ranges and business rules in your downstream step, not in the schema.

### Output length

The Anthropic call generates at most `max-tokens` tokens (default
`4096`). A response that hits the limit is partial JSON, so the action
does not pass it on: it sets `conclusion=failed`, leaves `result` empty,
and sets `reason` to `response truncated at max-tokens N; raise
max-tokens`. A caller summarizing dozens of items should raise the
input.

The Anthropic SDK refuses a non-streaming request that could run longer
than 10 minutes (`_calculate_nonstreaming_timeout` in
`anthropic/_base_client.py`: 3600 s x `max_tokens` / 128000 must not
exceed 600 s). That caps `max-tokens` at `21333`; a larger value skips
the step with a reason.

OpenAI calls use the model's own output limit and ignore `max-tokens`;
a response cut off there (`finish_reason=length`) fails soft the same
way. Session mode ignores `max-tokens`.

### Tool use / MCP

Not supported in the single-call mode. If you need Claude Code tools,
MCP servers, or filesystem access during the reasoning step, reach for
`anthropics/claude-code-action` directly, or point the `agent` input at
a deployed managed agent (below) — the single-call mode stays the
minimal text-to-JSON primitive.

## Session mode: trigger a deployed managed agent

For a GitHub MCP server, the session launcher can maintain an installation
token in the attached vault. Supply all four inputs `github-app-id`,
`github-app-installation-id`, `github-app-private-key`, and
`github-app-repository` (`owner/repository`), together with `agent` and
`vault-id`. The installation must grant that repository Contents and Pull
requests write access and Metadata read access. The launcher mints a token
for only that repository, validates its returned scope, and updates the
matching static bearer credential before the session starts. It renews the
token during polling. The private key stays on the runner; the session gets
only the vault credential. Callers sharing a vault must use the same App and
scope. Tokens are not revoked on exit because another session may use one.
Existing CMA workload identity federation settings are unchanged.

Setting `agent` to the name of a deployed managed agent
(`loft-sh/ai-agents`: `pr-review-lead`, `sre-router`, ...) switches the
action from a one-shot Messages call to a managed-agent session. The
`prompt` and `input` become the session's opening user message, the
agent runs with its own tools, MCP servers, and sandbox, and its final
message lands on `result` — validated against `output-schema` on the
runner, since sessions have no provider-side structured-output binding.
Downstream steps and the `conclusion` contract do not change.

```yaml
- id: agent
  uses: ./.github/actions/ai-step
  with:
    provider: anthropic
    agent: sre-router
    prompt: |
      Investigate the alert below and return JSON matching the schema.
    input: ${{ steps.alert.outputs.payload }}
    output-schema: |
      { "type": "object", "required": ["severity"], "properties":
        { "severity": { "type": "string", "enum": ["page","ticket","ignore"] } } }
    anthropic-session-key: ${{ secrets.ANTHROPIC_SESSION_KEY }}
    vault-id: vlt_...          # only if the agent's MCP servers need it
    session-timeout-seconds: '900'
```

Read this before wiring it into a pipeline:

- **Anthropic-only.** `agent` with `provider: openai` skips with a
  reason — there is no OpenAI counterpart to the deployed agents.
- **Cost and latency change class.** A single call is ~15s and one
  model invocation; a session runs minutes and is billed at session
  scale (a pr-review panel run measures $20-47). Keep this mode behind
  an explicit per-caller opt-in, never on a default PR path.
- **The credential is different.** `anthropic-session-key` must be an
  API key for the Console workspace the agent is deployed in. The
  Messages-API `ANTHROPIC_API_KEY` cannot call the sessions API, and
  workspace keys do not cross workspaces. Never expose the key to fork
  PRs: callers inherit `ai-pr-review`'s same-repo guard
  (`github.event.pull_request.head.repo.full_name == github.repository`)
  and must not use `secrets: inherit`.
- **Workload identity federation works instead of a key.** A job that
  fetches its GitHub OIDC token (`permissions: id-token: write`,
  audience `https://api.anthropic.com`) and sets the
  `ANTHROPIC_FEDERATION_RULE_ID`, `ANTHROPIC_ORGANIZATION_ID`,
  `ANTHROPIC_SERVICE_ACCOUNT_ID`, `ANTHROPIC_WORKSPACE_ID`, and
  `ANTHROPIC_IDENTITY_TOKEN` (or `_FILE`) env vars can omit
  `anthropic-session-key` entirely: the SDK exchanges the OIDC token
  itself, and the resulting credential is session and workspace scoped.
  The OIDC fetch belongs in the calling workflow, not in this action.
  `ANTHROPIC_API_KEY` must be unset in that job, because it outranks
  federation in the SDK's credential chain.
- **Vaults.** Agents whose MCP servers authenticate through
  session-scoped vault credentials need `vault-id` or their MCP servers
  fail to initialize. A vault id names a resource, not a credential.
- **The agent's final message lands in public CI logs.** `result` and
  the raw output on validation failure are printed unmasked. A
  vault-backed agent can read credential-authorized material, and a
  prompt-injected turn can try to make it echo what it read, so never
  point an agent whose output may contain secret material at this
  action, and treat the agent's output as untrusted input downstream.
  When the answer may quote log lines or secrets that a later step
  redacts, set `log-output: false`: the answer and the raw output stay
  out of the log, a schema error names the failing schema keyword
  instead of the value. Read the answer from `result-file` in the next
  step: GitHub prints every step's `env:` values in its log, so passing
  `result` through `env:` puts the answer back in the log. Redact it
  before printing it anywhere.

  ```yaml
  - id: agent
    uses: loft-sh/github-actions/.github/actions/ai-step@ai-step/v1
    with:
      log-output: 'false'
      # provider, agent, prompt, output-schema as above
  - env:
      RESULT_FILE: ${{ steps.agent.outputs.result-file }}
    run: python3 redact_and_record.py --result-file "$RESULT_FILE"
  ```
- **Outbound network is unrestricted.** The per-run environment is
  created with unrestricted egress, matching how the deployed products
  run. The API's `limited` mode needs a per-agent host allowlist this
  generic trigger cannot know; a caller-facing knob is deliberate
  follow-up work if a caller needs narrower egress.
- **Completion is polled, not streamed.** The action polls session
  status until it leaves `running` and gates on `stop_reason=end_turn`
  (a visible answer is not a finished session — ai-agents PR #81). A
  session that outlives `session-timeout-seconds` ends the step with
  `conclusion=failed`.
- **Sessions are always deleted.** Every session (and its per-run
  environment) the action creates is deleted before the step ends, on
  success, failure, and timeout alike. A run you want to inspect in the
  Console belongs in `ai-agents`' own tooling, not CI.

### Mount input-file instead of inlining it

By default `input-file` is appended to the opening message. An agent
that hands its input to other agents then has to retype it into a file
they can read, paying output tokens for every byte. `input-file-mode:
mount` uploads the file through the Files API instead and mounts it in
the session at `/mnt/session/uploads/<file name>`; the opening message
names that path in place of the contents. `both` keeps the contents in
the message and also mounts the file, for moving an agent over without
changing what its lead reads.

```yaml
- id: agent
  uses: loft-sh/github-actions/.github/actions/ai-step@ai-step/v1
  with:
    provider: anthropic
    agent: qa-team-flake-fixer
    prompt: ${{ steps.input.outputs.prompt }}
    input-file: ${{ runner.temp }}/flake-autopilot/agent-input.json
    input-file-mode: mount   # agents read /mnt/session/uploads/agent-input.json
    output-schema: ${{ steps.input.outputs.schema }}
```

- **The path is stable.** It is the input file's own name, reduced to
  letters, digits, `.`, `_` and `-`, so an agent prompt can name it.
  The mounted copy is byte for byte what the caller wrote. Roster
  threads of a coordinator read the same path: a live probe on 30
  Nov 2026 had a roster thread hash the mount and match the source.
- **Requires `agent`.** A mount needs a session, so `mount` or `both`
  without `agent` skips with a reason. A missing or empty file fails the
  step before anything is uploaded; so does a file over 16 MiB.
- **The upload is workspace-visible and outside zero data retention.**
  Anyone with a key for the agent's workspace can read it while it
  exists, so give the file the same data review as a message. The
  action deletes the upload on every exit path, before it cleans up the
  session (a running session keeps its own copy, verified live), and
  uploads it with `expires_in_seconds` set to `session-timeout-seconds`
  plus an hour, so a job killed before its cleanup leaves nothing that
  outlives the expiry. The log names the file id and size, never the
  contents.
- **The credential also uploads and deletes files.** A workspace
  session key can (verified live). A federated job uses the same token
  for the upload as for the session; until a mounted run has passed
  under federation, treat its first run as the check that the rule's
  scope allows the Files API. An upload refusal fails the step with a
  reason, like any other session error.
- The transport follows the dispatcher contract in `loft-sh/ai-agents`
  `pr-review/src/filetransport.py`: bytes from a trusted local file,
  never a caller-supplied file id, and cleanup owned by the launcher.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|           INPUT            |  TYPE  | REQUIRED |  DEFAULT   |                                                                                                                                                                                                                                                                                                                                        DESCRIPTION                                                                                                                                                                                                                                                                                                                                         |
|----------------------------|--------|----------|------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|           agent            | string |  false   |            |                                                                                         Optional name of a deployed managed <br>agent (loft-sh/ai-agents). When set, the action <br>creates a managed-agent session against that <br>agent instead of a one-shot Messages <br>call: prompt and input become the <br>session's opening user message, and the <br>agent's final output lands on the <br>result output. Anthropic-only — combined with <br>provider openai the step skips with <br>a reason. Expect minutes of latency <br>and session-scale cost instead of a <br>15s single call.                                                                                           |
|     anthropic-api-key      | string |  false   |            |                                                                                                                                                                                                                                                                                                                    Anthropic API key. Required when provider=anthropic.                                                                                                                                                                                                                                                                                                                    |
|   anthropic-session-key    | string |  false   |            |                                                                                    Anthropic Console API key for the <br>workspace the agent is deployed in. <br>This is a different credential class <br>from anthropic-api-key: Messages-API and admin keys <br>cannot call the sessions API, and <br>workspace keys do not cross workspaces. <br>Required when agent is set, unless <br>the job provides workload identity federation <br>env vars (ANTHROPIC_FEDERATION_RULE_ID and friends), in which case <br>the SDK exchanges the job's OIDC <br>token itself and no static key <br>is needed.                                                                                     |
|           effort           | string |  false   | `"medium"` |                                                                                                                                                                                                                                                                                                        Effort level (low | medium | high) — maps to <br>a provider-specific model.                                                                                                                                                                                                                                                                                                         |
|       github-app-id        | string |  false   |            |                                                                                                                                                                                                                                                                                          GitHub App ID for the session <br>MCP credential. Requires all four github-app <br>inputs and vault-id.                                                                                                                                                                                                                                                                                           |
| github-app-installation-id | string |  false   |            |                                                                                                                                                                                                                                                                                                              GitHub App installation ID for the <br>session MCP credential.                                                                                                                                                                                                                                                                                                                |
|   github-app-private-key   | string |  false   |            |                                                                                                                                                                                                                                                                                                  GitHub App private key, used only <br>by the launcher to mint installation <br>tokens.                                                                                                                                                                                                                                                                                                    |
|   github-app-repository    | string |  false   |            |                                                                                                                                                                                                                                                                                                     Only repository to grant to the <br>installation token, in owner/repository form.                                                                                                                                                                                                                                                                                                      |
|           input            | string |  false   |            |                                                                                                                                                                                                                                               Optional data the model should act <br>on, appended to the prompt. Caller <br>sources it — a literal string, <br>a prior step output, or the <br>contents of a file read in <br>a prior step.                                                                                                                                                                                                                                                |
|         input-file         | string |  false   |            |                                                                                                                                                                                                              Optional path to a file whose <br>contents are appended after input. Use <br>it for data too large for <br>an input: inputs reach the script <br>through environment variables, and Linux refuses <br>to start a process when one <br>variable exceeds 128 KiB.                                                                                                                                                                                                               |
|      input-file-mode       | string |  false   | `"inline"` | How input-file reaches a managed agent: <br>`inline` (default) appends its contents to <br>the opening message; `mount` uploads it <br>through the Files API, mounts it <br>under /mnt/session/uploads by its own file <br>name, and names that path in <br>the message instead; `both` does both. <br>Mount it when the agent hands <br>its input to other agents, so <br>they read the file instead of <br>the agent retyping it. Requires agent. <br>The upload is workspace-visible, not eligible <br>for zero data retention, capped at <br>16 MiB, deleted when the step <br>ends, and set to expire an <br>hour after session-timeout-seconds in case the <br>job is killed first.  |
|         log-output         | string |  false   |  `"true"`  |                                                                                                                                                                 Print the answer on success, and <br>the raw upstream response on a <br>failure, to the job log. Set <br>'false' when the answer may quote <br>secrets or log lines that a <br>later step redacts: `result` still carries <br>the answer, the log does not, <br>and a schema error names the <br>failing schema keyword instead of quoting <br>the value.                                                                                                                                                                  |
|         max-tokens         | string |  false   |  `"4096"`  |                                                                                         Most tokens the model may generate <br>(positive integer). A response that hits the <br>limit ends the step with conclusion=failed <br>and a reason that names this <br>input, so raise it when the <br>output is long (for example a summary of dozens of items). Anthropic single-call <br>mode only: the Anthropic SDK refuses <br>non-streaming requests above 21333, so larger <br>values skip the step. OpenAI calls <br>use the model's own output limit <br>and session mode ignores this input.                                                                                           |
|       openai-api-key       | string |  false   |            |                                                                                                                                                                                                                                                                                                                       OpenAI API key. Required when provider=openai.                                                                                                                                                                                                                                                                                                                       |
|       output-schema        | string |   true   |            |                                                                                                                                                                                             JSON Schema (string) the model output <br>must conform to. Required. Structured output <br>is the contract — without a <br>schema the action skips. For `anthropic` this <br>becomes `output_format.schema` on the Messages API; for <br>`openai` it becomes `response_format.json_schema.schema`                                                                                                                                                                                              |
|                            |        |          |            |                                                                                                                                                                                                                                                                                                                             on the Chat Completions <br>API.                                                                                                                                                                                                                                                                                                                               |
|           prompt           | string |   true   |            |                                                                                                                                                                                                                                                                                                                        Instructions for the model. Passed verbatim.                                                                                                                                                                                                                                                                                                                        |
|          provider          | string |   true   |            |                                                                                                                                                                                                                                                                                                                           AI provider: `anthropic` or `openai`.                                                                                                                                                                                                                                                                                                                            |
|  session-timeout-seconds   | string |  false   |  `"1200"`  |                                                                                                                                                                                                                                                                               How long to wait for the <br>session to finish before giving up <br>with conclusion=failed. Only used when agent <br>is set.                                                                                                                                                                                                                                                                                 |
|          vault-id          | string |  false   |            |                                                                                                                                                                                              Optional vault id to attach to <br>the session. Agents whose MCP servers <br>authenticate through session-scoped vault credentials need <br>it or their MCP servers fail <br>to initialize. A vault id names <br>a resource, not a credential, so <br>it is safe to pass as <br>a plain input.                                                                                                                                                                                                |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

|   OUTPUT    |  TYPE  |                                                                                                                             DESCRIPTION                                                                                                                             |
|-------------|--------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| conclusion  | string |                           `success` when the AI step ran <br>and returned JSON; `skipped` when the <br>resolver vetoed the input; `failed` when <br>the provider errored, returned non-JSON, or <br>cut the response off at max-tokens.                             |
|   reason    | string |                                                                 One-line explanation when conclusion is skipped <br>or failed (for example a response truncated at max-tokens). Empty on success.                                                                   |
|   result    | string |                                                            Schema-conforming JSON string. Parse with `fromJSON(...)` <br>in downstream `if:` conditions. Empty when <br>`conclusion` is not `success`.                                                              |
| result-file | string | Path to a file in RUNNER_TEMP <br>holding the same text as `result` <br>(empty when `conclusion` is not `success`; unset when skipped). Read it in the next <br>step instead of passing `result` through <br>env:, whose values GitHub prints in <br>the step log.  |

<!-- AUTO-DOC-OUTPUT:END -->

## Testing

```bash
make test-ai-step
```

Runs the bats suite in `test/` against `src/resolve-config.sh`.

### Refresh a GitHub MCP credential without a session

GitHub App sessions and refreshes verify the calling repository, requested
repository, and vault before minting a token. `loft-sh/loft-enterprise` uses
the vault named `qa-team-flake-fixer`; `loft-sh/vcluster-pro` uses
`qa-team-flake-fixer-vcluster-pro`. Other repositories are not supported by
this credential path. Set `github-app-repository` to the calling repository
and `vault-id` to its matching vault if the pairing check fails. The action
must be able to retrieve the vault's display name.

Use `loft-sh/github-actions/.github/actions/ai-step/refresh@ai-step/v1` with
`vault-id`, `github-app-id`, `github-app-installation-id`,
`github-app-private-key`, and `github-app-repository`. The caller must supply
Anthropic workload identity federation environment variables and an identity
token. This renews the vault bearer once and starts no agent session. Failure
fails the step without printing API error details.
