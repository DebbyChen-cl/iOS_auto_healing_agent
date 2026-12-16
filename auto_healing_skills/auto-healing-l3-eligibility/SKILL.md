---
name: auto-healing-l3-eligibility
description: "Use when: deciding PHD iOS Auto-Healing L3 eligibility, blocking impact, healing risk, immediate healing eligibility, low-risk locator/page object/wait/micro-flow repair boundary, or no-healing/manual decision."
argument-hint: "Failure type, root cause, evidence completeness, blocking impact, healing risk, and candidate patch boundary."
user-invocable: true
---

# Auto-Healing L3 Eligibility Gate

Source SPEC: `Self-healing/SPEC/auto_healing_gate_io_spec/l3_healing_eligibility_spec.md`

## Purpose

Decide whether AI may automatically patch, replay, and create a PR for this failure. L3 never means auto-merge.

## Required Inputs

- Failure type and root cause.
- Evidence completeness.
- Blocking impact.
- Healing risk.
- Baseline when needed.
- Proposed patch boundary.

## Procedure

1. Reject product bug, assertion logic change, major workflow change, and evidence-insufficient cases.
2. Determine blocking impact: high, medium, or low.
3. Determine healing risk: low, medium, or high.
4. Apply the L3 matrix.
5. Allow immediate healing only for high blocking impact + low healing risk + sufficient budget.
6. Define exactly what patch types are allowed.

## Two-Phase Wait Failures

A failing `assert actions.wait_until_not_show(by, value, appear_timeout=A,
disappear_timeout=D)` has two very different root causes, and the assertion
message names both, so it cannot distinguish them. Resolve it from
`error_evidence.duration` before you rate healing risk:

| Condition | Phase that failed | Healing risk | L3 |
|---|---|---|---|
| `duration` < `D` | Appear — the indicator was not findable within `A`, so the completion budget never started | Low — `readiness_wait_drift` | Eligible |
| `duration` >= `D` | Disappear — the indicator was seen and outlasted the full completion budget | High — the work genuinely did not finish | Not eligible |

Raising `A` on an appear-phase failure is a **state-based wait repair**, not a
timeout bypass. It lengthens how long the test is willing to observe; it does
not shorten what the test demands. `D` and the assertion stay untouched, so a
generation that really fails still fails the test. Rejecting it as "would risk
hiding a real product/service failure" is wrong — the opposite is true: a test
that gives up 5s after tapping Generate never observed the generation at all,
so it produces no quality signal to protect.

Do not treat an in-progress indicator (`Processing...`, spinner, `In progress`)
in the post-failure snapshot as evidence of an incomplete job. Evidence is
captured after the exception propagates, so the indicator is routinely present
precisely because it appeared *after* the test stopped looking.

## Re-run Lane

Rejecting a patch is not the same as rejecting the case. Before returning
`L3 eligible: false`, ask whether re-running the case unchanged would have passed.
When the failure is an Appium/WebDriverAgent transport error, an app crash, or a
service-side failure the screen itself reports (a generated result in a terminal
`Error` state, a server/quota dialog), the answer is usually yes: report
`Retry eligible: true` and let the pipeline re-run it once with no code change,
instead of ending it as `not_healed`.

A transport timeout must never be "repaired" with gesture-parameter changes
(`velocity`, offsets, `max_attempts`) — those values would be invented, and the test
was not at fault.

## Missed Navigation With an Already-Semantic Tap

A `tap_by_locator` that leaves the app on the pre-navigation screen is a low healing-risk,
L3-eligible repair, not an evidence gap. The allowed boundary is a bounded (≤3) re-tap
guarded by an `is_element_present` check on the destination locator the next step already
uses, plus a bounded `verify_visible` on that locator. Restrict it to idempotent
navigation; never to purchase, generate, export, share, upload or delete.

## Forbidden

- Do not allow assertion, expected value, golden image, comparison rule, or test intent changes.
- Do not allow fixed sleep as healing.
- Do not allow skipping failed steps.
- Do not reject a two-phase wait failure as `server_busy` / `generation_fail` without
  the duration check above.
- Do not run the duration check against `disappear_timeout` when an earlier long wait
  ran in the same test — `duration` covers the whole test body, not the failing wait.
- Do not return `L3 eligible: false` with no lane. Say whether the case is retry
  eligible or genuinely needs a human.

## Completion Output

Return:

```text
Gate: l3_healing_eligibility
L3 eligible: <true/false>
Immediate L3 eligible: <true/false>
Retry eligible: <true/false>
Blocking impact: <high/medium/low>
Healing risk: <low/medium/high>
Allowed patch boundary: <summary>
Next gate: <patch_generation/final_reconciliation>
```