# ADR 0001: Local model (D5)

Date: 2026-11-14
Status: provisional (accepted for Phase 1; revisit when the Phase 1 eval set can compare models on the agent loop)

## Context

The assistant needs reliable tool calling from a local model served by llama.cpp. The Phase 0 model probe sends each prompt once per run, three runs per prompt, at temperature 0.2, and checks the first response against the expected tool calls. Only one model was probed: 11 prompts, 33 runs.

## Options and probe results

Machine: dev PC (Ryzen 9 7900X, RTX 4070 Ti Super, 64 GB DDR5-6000 CL30).
Server: `llama serve -hf unsloth/Qwen3.5-9B-GGUF:Q4_K_M --jinja -c 8192 --port 8080`

| Model | Single tool | Multi tool | Asks instead of guessing | Spurious calls | Latency p50 / p95 |
| --- | --- | --- | --- | --- | --- |
| Qwen3.5-9B-GGUF:Q4_K_M | 100% (9/9) | 50% (3/6) | 100% (9/9) | 0% (0 of 9 no-tool prompts triggered a call) | 1.3 s / 4.1 s |

Single and multi combined: 80% (12/15), below the 95% target. There were no parse errors and no schema-invalid calls.

The only failure was `multi-01`, in all three runs, recorded as `wrong_tool`. In that prompt the second call depends on the result of the first, and the prompt refers to "tomorrow", which the model cannot resolve because it does not know the current date. The model made the first call and asked the user a question instead of making the second call. That is reasonable behaviour, and the probe counts it as a miss because it only checks a single response. `multi-02` (two independent tools) passed 3 of 3.

## Decision

Use Qwen3.5-9B with Q4_K_M quantization as the local model for Phase 1. It handled single-tool calls, missing details and no-tool prompts without a miss, and its latency is acceptable (p50 1.3 s). It is a decent fit for simple tasks that don't need much context.

The decision is provisional because only one model was compared and the multi-tool result is not a clean measurement (see above). The `AgentBackend` interface keeps the model a configuration choice, so changing it later does not touch the rest of the system.

## Consequences

- The current date and time go into the system prompt on every turn, so relative dates such as "tomorrow" resolve without a question. Deterministic time parsing in the scheduler handles reminder times where it can. *(Superseded in placement: see the addendum. The date goes at the start of the user message.)*
- Multi-step requests are judged through the agent loop, not a single response. `multi-01` is kept as an eval case and checked through the loop, where one call per response is expected when the second call depends on the first.
- Argument validation in Phase 1 covers the failure kinds in the probe results. This run had none to model (no parse errors, no schema-invalid calls), so the validator starts from the tool schemas and the missing-detail prompts.
- The failing prompt and the missing-detail prompts are kept as eval cases.
- Timings come from the dev PC. Model latency must be re-measured on the laptop before it is used for latency budgets there.
- Revisit this ADR when the Phase 1 eval set can compare at least one more model (for example the Qwen2.5 14B baseline) on the agent loop. Then set the status to accepted or supersede it with a new ADR.

## Addendum, 2026-11-28 (Phase 1, step 7, first run against the real model)

Status is unchanged: provisional. Three things in the text above need correcting or qualifying.

1. **Where the date goes.** The date and time are put at the start of the user message on every turn, not in the system prompt. llama-server rejects a second system message, and the agent already has one. With the date line in the message, `multi-01` passes through the agent loop (`agent-multi-01`), which is the check this ADR asked for.
2. **What "asks instead of guessing 9/9" measured.** The Phase 0 probe counted a response as asking if the model called `ask_user` **or** wrote plain text ending in a question mark, and the saved results do not record which. So the 9/9 shows the model did not guess a missing detail. It does not show that the model uses the `ask_user` tool. In the agent loop on Nov 28, `ask_user` was called in 2 of 360 first responses to prompts with a missing detail; the rest were plain-text questions. Temperature (0 and 0.2), a fixed or live clock, and the prompt cache made no difference. When the detail is present the model chose the right tool 180 of 180 times and never over-asked.
3. **Effect on the decision.** The model choice for Phase 1 stands, because the model never guessed. The fix is in the system prompt and tool wording (an explicit rule that questions go through `ask_user`), measured with `probes/ask_consistency.py`, and the human-in-the-loop eval cases are the check. If that does not work, this ADR is revisited with the Qwen2.5 14B comparison. Until the rule is measured, the multi-tool and asking results should be read as "provisional" in both senses.
