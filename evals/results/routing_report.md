# Model routing eval: gpt-oss-20b vs gpt-oss-120b

ask judge: Claude, blind to model (answer order randomised per question), rag_vs_cag rubric. Single run per arm.

## ask (production RAG, 80 answerable + 20 out-of-scope, 8 companies)

| Arm | Correctness | Abstention (OOS) | Citations verified | Refusals | In tok/q | Out tok/q | p50 latency |
|---|---|---|---|---|---|---|---|
| 20b | 0.519 (n=80) | 20/20 | 81/97 (84%) | 2/100 | 2,025 | 544 | 1.1s |
| 120b | 0.562 (n=80) | 20/20 | 95/110 (86%) | 2/100 | 2,070 | 471 | 1.4s |

Correctness 20b - 120b: -0.044, 95% paired bootstrap CI [-0.094, +0.000], n=80 -> within CI (no detectable drop)
Judge check: Claude and the gpt-oss-120b judge gave the same score on 50/60 answers they both graded.

## explain (cited explainer, production verifier)

| Arm | Calls | Citations | Failed verification | Calls with 0 verified | In tok/call | Out tok/call | p50 latency |
|---|---|---|---|---|---|---|---|
| 20b | 17 | 259 | 57/259 (22.0%) | 0/17 | 3,090 | 4,919 | 30.4s |
| 120b | 30 | 334 | 46/334 (13.8%) | 0/30 | 3,914 | 3,297 | 42.4s |

Per-call failure rate 20b - 120b: +0.145, 95% CI [+0.058, +0.236], n=17 calls -> significant difference

## Token cost per request (real Groq token counts x price)

| Task | Price set | 120b $/1k req | 20b $/1k req | Change |
|---|---|---|---|---|
| ask | Oct-2026 (Groq docs via morphllm.com) | $0.593 | $0.315 | -47% |
| ask | Dec-2026 (pricingsaas.com tracker) | $1.018 | $0.540 | -47% |
| explain | Oct-2026 (Groq docs via morphllm.com) | $2.565 | $1.708 | -33% |
| explain | Dec-2026 (pricingsaas.com tracker) | $3.632 | $2.296 | -37% |

"Within CI" at this n means no detectable difference, not proven equivalence.

**Decision (n=80 answerable, Claude-judged):** "ask stays on 20b" still holds, but only just. The 20b-120b gap is -0.044 and the 95% CI upper bound is about +0.006 (+0.000 at 3 dp), so the gap is not significant. But 120b scored higher on 8 questions against 3 for 20b. 20b cuts ask token cost by 47%. Re-check if ask quality complaints appear.
