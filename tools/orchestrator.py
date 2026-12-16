#!/usr/bin/env python3
"""
Phase 2 orchestrator.
- One AI session per case (codex or claude, see tools/ai_backend.py): analyze + patch only.
- Orchestrator (this process) runs replay.py directly and drives the
  replay -> re-analyze loop — the AI never executes pytest itself.
- State update + report via Python scripts (no AI)

Backend selection (default: codex / GPT-5.6 Luna, reasoning effort high):
    python3 orchestrator.py <run_id> --backend codex
    python3 orchestrator.py <run_id> --backend claude
    HEALING_AI_BACKEND=claude python3 orchestrator.py <run_id>
"""

import argparse
import json
import os
import subprocess
import sys
import time

from ai_backend import BACKENDS, DEFAULT_BACKEND, make_backend

TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
HEALING_PROJECT = os.environ.get(
    'HEALING_PROJECT', os.path.dirname(TOOLS_DIR)
)
TEST_PROJECT = os.environ.get(
    'TEST_PROJECT',
    os.path.join(os.path.dirname(HEALING_PROJECT), 'rdqe-ios-autotest-phdm-auto-heal'),
)
MAX_ATTEMPTS = 10
REPLAY_TIMEOUT = 5400  # 90 min — some cases run long test flows
AI_TURN_TIMEOUT = 900  # 15 min — one analyze/patch turn, no test execution inside it

# The single instruction source, read identically by the codex and claude
# backends. (.claude/agents/analyze-and-patch.md is a symlink to it, kept for the
# backup workflow/auto_healing.js entry point.)
AGENT_MD = os.path.join(HEALING_PROJECT, 'auto_healing_skills', 'analyze-and-patch', 'SKILL.md')

DECISION_SCHEMA = {
    'type': 'object',
    'required': ['root_cause', 'patch'],
    'properties': {
        'root_cause': {
            'type': 'object',
            'required': ['type', 'confidence', 'reason', 'healable', 'l3_eligible',
                         'retry_eligible'],
            'properties': {
                'type': {'type': 'string'},
                'confidence': {'type': 'number'},
                'reason': {'type': 'string'},
                'evidence_used': {'type': 'array', 'items': {'type': 'string'}},
                'excluded_causes': {'type': 'array', 'items': {'type': 'string'}},
                'healable': {'type': 'boolean'},
                'l3_eligible': {'type': 'boolean'},
                # True only for the Re-run lane: transient transport/crash/service
                # noise that no code change can fix, where running the case again is
                # the remedy. Drives the no-code-change re-run below.
                'retry_eligible': {'type': 'boolean'},
                'blocking_impact': {'type': 'string'},
                'healing_risk': {'type': 'string'},
                'allowed_patch_boundary': {'type': 'string'},
                'risk_flags': {'type': 'array', 'items': {'type': 'string'}},
            },
        },
        'patch': {
            'type': ['object', 'null'],
            'required': ['patch_created'],
            'properties': {
                'patch_created': {'type': 'boolean'},
                'patch_type': {'type': 'string'},
                'changed_files': {
                    'type': 'array',
                    'items': {
                        'type': 'object',
                        'properties': {
                            'file': {'type': 'string'},
                            'change_summary': {'type': 'string'},
                        },
                    },
                },
                'diff_summary': {'type': 'string'},
                'shared_locator_handling': {'type': 'string'},
                # Test files using the same drifted locator, found but deliberately
                # not patched: they were not replayed in this run.
                'impacted_tests': {'type': 'array', 'items': {'type': 'string'}},
                'risk_flags': {'type': 'array', 'items': {'type': 'string'}},
                'reason': {'type': 'string'},
            },
        },
    },
}


def _log(msg):
    ts = time.strftime('%H:%M:%S')
    print(f'[{ts}] {msg}', flush=True)


def _read_agent_instructions():
    with open(AGENT_MD, 'r', encoding='utf-8') as f:
        content = f.read()
    if content.startswith('---'):
        end = content.index('---', 3)
        content = content[end + 3:].strip()
    return content


# ─── Replay: plain Python subprocess, no Bash-tool timeout involved ──────────

def _run_replay(case, context_file=None, not_healed_reason=None):
    cmd = ['python3', os.path.join(TOOLS_DIR, 'replay.py'),
           case.get('test_file', ''), TEST_PROJECT]
    if context_file:
        cmd += ['--context-file', context_file]
    if not_healed_reason:
        cmd += ['--not-healed-reason', not_healed_reason]

    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=REPLAY_TIMEOUT + 60,
        )
    except subprocess.TimeoutExpired:
        return {
            'test_passed': False, 'exit_code': 2, 'replay_status': 'infra_issue',
            'new_error_summary': 'orchestrator-level replay timeout exceeded',
            'stdout': '',
        }

    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {
            'test_passed': False, 'exit_code': 2, 'replay_status': 'infra_issue',
            'new_error_summary': f'replay.py produced no valid JSON: {proc.stdout[-500:]}',
            'stdout': proc.stdout[-2000:],
        }


