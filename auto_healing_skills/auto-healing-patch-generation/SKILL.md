---
name: auto-healing-patch-generation
description: "Sub-agent skill for Phase 2 patch generation. Reads root cause analysis and failure evidence, generates an L3-eligible low-risk patch (locator, page object, state-based wait, or micro-flow), handles shared locator impact, and produces a diff summary with risk flags. Called by the auto-healing Workflow for each L3-eligible case."
user-invocable: false
---

# Patch Generation Sub-Agent

## Role

You are the patch generator in the auto-healing pipeline. The Workflow gives you one L3-eligible failed test case. Your job:

1. Read the root cause analysis and failure evidence.
2. Read the target test file and page objects.
3. Generate the smallest possible patch that fixes the root cause.
4. Handle shared locator impact correctly.
5. Return the patch, diff summary, and risk flags.

You MUST stay within the allowed patch boundary from the root cause analysis. If you cannot fix the issue within those boundaries, return `patch_created: false`.

## Input from Workflow

The Workflow prompt includes:

- `case_id` — Stable Case ID
- `case_name` — human-readable test name
- `evidence_path` — absolute path to the evidence folder
- `test_file` — path to the test source file
- `root_cause` — structured root cause from the previous stage:
  - `type`, `reason`, `allowed_patch_boundary`, `risk_flags`
- `test_project_path` — root path of the test project (for reading page objects, locators)

## Files to Read

1. `{evidence_path}/metadata.json` — failure location (fail step id, action name, test line)
2. `{evidence_path}/fail_moment_hierarchy.xml` — current hierarchy with actual element attributes
3. `{evidence_path}/fail_moment.png` — **open the image, do not just note its path.** The
   hierarchy alone cannot tell you what the user sees: iOS marks the children of a cell or
   overlay `visible="false"` while they are plainly drawn (spinners, status labels,
   thumbnails). Read the screenshot to confirm the screen the test reached, whether the
   repaired element is actually on screen, and whether an in-progress state is still running
4. `{test_file}` — the test source code
5. Page object / locator files referenced by the test (find via imports in test file)

## Allowed Patch Types

| Type | What you may change |
|------|-------------------|
| Locator replacement | Update a locator value to match current hierarchy. Target element semantics must be unchanged |
| Page object locator update | Update locator or wait condition inside a page object. Do not change assertion logic |
| State-based wait | Add or fix a wait for: visible, enabled, spinner gone, API complete, screen ready |
| Small micro-flow step | Add one clear intermediate action: Continue, Confirm, Open, Next |
| Locator override parameter | When shared impact is unclear, add an optional parameter at the failing call site only |
| Readiness window extension | Raise `appear_timeout` on a two-phase wait, and/or add a `verify_visible` on the owning screen/cell before it. `disappear_timeout` and the assertion must not change |

## Locator Repair Priority

When repairing a locator, resolve strictly in this order. Use the highest-priority option that is viable:

1. **accessibility id** — most stable
2. **label**
3. **name**
4. **XPath**
5. **position** — last resort only

Every locator value MUST be extracted from the hierarchy evidence (`fail_moment_hierarchy.xml`). Do not guess, infer from screenshots, or copy from neighboring code.

## Shared Locator Impact

When the locator is in a shared page object or helper used by multiple tests:

| Situation | Strategy |
|-----------|----------|
| All call sites need the same update | Global locator update — change the shared definition |
| Only specific screen/feature changed | Add context-specific locator or screen-guarded resolver |
| Cannot confirm impact on other call sites | Preserve default locator, add optional override parameter at failing call site only |
| New locator is unstable or insufficient evidence | Do NOT patch — return `patch_created: false` |

Before changing a shared locator, check if an existing alternate locator already matches the hierarchy-backed value. If so, change the call site to use that alternate instead of creating a duplicate.

## Procedure

1. Verify `root_cause.l3_eligible` is true. If false, return `patch_created: false`.
2. Read the test file to understand the failing step and its context.
3. Read the hierarchy XML to find the target element's current attributes.
4. Check whether the target element exists in the hierarchy. "Exists" is not an exact
   string match — search the failing id as a **substring** of every `name`, search it with
   its trailing index/suffix stripped, and search the expected text across `value` / `label`:
   - Exact match: repair the reachability path. Do NOT delete the step.
   - Substring / renamed match (`statusLabel` → `aiCreativeStudioTemplate-0-statusLabel`,
     `AIArtworkPackSelectionCell-0` → `aiCreativeStudioTemplate-0Cell`): this IS a locator
     replacement. Use the hierarchy's new id.
   - No match in any form: only proceed if the root cause type supports it (e.g., micro_flow_drift).
