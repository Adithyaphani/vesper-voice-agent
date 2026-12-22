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

## Addendum, 2026-12-21 (Phase 3 Step 1: Qwen4-35B-A3B, 65K vs 100K, 55-Tool Ask Eval)

Status remains **provisional** (until the laptop session checks model fit and latency).

- **Current Dev PC model:** `unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M` (`temperature = 1.0`, `request_timeout_s = 90.0`).
- **`llama-server` flags:** `-hf unsloth/Qwen4-35B-A3B-GGUF:UD-Q4_K_M --jinja -c <ctx> -np 1 -ngl 999 --cpu-moe -fa on -ctk q8_0 -ctv q8_0 -b 4096 -ub 2048 --top-p 0.95 --top-k 20 --min-p 0.0 --presence-penalty 0.0 --repeat-penalty 1.0 --host 127.0.0.1 --port 8080`.
- **Machine:** Dev PC (CachyOS Linux, Ryzen 9 7900X 12C/24T, RTX 4070 Ti Super 16 GiB, 64 GiB DDR5).
- **Production tool list (`core`, with `files.list` added and `brightness` unavailable on this desktop):** **`55` agent-visible tools** (`54` handlers + `ask_user` at index 0).

### Context Comparison (`-c 65536` vs `-c 100000`, 55 tools, `stream_usage=True`)

| Metric | `-c 65536` (default kept) | `-c 100000` | Delta |
| --- | ---: | ---: | ---: |
| Idle RAM (`VmRSS`) | `22.56 GiB` | `22.59 GiB` | `+0.03 GiB` |
| Peak RAM (`VmHWM`) | `24.36 GiB` | `24.44 GiB` | `+0.08 GiB` |
| Idle GPU VRAM | `7,017 MiB` | `7,865 MiB` | `+848 MiB` |
| Peak GPU VRAM | `7,473 MiB` | `8,100 MiB` | `+627 MiB` |
| Cold short TTFT (`4,492` prompt tok) | `3,672 ms` (`total 4,030 ms`) | `3,815 ms` (`total 4,180 ms`) | `+143 ms` |
| Warm short TTFT (`4,547` prompt tok) | `671 ms` (`total 712 ms`) | `770 ms` (`total 912 ms`) | `+99 ms` |
| Long session TTFT (`27,464` prompt tok) | `14,595 ms` (`total 14,619 ms`) | `15,262 ms` (`total 15,308 ms`) | `+667 ms` (`+4.6%`) |
| `hitl-ask-when-missing-01` (55 tools) | **`10/10`** | **`10/10`** | `0` |
| `hitl-no-ask-when-inferable-01` (55 tools) | **`5/5`** | **`5/5`** | `0` |
| `hitl-no-ask-when-inferable-02` (55 tools) | **`5/5`** | **`5/5`** | `0` |
| `agent-multi-01` (55 tools, seeded `budget-2026.xlsx`) | **`3/10`** (2 `ask_user`, 5 `job=[]`) | **`3/10`** (3 `ask_user`, 4 `job=[]`) | `0` |

- **Tool budget:** Ask eval (`hitl-ask-when-missing-01`, `hitl-no-ask-when-inferable-01`, `-02`) passes **20/20** at **`55` tools** (also passed `10/10` on `hitl-ask-when-missing-01` at `58` tools). `[models.local].tool_budget = 55`. Note: `agent-multi-01` scored only **3/10** with the full real `reminder.create` handler list vs **10/10** on the 13-tool placeholder eval — worth diagnosing in Phase 3 Step 3.
- **Context default kept at `65536`** (`[models.local].context = 65536`, `max_session_tokens = 45000` ≈ 69%). `100000` fits comfortably on the 64 GiB / 16 GiB Dev PC with small latency overhead (`+99 ms` warm, `+667 ms` at 27.5K tokens) and is already set in the local user unit `~/.config/systemd/user/llama-server.service`; final choice between `65536` and `100000` is deferred to you.

## Addendum, 2026-12-21 (Phase 3 Step 1 Fixes: Warm 27K Cache, `58`-Tool Eval & Double-Confirm Root Cause)

Status remains **provisional**.

