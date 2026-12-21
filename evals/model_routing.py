"""Per-task model routing eval: gpt-oss-20b vs gpt-oss-120b on Atlas's production chains.

Decides core.llm.ROUTES. A task stays on 20b only if 20b's score is within the 95% paired
bootstrap CI of 120b (CI of 20b - 120b includes 0) and guardrails don't regress.

  ask      production answer_question (RAG) on evals/atlas_eval_set.json, judged by gpt-oss-120b
           with the rag_vs_cag rubric. Guardrails: out-of-scope abstention, citation verification.
  explain  production explainer prompt per ingested ticker, citations checked by the production
           verifier (as scripts/measure_citation_grounding.py). Unit = one call (citations cluster per call).

Both arms pin ROUTES[task] = (model, model) so a 429 never gets answered by the other arm's model.
Tokens are Groq's own usage counts, summed over every call a request makes (incl. resamples).

Stages (resumable; results in evals/results/routing_*.jsonl, report in routing_report.md):
  ./venv/Scripts/python.exe evals/model_routing.py [ask|explain|judge|report|all] [--samples N]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from dotenv import load_dotenv

load_dotenv()

import numpy as np

from evals.rag_vs_cag import (
    EVAL_SET, JUDGE_PROMPT, RESULTS, RUBRIC_ANSWERABLE, RUBRIC_OOS, QuotaExhausted, _append, _load, _paired_ci,
)

ASK_RUNS, ASK_JUDGED = RESULTS / "routing_ask_runs.jsonl", RESULTS / "routing_ask_judged.jsonl"
# Grades written by Claude, blind to model (A/B order randomised), same rubric; preferred over the Groq judge.
ASK_CLAUDE_JUDGED = RESULTS / "routing_ask_claude_judged.jsonl"
EXPLAIN_RUNS, REPORT = RESULTS / "routing_explain_runs.jsonl", RESULTS / "routing_report.md"
ARMS = {"20b": "openai/gpt-oss-20b", "120b": "openai/gpt-oss-120b"}  # 20b first: limits are per model
ASK_MIN_GAP = 25  # seconds between ask calls to the same model
# $/M tokens (input, output). groq.com/pricing could not be fetched; both sets are second-hand.
PRICES = {
    "Oct-2026 (Groq docs via morphllm.com)": {"20b": (0.075, 0.30), "120b": (0.15, 0.60)},
    "Dec-2026 (pricingsaas.com tracker)": {"20b": (0.17, 0.36), "120b": (0.33, 0.71)},
}


def _metered(task: str, model: str):
    """Pin task to model and return a dict that accumulates Groq usage across calls."""
    from core import llm

    llm.ROUTES[task] = (model, model)
    usage = {"in": 0, "out": 0, "calls": 0}
    real_call = llm._call

    def call(*a, **k):
        result = real_call(*a, **k)
        u = getattr(result["raw"], "usage_metadata", None) or {}
        usage["in"] += u.get("input_tokens", 0)
        usage["out"] += u.get("output_tokens", 0)
        usage["calls"] += 1
        return result

    llm._call = call
    return usage


def _daily_quota(exc: Exception) -> None:
    if "per day" in str(exc).lower():
        raise QuotaExhausted(str(exc)[:300]) from exc


def stage_ask() -> None:
    import core.ask_chain as ask
    from config.tickers import TICKERS_BY_SYMBOL
    from core import llm
    from groq import APIStatusError, BadRequestError, RateLimitError

    items = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    gen_errors = []
    done = _load(ASK_RUNS, lambda r: (r["arm"], r["id"]))
    seen = []
    real_resolve = ask._resolve_citations
    ask._resolve_citations = lambda d, l: (seen.append((len(d), len(out := real_resolve(d, l)))), out)[1]
    usage = _metered("ask", ARMS["20b"])  # patches llm._call once; the model is re-pinned per call below
    last_start = dict.fromkeys(ARMS, 0.0)

    def answer(it):
        # gpt-oss sometimes returns empty/invalid JSON (400 json_validate_failed), which production does not retry.
        # Resample once; if it fails again, record it as a failed answer (graded 0) rather than dropping the pair.
        for attempt in range(2):
            try:
                return ask.answer_question(it["ticker"], it["quarter"], TICKERS_BY_SYMBOL[it["ticker"]].company_name,
                                           it["question"], [])
            except BadRequestError as exc:
                if "json_validate_failed" not in str(exc):
                    raise
                gen_errors.append(1)
                print(f"  ask q{it['id']:02d} json_validate_failed (attempt {attempt + 1})", flush=True)
        return None

    # Question-major: each day's free-tier quota (100 requests/model) yields complete 20b/120b pairs.
    for it in items:
        for arm, model in ARMS.items():
            if (arm, it["id"]) in done:
                continue
            llm.ROUTES["ask"] = (model, model)
            # ~2.6k tokens per call against 8k tokens/minute per model.
            time.sleep(max(0.0, ASK_MIN_GAP - (time.monotonic() - last_start[arm])))
            last_start[arm] = time.monotonic()
            usage.update({"in": 0, "out": 0, "calls": 0})
            seen.clear()
            gen_errors.clear()
            t0 = time.monotonic()
            try:
                try:
                    ans = answer(it)
                except (RateLimitError, APIStatusError) as exc:
                    _daily_quota(exc)
                    if exc.status_code not in (413, 429):
                        raise
                    print(f"  ask {arm} q{it['id']:02d} hit {exc.status_code}; waiting out the minute", flush=True)
                    time.sleep(65)
                    usage.update({"in": 0, "out": 0, "calls": 0})
                    seen.clear()
                    t0 = time.monotonic()
                    ans = answer(it)
            except (RateLimitError, APIStatusError) as exc:
                _daily_quota(exc)
                raise
            row = {"arm": arm, "id": it["id"], "model": model, "answer": ans.answer if ans else "",
                   "citations": [c.model_dump() for c in ans.citations] if ans else [],
                   "drafted_citations": sum(d for d, _ in seen), "verified_citations": sum(v for _, v in seen),
                   "refused": bool(ans) and ans.answer == ask.UNGROUNDED_FALLBACK, "failed": ans is None,
                   "generation_errors": len(gen_errors), "calls": usage["calls"],
                   "input_tokens": usage["in"], "output_tokens": usage["out"],
                   "seconds": round(time.monotonic() - t0, 2)}
            _append(ASK_RUNS, row)
            print(f"  ask {arm} q{it['id']:02d} in={usage['in']} out={usage['out']} {row['seconds']}s", flush=True)


def stage_explain(samples: int) -> None:
    from groq import APIStatusError, RateLimitError

    import measure_citation_grounding as mcg
    from config.tickers import SUPPORTED_TICKERS
    from core import explainer_chain as chain
    from core.supabase_client import get_request_client

    rows = get_request_client().table("tickers").select("ticker, latest_quarter").execute().data
    quarters = {r["ticker"]: r["latest_quarter"] for r in rows if r["latest_quarter"]}
    tickers = [t.ticker for t in SUPPORTED_TICKERS if t.ticker in quarters]
    done = _load(EXPLAIN_RUNS, lambda r: (r["arm"], r["ticker"], r["sample"]))
    prompts = {}
    for arm, model in ARMS.items():
        usage = _metered("explain", model)
        for ticker in tickers:
            for s in range(samples):
                if (arm, ticker, s) in done:
                    continue
                if ticker not in prompts:
                    prompts[ticker] = mcg.build_prompt(ticker, quarters[ticker])
                prompt, labelled = prompts[ticker]
                if not labelled:
                    break
                usage.update({"in": 0, "out": 0, "calls": 0})
                t0 = time.monotonic()
                try:
                    try:
                        draft = chain._invoke_structured(prompt)
                    except APIStatusError as exc:
                        if exc.status_code != 413:
                            raise
                        time.sleep(65)  # 413 counts the per-minute window too; one retry once it clears
                        draft = chain._invoke_structured(prompt)
                except RateLimitError as exc:
                    _daily_quota(exc)
                    raise
                except APIStatusError as exc:
                    if exc.status_code != 413:
                        raise
                    # Still too large after a clear minute: the request alone exceeds the free tier's 8k tokens/minute.
                    print(f"  explain {arm} {ticker} skipped: 413 request too large for TPM", flush=True)
                    break
                counts = {"verified": 0, "bad_label": 0, "quote_mismatch": 0}
                for d in draft.citations:
                    counts[mcg.classify(d, labelled)] += 1
                row = {"arm": arm, "ticker": ticker, "sample": s, "model": model, **counts,
                       "cited": len(draft.citations), "calls": usage["calls"],
                       "input_tokens": usage["in"], "output_tokens": usage["out"],
                       "seconds": round(time.monotonic() - t0, 2)}
                _append(EXPLAIN_RUNS, row)
                print(f"  explain {arm} {ticker} s{s} cited={row['cited']} ok={counts['verified']} "
                      f"in={usage['in']} out={usage['out']}", flush=True)


def stage_judge() -> None:
    from groq import Groq, RateLimitError
    from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

    client = Groq()

    @retry(retry=retry_if_exception_type(RateLimitError), wait=wait_exponential(min=5, max=90),
           stop=stop_after_attempt(8), reraise=True)
    def grade(prompt: str) -> dict:
        resp = client.chat.completions.create(
            model=ARMS["120b"], messages=[{"role": "user", "content": prompt}], temperature=0,
            reasoning_effort="low", response_format={"type": "json_object"}, max_completion_tokens=1024)
        return json.loads(resp.choices[0].message.content)

    items = {it["id"]: it for it in json.loads(EVAL_SET.read_text(encoding="utf-8"))}
    judged = _load(ASK_JUDGED, lambda r: (r["arm"], r["id"]))
    for (arm, qid), r in sorted(_load(ASK_RUNS, lambda r: (r["arm"], r["id"])).items(), key=lambda kv: kv[0][::-1]):
        if (arm, qid) in judged:
            continue
        it = items[qid]
        try:
            verdict = grade(JUDGE_PROMPT.format(question=it["question"], reference=it["reference"], answer=r["answer"],
                                                rubric=RUBRIC_ANSWERABLE if it["answerable"] else RUBRIC_OOS))
        except RateLimitError as exc:
            _daily_quota(exc)
            raise
        score = verdict.get("score")
        score = float(score) if score in (0, 0.5, 1, "0", "0.5", "1") else None
        _append(ASK_JUDGED, {"arm": arm, "id": qid, "score": score, "reason": verdict.get("reason", "")})
        print(f"  judge {arm} q{qid:02d} = {score}", flush=True)


def _cost(rows: list, arm: str, prices: dict) -> float:
    pin, pout = prices[arm]
    return sum(r["input_tokens"] * pin + r["output_tokens"] * pout for r in rows) / 1e6


def stage_report() -> None:
    items = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    ans = [it for it in items if it["answerable"]]
    oos = [it for it in items if not it["answerable"]]
    runs = _load(ASK_RUNS, lambda r: (r["arm"], r["id"]))
    groq_judged = _load(ASK_JUDGED, lambda r: (r["arm"], r["id"]))
    claude_judged = _load(ASK_CLAUDE_JUDGED, lambda r: (r["arm"], r["id"]))
    judged = claude_judged or groq_judged
    score = lambda arm, it: (judged.get((arm, it["id"])) or {}).get("score")
    judge = ("Claude, blind to model (answer order randomised per question), rag_vs_cag rubric" if claude_judged
             else "gpt-oss-120b (same family as both arms; any self-preference favours 120b)")
    lines = ["# Model routing eval: gpt-oss-20b vs gpt-oss-120b", "",
             f"ask judge: {judge}. Single run per arm.", "",
             f"## ask (production RAG, {len(ans)} answerable + {len(oos)} out-of-scope, "
             f"{len({it['ticker'] for it in items})} companies)", "",
             "| Arm | Correctness | Abstention (OOS) | Citations verified | Refusals | In tok/q | Out tok/q | p50 latency |",
             "|---|---|---|---|---|---|---|---|"]
    for arm in ARMS:
        rs = [runs[(arm, it["id"])] for it in items if (arm, it["id"]) in runs]
        corr = [s for it in ans if (s := score(arm, it)) is not None]
        abst = [s for it in oos if (s := score(arm, it)) is not None]
        if not rs or not corr:
            lines.append(f"| {arm} | - | - | - | - | - | - | - |")
            continue
        dr, vr = sum(r["drafted_citations"] for r in rs), sum(r["verified_citations"] for r in rs)
        lines.append(f"| {arm} | {np.mean(corr):.3f} (n={len(corr)}) | {sum(abst):.0f}/{len(abst)} | "
                     f"{vr}/{dr} ({vr / max(dr, 1):.0%}) | {sum(r['refused'] for r in rs)}/{len(rs)} | "
                     f"{np.mean([r['input_tokens'] for r in rs]):,.0f} | {np.mean([r['output_tokens'] for r in rs]):,.0f} | "
                     f"{np.median([r['seconds'] for r in rs]):.1f}s |")
    d, lo, hi, n = _paired_ci([score("20b", it) for it in ans], [score("120b", it) for it in ans])
    lines += ["", f"Correctness 20b - 120b: {d:+.3f}, 95% paired bootstrap CI [{lo:+.3f}, {hi:+.3f}], n={n}"
              f" -> {'within CI (no detectable drop)' if lo <= 0 <= hi else 'significant difference'}"]
    both = [k for k in claude_judged if k in groq_judged and claude_judged[k]["score"] is not None
            and groq_judged[k]["score"] is not None]
    if both:
        agree = sum(claude_judged[k]["score"] == groq_judged[k]["score"] for k in both)
        lines.append(f"Judge check: Claude and the gpt-oss-120b judge gave the same score on {agree}/{len(both)} answers "
                     "they both graded.")

    ex = _load(EXPLAIN_RUNS, lambda r: (r["arm"], r["ticker"], r["sample"]))
    lines += ["", "## explain (cited explainer, production verifier)", "",
              "| Arm | Calls | Citations | Failed verification | Calls with 0 verified | In tok/call | Out tok/call | p50 latency |",
              "|---|---|---|---|---|---|---|---|"]
    fail = {}
    for arm in ARMS:
        rs = [r for k, r in ex.items() if k[0] == arm]
        if not rs:
            lines.append(f"| {arm} | - | - | - | - | - | - | - |")
            continue
        cited = sum(r["cited"] for r in rs)
        failed = cited - sum(r["verified"] for r in rs)
        fail[arm] = {(r["ticker"], r["sample"]): (r["cited"] - r["verified"]) / r["cited"] if r["cited"] else 1.0
                     for r in rs}
        lines.append(f"| {arm} | {len(rs)} | {cited} | {failed}/{cited} ({failed / max(cited, 1):.1%}) | "
                     f"{sum(r['verified'] == 0 for r in rs)}/{len(rs)} | {np.mean([r['input_tokens'] for r in rs]):,.0f} | "
                     f"{np.mean([r['output_tokens'] for r in rs]):,.0f} | {np.median([r['seconds'] for r in rs]):.1f}s |")
    if len(fail) == 2:
        keys = sorted(set(fail["20b"]) & set(fail["120b"]))
        d, lo, hi, n = _paired_ci([fail["20b"][k] for k in keys], [fail["120b"][k] for k in keys])
        lines += ["", f"Per-call failure rate 20b - 120b: {d:+.3f}, 95% CI [{lo:+.3f}, {hi:+.3f}], n={n} calls"
                  f" -> {'within CI (no detectable rise)' if lo <= 0 <= hi else 'significant difference'}"]

    lines += ["", "## Token cost per request (real Groq token counts x price)", "",
              "| Task | Price set | 120b $/1k req | 20b $/1k req | Change |", "|---|---|---|---|---|"]
    for task, rows in [("ask", list(runs.values())), ("explain", list(ex.values()))]:
        by = {a: [r for r in rows if r["arm"] == a] for a in ARMS}
        if not all(by.values()):
            continue
        for name, prices in PRICES.items():
            c = {a: _cost(by[a], a, prices) / len(by[a]) * 1000 for a in ARMS}
            lines.append(f"| {task} | {name} | ${c['120b']:.3f} | ${c['20b']:.3f} | {c['20b'] / c['120b'] - 1:+.0%} |")
    lines += ["", "\"Within CI\" at this n means no detectable difference, not proven equivalence."]
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", nargs="?", default="all", choices=["ask", "explain", "judge", "report", "all"])
    ap.add_argument("--samples", type=int, default=1, help="explain calls per ticker per arm")
    args = ap.parse_args()
    try:
        if args.stage in ("ask", "all"):
            stage_ask()
        if args.stage in ("explain", "all"):
            stage_explain(args.samples)
        if args.stage == "judge":  # not in "all": ask grades now come from routing_ask_claude_judged.jsonl
            stage_judge()
        if args.stage in ("report", "all"):
            stage_report()
    except QuotaExhausted as exc:
        print(f"\nSTOPPED: daily quota hit, progress saved. Re-run the same command after reset.\n{exc}")
        sys.exit(2)