# ─── One case: analyze -> patch -> replay -> re-analyze loop ──────────────────

def heal_case(case, run_id, backend):
    case_id = case['case_id']
    result_dir = os.path.join(HEALING_PROJECT, 'runs', run_id, 'analysis', case_id)
    os.makedirs(result_dir, exist_ok=True)
    result_path = os.path.join(result_dir, 'result.json')
    context_path = os.path.join(result_dir, 'context.json')

    instructions = _read_agent_instructions()

    def _write_result(root_cause, patch, replay_status, attempts, healed):
        result = {
            'root_cause': root_cause,
            'patch': patch,
            'replay': {'status': replay_status, 'attempts': attempts},
            'healed': healed,
        }
        with open(result_path, 'w', encoding='utf-8') as f:
            json.dump(result, f, indent=2, ensure_ascii=False)
        return result

    def _give_up(root_cause, patch, reason):
        # The Re-run lane: the agent found no test-code defect but identified the
        # failure as transient (WDA/Appium transport error, crash, service-side
        # generation error). Nothing to patch and nothing for a human to fix — the
        # remedy is to run the same test again, unchanged, exactly once. Without
        # this the case ended as `not_healed` and the next scheduled run rediscovered
        # it from scratch.
        if (root_cause or {}).get('retry_eligible'):
            _log(f'  [{case_id}] transient failure — one no-code-change re-run...')
            replay_result = _run_replay(case)
            if replay_result.get('test_passed'):
                return _write_result(root_cause, patch, 'pass_after_retry', 1, False)
            # It failed again: the test already reported its real result into this
            # run, so do not add a second, skipped item for it.
            return _write_result(root_cause, patch,
                                 replay_result.get('replay_status', 'fail'), 1, False)

        replay_result = _run_replay(case, not_healed_reason=reason)
        return _write_result(root_cause, patch, replay_result.get('replay_status', 'not_healed'), 0, False)

    triage = case.get('phase1_triage') or {}
    triage_line = ''
    if triage.get('preliminary_category'):
        triage_line = (f"\nPhase 1 triage: {triage['preliminary_category']}"
                       f"{' — ' + triage['reason'] if triage.get('reason') else ''}")

    initial_prompt = f"""{instructions}

Your task for this case:

Case: {case_id}
Name: {case.get('case_name', '')}
Error: {case.get('error_summary', 'unknown')}
Error type: {case.get('error_type', 'unknown')}
Evidence: {TEST_PROJECT}/{case.get('evidence_path', '')}
Test file: {TEST_PROJECT}/{case.get('test_file', '')}
Test project root: {TEST_PROJECT}{triage_line}

Steps:
1. Read evidence files, classify root cause, determine L3 eligibility.
2. If NOT L3-eligible: do not patch. Return your decision with patch.patch_created=false and patch.reason set.
3. If L3-eligible: generate the smallest patch and edit the source files in the test project directly. Then return your decision with the patch details filled in.

You will NOT run the test yourself — a separate process replays it and will come back to you with the result if it fails. Just return your analysis and patch decision as structured output now."""

    _log(f'  [{case_id}] starting analyze+patch turn...')
    decision = backend.run_turn(initial_prompt, case_id)
    if decision is None:
        return None

    root_cause = decision.get('root_cause')
    patch = decision.get('patch')

    if not root_cause.get('l3_eligible') or not patch or not patch.get('patch_created'):
        reason = (patch or {}).get('reason') or root_cause.get('reason')
        return _give_up(root_cause, patch, reason)

    attempts = 0
    while attempts < MAX_ATTEMPTS:
        attempts += 1
        with open(context_path, 'w', encoding='utf-8') as f:
            json.dump({'root_cause': root_cause, 'patch': patch}, f, ensure_ascii=False)

        _log(f'  [{case_id}] replay attempt {attempts}...')
        replay_result = _run_replay(case, context_file=context_path)

        if replay_result.get('test_passed'):
            return _write_result(root_cause, patch, replay_result.get('replay_status', 'pass_with_healing'),
                                  attempts, True)

        if replay_result.get('exit_code', 0) >= 2:
            return _write_result(root_cause, patch, 'infra_issue', attempts, False)

        if attempts >= MAX_ATTEMPTS:
            break

        reanalyze_prompt = f"""Replay attempt {attempts} failed after your patch. New error from the test run:

{replay_result.get('new_error_summary')}

Test output (tail):
{replay_result.get('stdout', '')[-2000:]}

Re-analyze using this new evidence — you already have full context from before, no need to re-read the evidence files unless the new error suggests something you missed. Generate a DIFFERENT patch than before targeting the actual new failure. Apply it directly to the source files. If you now determine the case is not fixable or not L3-eligible, set patch.patch_created=false with patch.reason and do not edit anything further.

Return your updated decision as structured output."""

        _log(f'  [{case_id}] re-analyzing after failed attempt {attempts}...')
        decision = backend.run_turn(reanalyze_prompt, case_id)
        if decision is None:
            break

        root_cause = decision.get('root_cause')
        patch = decision.get('patch')

        if not root_cause.get('l3_eligible') or not patch or not patch.get('patch_created'):
            reason = (patch or {}).get('reason') or root_cause.get('reason')
            return _give_up(root_cause, patch, reason)

    return _write_result(root_cause, patch, 'fail', attempts, False)


