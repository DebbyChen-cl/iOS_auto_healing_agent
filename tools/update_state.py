#!/usr/bin/env python3
"""Update state.json with healing results. No AI needed."""

import json
import sys
import os
from datetime import datetime


def update(run_id, healing_results, healing_project, finalize=True):
    state_path = os.path.join(healing_project, 'runs', run_id, 'state.json')

    with open(state_path, 'r', encoding='utf-8') as f:
        state = json.load(f)

    for h in healing_results:
        cid = h['case_id']
        if cid not in state.get('cases', {}):
            continue

        c = state['cases'][cid]
        if h.get('root_cause'):
            c['root_cause'] = {
                'type': h['root_cause'].get('type'),
                'confidence': h['root_cause'].get('confidence'),
                'reason': h['root_cause'].get('reason'),
                'healable': h['root_cause'].get('healable'),
                'l3_eligible': h['root_cause'].get('l3_eligible'),
                'risk_flags': h['root_cause'].get('risk_flags', []),
            }
        if h.get('patch'):
            c['patch'] = {
                'status': 'generated' if h['patch'].get('patch_created') else 'failed',
                'diff_summary': h['patch'].get('diff_summary'),
                'reason': h['patch'].get('reason'),
            }
        if h.get('replay'):
            c['replay'] = {
                'status': h['replay'].get('replay_status'),
                'attempts': h.get('attempts', 0),
            }

        c['final_status'] = h.get('final_status', 'fail')
        c['pr_eligible'] = h.get('healed', False)

    # Summary counts are recomputed from the FULL case ledger (state['cases']),
    # not from this call's `healing_results` alone. Phase 2 now runs once per
    # failing test as it happens (auto_healing.py's heal_case_now), so this
    # function is invoked incrementally many times per run; deriving counts
    # from just the latest batch would make each call clobber the totals from
    # every case healed earlier in the same run.
    finalized_cases = [c for c in state.get('cases', {}).values() if c.get('final_status')]

    healed_cases = [c for c in finalized_cases if c.get('pr_eligible')]
    state['summary']['healed'] = len(healed_cases)

    # Re-run lane: no patch was made, the case was simply run again and passed.
    # It is neither a healing failure nor "not eligible" — it is a transient
    # failure the pipeline cleared on its own.
    retried_pass = [c for c in finalized_cases if c.get('final_status') == 'pass_after_retry']
    state['summary']['pass_after_retry'] = len(retried_pass)

    state['summary']['healing_failed'] = sum(
        1 for c in finalized_cases
        if not c.get('pr_eligible') and c.get('replay', {}).get('attempts', 0) > 0
        and c.get('final_status') != 'pass_after_retry'
    )
    state['summary']['not_eligible'] = sum(
        1 for c in finalized_cases
        if c.get('replay', {}).get('attempts', 0) == 0
        and c.get('final_status') != 'pass_after_retry'
    )

    if finalize:
        state['phase'] = 'done'
        state['ended_at'] = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
    else:
        state['phase'] = 'phase_2'

    with open(state_path, 'w', encoding='utf-8') as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

    print(f'State updated: {len(healed_cases)} healed, {len(finalized_cases)} finalized so far')


if __name__ == '__main__':
    if len(sys.argv) < 3:
        print('Usage: python update_state.py <run_id> <results_json_path> [healing_project] [--in-progress]')
        sys.exit(1)

    rid = sys.argv[1]
    results_path = sys.argv[2]
    remaining = sys.argv[3:]
    in_progress = '--in-progress' in remaining
    remaining = [a for a in remaining if a != '--in-progress']
    project = remaining[0] if remaining else '/Users/rdqe/Desktop/iOS_auto_healing_skills'

    with open(results_path, 'r', encoding='utf-8') as f:
        results = json.load(f)

    update(rid, results, project, finalize=not in_progress)