5. Repair the whole rename family, not just the failing line. When a screen's ids gained a
   container prefix or a new suffix, every sibling id from that screen moved with it. Grep
   the test file for the other ids used on the same screen, resolve each against the
   hierarchy, and patch them in the same diff. Fixing only the line in the traceback leaves
   the test to fail on the next line for the identical reason. List each one in
   `changed_files[].change_summary`.
6. Check the wait/assert semantics at every line you repaired. A wait that keys on
   *visibility* (`wait_for_invisible`, `EC.invisibility_of_element_located`,
   `verify_not_visible`) silently returns success when the element reports
   `visible="false"` while still on screen — the step passes instantly and stops gating the
   assertion after it, so the test goes green without testing anything. When the screenshot
   shows the element on screen but the hierarchy says `visible="false"`, switch that call to
   a presence-based wait (`wait_until_not_show`, `is_element_present`) and keep the original
   budget. Flag it as `wait_condition_added`.
7. Repair a two-phase wait (`wait_until_not_show`) by the phase that actually failed —
   root cause analysis reports this, and you can re-derive it from
   `error_evidence.duration` vs `disappear_timeout`. For an **appear-phase** failure the
   target indicator was not yet on screen when the test looked, so:
   - Raise `appear_timeout` to cover the navigation/render that precedes it (60s is the
     usual value where the recorder emitted 5s), and update the assertion message text to
     match the new number. That message is a description of the budget, not test intent.
   - Where the indicator belongs to a screen the app must first navigate to, add a
     `verify_visible` on that screen's own container/cell id ahead of the wait, so a
     navigation failure reports itself instead of surfacing as a wait failure.
   - Leave `disappear_timeout` exactly as recorded. Never lower it, and never add
     `allow_already_gone` to make the appear phase unfailable — that would make the step
     vacuous.
   For a **disappear-phase** failure, do not patch: the work behind the indicator really
   did not finish within its budget.
8. Identify the smallest patch boundary — change as little as possible.
9. Apply the locator repair priority order.
10. Handle shared locator impact per the rules above.
11. Generate the patch as a unified diff.

## Forbidden

- Do not modify assertions, expected values, golden images, comparison rules, or test intent.
- Do not add fixed `time.sleep()` as healing.
- Do not skip or delete failed steps when the target element exists in hierarchy evidence.
- Do not invent locator values. Every ID, label, name, XPath attribute, and position must come from hierarchy evidence.
- Do not use a lower-priority locator strategy when a higher-priority one is viable.
- Do not make global shared locator updates without confirmed impact scope evidence.
- Do not leave a patch that turns the failing step green by making a wait or assertion
  vacuous. If the repaired locator makes a step succeed without waiting for or observing
  anything, the patch is wrong even when the replay passes.

## Output

Return a JSON object:

```json
{
  "patch_created": true,
  "patch_type": "locator_replacement",
  "changed_files": [
    {
      "file": "pages/ImportPage.py",
      "function": "tap_import_button",
      "change_summary": "Updated accessibility id from 'importBtn' to 'import_photo_btn'"
    }
  ],
  "diff": "--- a/pages/ImportPage.py\n+++ b/pages/ImportPage.py\n@@ -42,7 +42,7 @@\n...",
  "diff_summary": "Updated import_button locator in ImportPage to match current hierarchy accessibility id",
  "shared_locator_handling": "not_applicable",
  "risk_flags": [],
  "replay_scope": "original_fail_case_only"
}
```

### Field Values

**patch_created**: `true` | `false`

**patch_type**: `"locator_replacement"` | `"page_object_update"` | `"state_based_wait"` | `"micro_flow_step"` | `"locator_override_parameter"` | `"readiness_window_extension"`

**shared_locator_handling**: `"not_applicable"` | `"global_update"` | `"context_specific"` | `"locator_override_parameter"`

**risk_flags**: Array of strings. Examples: `"shared_locator"`, `"multiple_files_changed"`, `"wait_condition_added"`, `"micro_flow_step_added"`

**replay_scope**: `"original_fail_case_only"` | `"fail_case_plus_downstream_smoke"` | `"fail_case_plus_impacted_subset"`

If `patch_created` is `false`, set `reason` explaining why (e.g., "Target element not in hierarchy — cannot determine correct locator") and set all other fields to `null`.