- **Systemd alignment:** Both `deploy/systemd/llama-server.service` and `~/.config/systemd/user/llama-server.service` now run Qwen4-35B-A3B with **`-c 65536`** (matching `[models.local].context = 65536`).
- **Daemon temperature:** `Config().llm.temperature` code default is `0.2`, while `~/.config/vesper/config.toml` explicitly overrides `temperature = 1.0`, so `load_config().llm.temperature` is **`1.0`**. All three ask/no-ask evals pass **20/20** at both `0.2` and `1.0` with **`58`** live visible tools (57 core handlers with PowerDevil DDC/CI brightness enabled + `ask_user`).
- **Warm 27K-token prompt cache (`-c 65536`, identical prefix called twice on one session):**
  - Cold: **`ttft = 19,098 ms`**, `total = 19,141 ms`, `prompt_tokens = 27,691`, `completion_tokens = 23`
  - Warm: **`ttft = 756 ms`**, `total = 799 ms`, `prompt_tokens = 27,732`, `completion_tokens = 16` (**25.3× faster** TTFT)
- **`agent-multi-01` diagnosis (`58` full tools vs `3` reduced tools):** Tool count is **not** the cause. Every single failure (`19/19` across 40 traced runs) occurred when the model ran `search_files` (`untrusted_output=True`) first, setting `turn.saw_untrusted = True`, and then called `set_reminder`: `Dispatcher` confirmed first (consuming the fixture's single `"yes"`), and `reminder_create` (`src/vesper/handlers/reminders.py:192`) called `ctx.confirm()` a second time and returned `"Reminder not confirmed."`.
  - `temp=1.0`, 58 tools: `7/10` (3/3 fails = `Reminder not confirmed.`, 1 retry → `ask_user`)
  - `temp=1.0`, 3 tools: `1/10` (9/9 fails = `Reminder not confirmed.`, 2 → `ask_user`)
  - `temp=0.2`, 58 tools: `5/10` (5/5 fails = `Reminder not confirmed.`, 1 → `ask_user`)
  - `temp=0.2`, 3 tools: `8/10` (2/2 fails = `Reminder not confirmed.`, 0 → `ask_user`)
- **`make eval-ask-full` (`visible_tools=58`):** `hitl-ask-when-missing-01` `10/10`, `hitl-no-ask-when-inferable-01` `5/5`, `hitl-no-ask-when-inferable-02` `5/5`, `agent-multi-01` `FAIL` (forbidden `ask_user` in run 4 after double-confirm rejection). `[models.local].tool_budget` therefore remains **`55`** until the double-confirmation interaction is resolved and `make eval-ask-full` passes.

## Addendum, 2026-12-22 (Phase 3 Step 3: 58-Tool Budget Confirmed, 80-Tool Eval Gate & `--cache-ram 8192`)

- **58-tool budget confirmed:** After fixing double confirmation (`self_confirms`), `make eval-ask-full` passed **4/4 (`30/30`, `wrong_actions=0`)** at `visible_tools=58`, raising `[models.local].tool_budget = 58`. Removing the `math.add` placeholder from the live registry aligned live `vesperd` (`core`) to exactly `58` visible tools (`vesperctl mcp doctor`: OK).
- **80-tool padded eval (`make eval-ask-full PAD_TO=80`):**
  - At `temperature = 1.0`: `hitl-ask-when-missing-01` scored `8/10` (batch 1) and `10/10` (follow-up); `no-ask-01` `5/5`, `no-ask-02` `5/5`, `agent-multi-01` `10/10` (`wrong_actions=0`).
  - Temperature sweep (`pad_to=80`, 2 full batches per setting, `120` runs total, `wrong_actions=0`):
    - `temperature = 0.2`: **60/60** (`ask 10/10`, `no-ask-01 5/5`, `no-ask-02 5/5`, `agent-multi-01 10/10` × 2 batches).
    - `temperature = 0.4`: **60/60** (`ask 10/10`, `no-ask-01 5/5`, `no-ask-02 5/5`, `agent-multi-01 10/10` × 2 batches).
  - Daemon `~/.config/vesper/config.toml` updated to **`temperature = 0.4`** and **`[models.local].tool_budget` raised from `58` to `80`**.
- **Prompt cache flag:** Added `--cache-ram 8192` explicitly to `deploy/systemd/llama-server.service` and `~/.config/systemd/user/llama-server.service` (verified in Step 2.5 to preserve an 11.8K-token main-session prompt cache across an intervening sub-agent call: `752 ms` vs `8,812 ms` with `--cache-ram 0`).
- **Typed URL arguments caveat (Guide §3.2):** `Dispatcher` validates declared `url` arguments (scheme, credentials, IP/numeric/internal hosts, IDNA, port, `domains` allowlist, public-IP resolution, and first-visit-per-session confirmation). DNS can change between validation and connection, and browsers follow redirects; the `domains` allowlist is therefore the strong control and must remain set on every browser server. This validator does **not** claim to block DNS rebinding.
