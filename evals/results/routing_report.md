# Model routing eval: gpt-oss-20b vs gpt-oss-120b

Judge gpt-oss-120b (same family as both arms; any self-preference favours 120b). Single run per arm.

## ask (production RAG, 24 answerable + 6 out-of-scope)

| Arm | Correctness | Abstention (OOS) | Citations verified | Refusals | In tok/q | Out tok/q | p50 latency |
|---|---|---|---|---|---|---|---|
| 20b | 0.500 (n=24) | 6/6 | 26/32 (81%) | 1/30 | 2,049 | 439 | 16.5s |
| 120b | 0.562 (n=24) | 6/6 | 28/32 (88%) | 0/30 | 2,114 | 481 | 17.2s |

Correctness 20b - 120b: -0.062, 95% paired bootstrap CI [-0.188, +0.042], n=24 -> within CI (no detectable drop)

## explain (cited explainer, production verifier)

| Arm | Calls | Citations | Failed verification | Calls with 0 verified | In tok/call | Out tok/call | p50 latency |
|---|---|---|---|---|---|---|---|
| 20b | 17 | 259 | 57/259 (22.0%) | 0/17 | 3,090 | 4,919 | 30.4s |
| 120b | 30 | 334 | 46/334 (13.8%) | 0/30 | 3,914 | 3,297 | 42.4s |

Per-call failure rate 20b - 120b: +0.145, 95% CI [+0.058, +0.236], n=17 calls -> significant difference

## Token cost per request (real Groq token counts x price)

| Task | Price set | 120b $/1k req | 20b $/1k req | Change |
|---|---|---|---|---|
| ask | Oct-2026 (Groq docs via morphllm.com) | $0.606 | $0.286 | -53% |
| ask | Dec-2026 (pricingsaas.com tracker) | $1.039 | $0.507 | -51% |
| explain | Oct-2026 (Groq docs via morphllm.com) | $2.565 | $1.708 | -33% |
| explain | Dec-2026 (pricingsaas.com tracker) | $3.632 | $2.296 | -37% |

"Within CI" at this n means no detectable difference, not proven equivalence.