# ─── Commit + push healing changes to a new timestamped branch ──────────────

def _run_git(args, cwd):
    return subprocess.run(['git'] + args, cwd=cwd, capture_output=True, text=True)


def _commit_and_push_healing_changes(run_id, case_ids):
    """After heal completes, if any patches were applied to the test project,
    commit them onto this run's single heal branch and push it.

    One branch per RUN, not per case: the caller now invokes the orchestrator
    once per freshly-deferred case as it fails (see auto_healing.py's
    heal_case_now), so this runs once per healed case instead of once at the
    very end — but every one of those calls must land on the SAME branch
    '{base_branch}_{run_id}', not mint a fresh one each time. The base branch
    is recorded into a marker file the first time this run commits anything,
    because by the second call HEAD is already on the heal branch — there is
    nothing left to derive the original branch name from.

    Opt-out: the calling test project can export AUTO_HEALING_CREATE_BRANCH=0
    (see iosRecorder_v2/pytest/config.py) to keep patches uncommitted — this
    stages the whole working tree, not just the patched files."""
    if os.environ.get('AUTO_HEALING_CREATE_BRANCH', '1').strip().lower() in ('0', 'false', 'no', 'off'):
        _log('  [git] AUTO_HEALING_CREATE_BRANCH is off — leaving patches uncommitted')
        return

    status = _run_git(['status', '--porcelain'], TEST_PROJECT)
    if status.returncode != 0:
        _log(f'  [git] status check failed: {status.stderr.strip()}')
        return
    if not status.stdout.strip():
        _log('  [git] no changes to commit, skipping')
        return

    current_branch = _run_git(['rev-parse', '--abbrev-ref', 'HEAD'], TEST_PROJECT).stdout.strip()
    if not current_branch or current_branch == 'HEAD':
        _log('  [git] could not determine current branch, skipping commit')
        return

    base_branch_marker = os.path.join(HEALING_PROJECT, 'runs', run_id, '.base_branch')
    if os.path.exists(base_branch_marker):
        with open(base_branch_marker, 'r', encoding='utf-8') as f:
            base_branch = f.read().strip()
    else:
        base_branch = current_branch
        with open(base_branch_marker, 'w', encoding='utf-8') as f:
            f.write(base_branch)

    heal_branch = f'{base_branch}_{run_id}'

    if current_branch != heal_branch:
        branch_exists = _run_git(['rev-parse', '--verify', heal_branch], TEST_PROJECT).returncode == 0
        checkout = _run_git(
            ['checkout', heal_branch] if branch_exists else ['checkout', '-b', heal_branch],
            TEST_PROJECT,
        )
        if checkout.returncode != 0:
            _log(f'  [git] checkout {heal_branch} failed: {checkout.stderr.strip()}')
            return

    steps = [
        (['add', '-A'], 'stage changes'),
        (['commit', '-m', f'Auto-heal: {", ".join(case_ids) or run_id} (run {run_id})'], 'commit'),
        (['push', '-u', 'origin', heal_branch], 'push'),
    ]
    for args, desc in steps:
        result = _run_git(args, TEST_PROJECT)
        if result.returncode != 0:
            _log(f'  [git] {desc} failed: {result.stderr.strip()}')
            return

    _log(f'  [git] committed and pushed changes to {heal_branch}')


# ─── Main ───────────────────────────────────────────────────────────────────

