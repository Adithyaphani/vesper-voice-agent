# Phase 0 report

Draft for validation · Nov 14, 2026 · @Thomas

Built from your probe result files, ADR 0001 and your notes. Numbers are copied from the JSON files. Anything I inferred is marked **Check**, and anything I could not find is marked **Needs your input**. Edit freely; once you sign it off, it is the record Phase 1 starts from.

## Summary

| Probe | Verdict | Headline | Open item |
| --- | --- | --- | --- |
| Recorder | Done | Backlog reads about 0.1 ms, live reads at least 61.9 ms; `CAUGHT_UP_S` = 31 ms | None |
| Model | Done, provisional | Qwen3.5-9B Q4_K_M: single 100%, multi 50%, asks 100%, spurious calls 0%; 1.3 s / 4.1 s | One model only; multi-tool target missed (`multi-01` needs the current date and the first call's result) |
| Sarvam | Done, with findings | 57 of 60 clips returned a final transcript; the final arrives about 63 ms (p50) after the speech-end event; without pings the connection closes at 60 s, with 5 s pings it stayed open for 150 s | Three clips never detected as speech; the 8 fan clips are not in the numbers yet (full-run file pending) |
| Wake word | Done | Contract confirmed; recall 95% at 0.5; `predict` p95 70 / 85 / 104 ms (quiet / llama / stress) | Near-miss phrases trigger at any threshold; no ambient false-wake rate yet |

## Environment

| Item | Value |
| --- | --- |
| Python | 3.13 (the guide's default was 3.12) |
| Model probe machine | Dev PC: Ryzen 9 7900X, RTX 4070 Ti Super, 64 GB DDR5-6000 CL30 |
| Machine for all probes | Dev PC (Garuda, Dragonized), the specs above |
| Laptop (Kubuntu 26.04, Plasma, Wayland) | Not measured in Phase 0 |
| Microphone | The default device (index -1) selected the right microphone |
| llama-server command | `llama serve -hf unsloth/Qwen3.5-9B-GGUF:Q4_K_M --jinja -c 8192 --port 8080` (the model is pulled from Hugging Face by tag, so the exact GGUF file is whatever that tag resolved to on the day) |

Every timing in this report was measured on the dev PC (RTX 4070 Ti Super, 12-core Ryzen). The laptop will be slower. If the daemon or llama-server will run there, the model latency and the wake `predict` timings under load need re-measuring on it before the wake-word load thresholds are trusted. That is a Phase 1 task, not a G0 blocker.

## 1. Recorder probe

Source: `recorder.json`

| Measure | Value |
| --- | --- |
| Backlog reads, max | 0.1 ms |
| Live reads, min | 61.9 ms |
| Suggested cutoff | 31.0 ms |

The two groups do not overlap: backlog reads return instantly and live reads take about one frame period (80 ms). The margin on both sides is wide, so the drain is reliable with this audio stack. **Proposed: `CAUGHT_UP_S` = 0.031.** The design's starting guess was about 0.040; either value works, because anything between about 1 ms and 60 ms separates the two groups.

## 2. Model probe

Source: `model_unsloth_Qwen3.5-9B-GGUF.json`, ADR 0001. Temperature 0.2, 3 runs per prompt, 11 prompts (33 runs).

| Group | Runs | Pass rate | Target | Result |
| --- | --- | --- | --- | --- |
| Single tool | 9 | 100% | 95% (with multi) | |
| Multi tool | 6 | 50% | 95% (with multi) | |
| Single and multi combined | 15 | 80% (12/15) | at least 95% | Missed |
| Missing detail (asks instead of guessing) | 9 | 100% | at least 80% | Met |
| No tool needed (spurious calls) | 9 | 100% pass, so 0% spurious | at most 10% spurious | Met |
| Latency | 33 | p50 1326 ms, p95 4059 ms | recorded, no target | |

**Failures.** Three of the 33 runs failed, all the same prompt: `multi-01`, verdict `wrong_tool`, in all three runs. There were no parse errors and no schema-invalid calls.

**What the failure was.** In `multi-01` the second call depends on the first call's result, and the prompt says "tomorrow", which the model cannot resolve because it does not know the current date. The model made the first call and asked the user a question instead of making the second. That is reasonable behaviour, and the single-response probe counts it as a miss. So the 50% understates the model. The fix is in Phase 1: put the current date in the system prompt, and judge multi-step prompts through the agent loop. `multi-02` (two independent tools) passed 3 of 3. For future runs, save `"names": names` in each probe row.

**Coverage gap.** The guide asked for 24 to 30 prompts and at least two models. This run has 11 prompts and one model, so there is no comparison.

**Decision.** ADR 0001 accepts Qwen3.5-9B Q4_K_M. **Marked provisional** (your call): revisit when the Phase 1 eval set can compare models on the agent loop, not on a single response. Phase 1 builds `AgentBackend` so the model is a config change.

**ADR 0001** was corrected (table figures, spurious-call wording, leftover template text, status provisional, `multi-01` explanation). Commit the new version.

## 3. Sarvam probe

Source: `sarvam.json` and `sarvam_idle.json`.

**Confirmed API facts**

| Item | Confirmed |
| --- | --- |
| Client | `from sarvamai import AsyncSarvamAI` |
| Message types | `from sarvamai.types import RealtimeAudioInput, RealtimePing` (you confirmed these and others in `sarvamai.types`) |
| Events seen | `session.begin`, `vad.speech_start`, `vad.speech_end`, `transcript.partial`, `transcript.final`, `pong` |
| Keepalive | Pings every 5 s were answered with `pong`, visible at 5, 10, 15, 20 and 25 s in the three rows with no speech |

**Results**

| Measure | Value |
| --- | --- |
| Clips | 60 |
| Clips with no final transcript | 3 (media-02 "play", media-05 "mute", tel-06) |
| `vad.speech_start` before `transcript.final` | 95% (57 of 60); every clip that got a final had the right order |
| Final after `vad.speech_end` | p50 63 ms, p95 105 ms, max 129 ms |
| Median WER, English | 0.0 |
| Median WER, mixed Telugu-English | 0.286 (7 clips with a result) |

`final_after_audio_end_ms` is empty for most rows, because the final arrives before the probe has finished sending trailing silence. Use `final_after_speech_end_ms`.

**Latency in practice.** The `vad.speech_end` event itself fires after the silence window (the probe used `silence_duration_ms=500`, **Check**). So from the moment you stop talking to the final transcript is roughly 0.5 s plus the 63 ms above. For the Phase 1 trace, the `speech_end` mark is the VAD event, not the end of your voice.

**The three clips with no speech detected.** In all three, Sarvam sent only `session.begin` and `pong` events until the 30 s timeout. Two are single-word commands ("play", "mute"), while "pause" and "next song" worked. **Check:** listen to these three files. If the audio is fine, short single-word commands are unreliable through Sarvam's VAD, which is a strong reason to handle them with the local command grammar first, as the design intends.

**Rows worth listening to.** WER is only a rough guide, and I read these by eye. These look like real errors, not formatting differences:

| Clip | Sarvam returned | You said | Why it matters |
| --- | --- | --- | --- |
| file-05 | "Hand it over." | "undo that" | Completely different command |
| file-04 | "and submit final report." | "rename it to final report" | Wrong action ("submit") |
| sys-08 | "Move this window to the left top." | "...to the left half" | Wrong target |
| sys-01 | "the screen." | "lock the screen" | Verb dropped |
| web-01 | "github.com." | "open github dot com" | Verb dropped |
| open-app-01 (last row) | "Firefox." | "open Firefox" | Verb dropped |
| file-02 | "...documents report." | "...Documents Reports" | Folder name changed; fuzzy matching against the index will need to absorb this |

Most of the remaining WER is formatting, not meaning: digits versus words ("10" versus "ten", "3:00 p.m." versus "3 pm", "9" versus "nine"), spelling ("Summarize" versus "summarise"), and word order ("Music pause" versus "pause the music"). The mixed Telugu-English clips that returned a transcript were all close to the intended meaning.

**Coverage.** Your manifest has 67 recordings, all by one speaker (thomas): 59 at 50 cm in a quiet room, and 8 at 150 cm with a fan running. The `sarvam.json` I worked from covers the first 60 rows, so 59 quiet clips plus one fan clip. You report that you then reran with a higher limit and tested all the phrases. **I have not seen that run's numbers**, so every figure in this section is for the 60-row run. If you send the new `sarvam.json`, I will refresh the tables and say how the 8 fan clips did. Only one speaker was recorded, so accent and voice variety are untested, which is fine for a personal assistant.

**Idle test.** Confirmed v1's finding.

| Setup | Result |
| --- | --- |
| No pings | Closed at 60 s with code 1008, reason "Inactivity timeout" |
| Ping every 5 s | Still open after 150 s (the test's end, not a failure) |

So the ping task is required, and 5 s is a safe interval, because the limit is 60 s. One connection per utterance with a 30 s hard cap never reaches the limit even without pings, but a follow-up window that holds a connection open would, so keep the ping task on every connection. The 1008 code is also the one to handle: treat it as "connection ended", return to IDLE and never retry in a loop.

**What this means for the design.** Roughly 9 of 60 clips (the three with no speech, plus the six error rows above) would have produced a wrong or empty command if Sarvam were the only path. That supports the design's local-first commands, read-back before risky actions, numbered candidates for files, and the 8 s no-speech timeout.

## 4. Wake-word probe

Source: `wake_quiet.json`, `wake_stress.json`, `wake_llama.json`, and the library grep output you pasted.

**Contract confirmed from the library (`inference/listener.py`)**

| Item | Value |
| --- | --- |
| Sample type | `int16`, passed to `predict` without conversion |
| Frame | 1280 samples (80 ms) |
| Window | 25 frames = 2.0 s = 32,000 samples, the latest frames concatenated oldest to newest |
| Hop | One frame: once the buffer is full, it predicts each time a frame arrives (**Check**: read from the grep lines, not run) |
| After a detection | The frame buffer is cleared |
| Threading | `predict` runs on a single-thread executor, off the event loop |
| Constructor | `WakeWordModel(models=[args.model])`: the keyword is `models` and the value is a list, even for one model |
| Result key | `hey_vesper` (the probe ran with that key; **Check** against `predict`'s return value) |

This matches the design's detection contract, so the wake consumer in Phase 1 can follow it as written.

**Results.** The recall and false-trigger numbers are identical across the three runs, as expected, because the audio and model are the same. Only timing changes.

| Threshold | Recall | Triggers on negatives |
| --- | --- | --- |
| 0.4 | 100% | not measured |
| 0.5 | 95% | 10 |
| 0.6 | 95% | 9 |
| 0.7 | 85% | 8 |

| `predict` time | Quiet | llama generating | CPU stress |
| --- | --- | --- | --- |
| p50 | 36.7 ms (46% of a frame) | 44.2 ms (55%) | 62.2 ms (78%) |
| p95 | 69.7 ms (87%) | 85.4 ms (107%) | 103.8 ms (130%) |
| max | 102.9 ms (129%) | 121.3 ms (152%) | 146.7 ms (183%) |

**Reading the numbers**

- **Recall.** 95% at 0.5 meets the 90% target. The recall values are multiples of 0.05, which fits 20 positives (the guide asked for 30). The exact counts were not recorded, and which positive missed is unknown. Not a blocker; if you rerun the probe, make it print both.
- **Threshold.** Raising 0.5 to 0.7 removes only 2 of the 10 negative triggers and costs 10 points of recall. This supports your decision to stay at 0.5.
- **Near-miss phrases trigger at any threshold.** The five highest-scoring negatives peak at 0.93 to 0.98. From the file numbers, and assuming you recorded them with `record_wake.py` as written, they correspond to "they vesper" (twice), "hey Jasper", "hey Hesper" and "hey Vespa". The model cannot separate near-homophones of your wake phrase. This is expected, and a false wake only times out, but it is where Track W's hard-negative mining will help.
- **No false-wake rate per hour yet.** The negatives total 2.4 minutes, which fits about 35 short clips, or about 20 near-miss clips plus one 60 s ambient recording. The mix was not recorded. Either way, 10 triggers in 2.4 minutes of deliberately confusing phrases says nothing about household noise, so the real rate comes from the three-day log.
- **Timing.** On a quiet machine the median is comfortable, but p95 is already 87% of the frame period and the maximum exceeds a frame (the maximum on a quiet run may be the first, warm-up call; **Check**). While llama generates, about one call in twenty takes longer than 80 ms. Under heavy CPU stress the median reaches 78% of a frame.

**What this means for Phase 1.** The three load rules in the design are justified: a dedicated executor, skipping to the newest window when behind, and the automatic stride. Expect skip-to-newest to fire while llama generates. The stride marks apply to a rolling average, and the JSON only has medians, so I used p50 as a proxy: the 65 ms mark sits just above the stress median (62 ms), so stride 2 should engage under heavy load but not under normal generation. **Proposed: keep `SLOW_MS` = 65 and `FAST_MS` = 50** as starting values, and retune after the Phase 1 load test.

**One more thing to read.** The grep output shows a comment in `session.py` saying some kernels "return wrong results" and that the embedding model runs one window at a time. Read that file's header before changing ONNX thread or provider settings.

## 5. Handoff to Phase 1

| Value | Proposed | Source | Status |
| --- | --- | --- | --- |
| `CAUGHT_UP_S` | 0.031 | Recorder probe | Proposed, wide margin |
| Local model | Qwen3.5-9B Q4_K_M | ADR 0001 | Provisional |
| llama-server flags | `-hf unsloth/Qwen3.5-9B-GGUF:Q4_K_M --jinja -c 8192 --port 8080` | Your command | Recorded |
| Sarvam ping interval | 5 s | Pongs observed; idle test | Confirmed: closes at 60 s without pings, open 150 s with them |
| Sarvam no-speech timeout | 8 s (the design's value) | No data to change it | Keep |
| End of speech to final transcript | about 0.5 s (silence window) plus 63 ms | Sarvam probe | Note for the trace marks |
| Wake input contract | As in the table above | Library code | Confirmed |
| Wake threshold | 0.5 | Your decision; probe agrees | Final for now |
| `SLOW_MS` / `FAST_MS` | 65 / 50 | Wake probe | Starting values |
| Python | 3.13 | Environment | Note |

## 6. G0 checklist

- [x] v1 archived read-only (your report).
- [x] New repository created from the layout: `src/vesper/` with all package stubs, `tests/`, `scripts/`, `probes/`, `fixtures/`, `pyproject.toml`, `uv.lock`, `makefile`, `LICENSE`, `README.md`.
- [x] Eval harness running (your report), with `schema.py`, `runner.py`, `__main__.py` and three case files, and `test_eval_harness.py`.
- [x] `trace.py`, `logging.py`, `secrets.py`, `protocol.py` present, with `test_trace_logging.py`, `test_smoke.py` and `test_lessons.py`.
- [x] Fixtures recorded and good (your report).
- [x] Secret scanner blocks a fake key (your report).
- [x] `make test`, `make lint` and `make eval` work (your report). The tree shows three case files; make sure the eval output reports at least 50 cases.
- [x] Recorder probe done; `CAUGHT_UP_S` chosen.
- [x] Model probe done, **one model**, D5 provisional by your decision.
- [x] Sarvam probe done, with import paths, event order, latency and idle behaviour recorded.
- [x] Wake probe done: contract confirmed, three timing runs recorded.
- [x] `docs/phase0-report.md` drafted (this file).

**Repo housekeeping spotted in the tree**
- There is no `docs/` folder yet, so this report and `docs/adr/0001-local-model.md` are not committed. Add them.
- `probes/results/` has only `recorder.json` and the model file. Commit `sarvam.json`, `sarvam_idle.json` and the three wake files too, so the numbers in this report can be re-checked.
- The file is `makefile` in lowercase. `make` finds it, but the guide calls it `Makefile`; either is fine, just stay consistent.

## 7. Open items before sign-off

1. Commit the corrected ADR 0001.
3. Send the new `sarvam.json` from the full 67-clip run, so the Sarvam tables cover the fan clips, and check media-02, media-05 and tel-06 again.
4. Confirm the eval run reports at least 50 cases.
5. Commit `docs/`, the report, the ADR and all probe results.
6. Phase 1: re-measure model latency and wake `predict` timing on the laptop.

## Source files

`recorder.json`, `model_unsloth_Qwen3.5-9B-GGUF.json`, `sarvam.json`, `sarvam_idle.json`, `wake_quiet.json`, `wake_stress.json`, `wake_llama.json`, `0001-local-model.md`, and the library grep output from your notes.