def main(run_id, deferred_cases, backend_name=None, model=None, reasoning_effort=None, finalize=True):
    backend_name = backend_name or DEFAULT_BACKEND
    _log(f'Phase 2 start: {len(deferred_cases)} deferred cases (AI backend: {backend_name})')

    healing_results = []

    for case in deferred_cases:
        case_id = case['case_id']
        _log(f'── Case: {case_id} ──')

        # A fresh backend per case == a fresh conversation per case.
        try:
            backend = make_backend(backend_name, cwd=TEST_PROJECT, schema=DECISION_SCHEMA,
                                   log=_log, timeout=AI_TURN_TIMEOUT,
                                   model=model, reasoning_effort=reasoning_effort)
        except (RuntimeError, ValueError) as e:
            _log(f'  [{case_id}] AI backend unavailable: {e}')
            healing_results.append({
                'case_id': case_id,
                'root_cause': None, 'patch': None, 'replay': None,
                'healed': False, 'attempts': 0, 'final_status': 'fail',
            })
            continue

        _log(f'  [{case_id}] using {backend.describe()}')
        try:
            result = heal_case(case, run_id, backend)
        finally:
            backend.cleanup()

        if result:
            healing_results.append({
                'case_id': case_id,
                'root_cause': result.get('root_cause'),
                'patch': result.get('patch'),
                'replay': result.get('replay'),
                'healed': result.get('healed', False),
                'attempts': result.get('replay', {}).get('attempts', 0) if result.get('replay') else 0,
                'final_status': 'pass_with_healing' if result.get('healed') else (
                    result.get('replay', {}).get('status', 'healing_failed') if result.get('replay') else
                    ('manual_review_required' if result.get('root_cause') else 'fail')
                ),
            })
        else:
            healing_results.append({
                'case_id': case_id,
                'root_cause': None, 'patch': None, 'replay': None,
                'healed': False, 'attempts': 0, 'final_status': 'fail',
            })

    # ── Finalize (Python, no AI) ──
    _log('── Finalize ──')

    # Phase 2 now runs once per failing test as it happens (auto_healing.py's
    # heal_case_now), so this file is written many times per test run instead
    # of once — merge onto whatever is already there instead of overwriting,
    # so it still reflects every case healed so far, not just this call's.
    results_path = os.path.join(HEALING_PROJECT, 'runs', run_id, 'healing_results.json')
    merged_results = {}
    if os.path.exists(results_path):
        with open(results_path, 'r', encoding='utf-8') as f:
            for h in json.load(f):
                merged_results[h['case_id']] = h
    for h in healing_results:
        merged_results[h['case_id']] = h
    merged_results = list(merged_results.values())
    with open(results_path, 'w', encoding='utf-8') as f:
        json.dump(merged_results, f, indent=2, ensure_ascii=False)

    subprocess.run(
        ['python3', os.path.join(TOOLS_DIR, 'update_state.py'),
         run_id, results_path, HEALING_PROJECT]
        + ([] if finalize else ['--in-progress']),
    )
    subprocess.run(
        ['python3', os.path.join(TOOLS_DIR, 'generate_report.py'),
         run_id, HEALING_PROJECT],
    )

    healed_count = sum(1 for h in healing_results if h['healed'])
    _log(f'Done: {healed_count}/{len(deferred_cases)} healed')

    _commit_and_push_healing_changes(run_id, [h['case_id'] for h in healing_results])

    return healing_results


def _parse_args(argv):
    parser = argparse.ArgumentParser(
        prog='orchestrator.py',
        description='Auto-healing Phase 2: analyze, patch and replay deferred cases.',
    )
    parser.add_argument('run_id')
    parser.add_argument('cases_json_path', nargs='?',
                        help='deferred cases JSON; defaults to reading state.json')
    parser.add_argument('--backend', choices=BACKENDS, default=DEFAULT_BACKEND,
                        help=f'AI CLI used for analyze+patch (default: {DEFAULT_BACKEND})')
    parser.add_argument('--model', default=None,
                        help='override the backend model id')
    parser.add_argument('--reasoning-effort', default=None,
                        help='codex only: model_reasoning_effort (default: high)')
    parser.add_argument('--in-progress', action='store_true',
                        help='mid-run call for one freshly-deferred case; leave '
                             'state.json open for the cases still to come in this run')
    return parser.parse_args(argv)


if __name__ == '__main__':
    args = _parse_args(sys.argv[1:])
    rid = args.run_id

    if args.cases_json_path:
        with open(args.cases_json_path, 'r', encoding='utf-8') as f:
            cases = json.load(f)
    else:
        state_path = os.path.join(HEALING_PROJECT, 'runs', rid, 'state.json')
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        cases = []
        for cid, c in state.get('cases', {}).items():
            if c.get('scheduling', {}).get('action') == 'deferred':
                cases.append({
                    'case_id': cid,
                    'case_name': c.get('case_name'),
                    'error_summary': c.get('error_summary'),
                    'error_type': c.get('error_type'),
                    'evidence_path': c.get('evidence_path'),
                    'test_file': c.get('test_file'),
                    'phase1_triage': {
                        'preliminary_category': (c.get('scheduling') or {}).get('preliminary_category'),
                        'reason': (c.get('scheduling') or {}).get('reason'),
                    },
                })

    main(rid, cases, backend_name=args.backend, model=args.model,
         reasoning_effort=args.reasoning_effort, finalize=not args.in_progress)
