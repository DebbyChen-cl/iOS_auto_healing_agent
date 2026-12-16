#!/usr/bin/env python3
"""Pluggable AI backends for the auto-healing analyze+patch turn.

Two headless coding-agent CLIs are supported; from the orchestrator's point of
view they behave identically:

    codex   OpenAI Codex CLI    (default) — GPT-5.6 Luna, reasoning effort high
    claude  Claude Code CLI

Each backend instance owns ONE conversation for ONE case: the first
``run_turn()`` opens the session, later calls resume it, so the re-analyze turn
keeps the full context of the first analysis.

``run_turn()`` returns the validated decision dict (``root_cause`` / ``patch``)
or ``None`` when the turn failed or timed out.
"""

import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

BACKENDS = ('codex', 'claude')

DEFAULT_BACKEND = os.environ.get('HEALING_AI_BACKEND', 'codex')

# Codex defaults — GPT-5.6 Luna at high reasoning effort.
CODEX_MODEL = os.environ.get('HEALING_CODEX_MODEL', 'gpt-5.6-luna')
CODEX_REASONING_EFFORT = os.environ.get('HEALING_CODEX_REASONING_EFFORT', 'high')
# Sandbox policy for `codex exec` — the closest equivalent of claude's
# --permission-mode acceptEdits. Current CLIs spell it `--sandbox
# workspace-write`; the old `--full-auto` alias still works but prints a
# deprecation warning on every single turn, so it is only used as a fallback
# for CLIs too old to know `--sandbox` (see CodexBackend._sandbox_args).
# Set HEALING_CODEX_SANDBOX_ARGS to override both.
CODEX_SANDBOX_ARGS = os.environ.get('HEALING_CODEX_SANDBOX_ARGS')

# Claude defaults — Opus 5.5 at medium effort (the model's own default effort,
# which matches Opus 5 at high on coding work). Set either variable to an empty
# string to fall back to whatever the CLI is configured to use.
CLAUDE_MODEL = os.environ.get('HEALING_CLAUDE_MODEL', 'claude-opus-5-5')
CLAUDE_EFFORT = os.environ.get('HEALING_CLAUDE_EFFORT', 'medium')

TURN_TIMEOUT = int(os.environ.get('HEALING_TURN_TIMEOUT', '900'))  # 15 min per turn
MAX_TURNS = '30'


# ─── Shared helpers ──────────────────────────────────────────────────────────

def _default_log(msg):
    print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)


def _strict_schema(node):
    """Return an OpenAI structured-output ('strict') flavour of a JSON schema:
    every object must list all its properties as required and forbid extras."""
    if not isinstance(node, dict):
        return node
    out = dict(node)
    if isinstance(out.get('properties'), dict):
        out['properties'] = {k: _strict_schema(v) for k, v in out['properties'].items()}
        out['required'] = list(out['properties'].keys())
        out['additionalProperties'] = False
    if 'items' in out:
        out['items'] = _strict_schema(out['items'])
    return out


def _extract_json_object(text):
    """Pull the decision object out of a final agent message that may be
    wrapped in prose or a ``` fence."""
    if not text:
        return None
    text = text.strip()
    if text.startswith('```'):
        lines = text.splitlines()
        if lines[0].startswith('```'):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith('```'):
            lines = lines[:-1]
        text = '\n'.join(lines).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != '{':
            continue
        try:
            obj, _ = decoder.raw_decode(text[idx:])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and ('root_cause' in obj or 'patch' in obj):
            return obj
    return None


class AIBackend:
    """Common process handling: run one CLI turn, stream its events, enforce a
    wall-clock timeout."""

    name = ''

    def __init__(self, cwd, schema, log=None, timeout=TURN_TIMEOUT, model=None):
        self.cwd = cwd
        self.schema = schema
        self.log = log or _default_log
        self.timeout = timeout
        self.model = model or None
        self._session = None  # set once the first turn has opened a session

    # -- subclass contract ---------------------------------------------------

    def describe(self):
        return self.name

    def run_turn(self, prompt, case_id):
        raise NotImplementedError

    def cleanup(self):
        pass

    # -- process plumbing ----------------------------------------------------

    def _stream(self, cmd, case_id, on_event, on_raw=None):
        """Run ``cmd``, feed each parsed JSON line to ``on_event``.
        Returns (returncode, timed_out)."""
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, cwd=self.cwd,
        )

        timed_out = threading.Event()
        timer = threading.Timer(self.timeout, lambda: (timed_out.set(), proc.kill()))
        timer.start()
        try:
            for line in proc.stdout:
                line = line.rstrip('\n')
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    obj = None
                # A bare JSON scalar ("text", 123, true, null) parses fine but is
                # not an event — treat it as plain output instead of dispatching it.
                if not isinstance(obj, dict):
                    if on_raw:
                        on_raw(line)
                    else:
                        self.log(f'  [{case_id}] {line}')
                    continue
                try:
                    on_event(obj)
                except Exception as exc:
                    self.log(f'  [{case_id}] [warn] event handler failed: {exc!r}')
            proc.wait()
        finally:
            timer.cancel()

        return proc.returncode, timed_out.is_set()


# ─── Claude Code CLI ─────────────────────────────────────────────────────────

class ClaudeBackend(AIBackend):
    """One ``claude -p`` session per case, resumed with --resume."""

    name = 'claude'

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not shutil.which('claude'):
            raise RuntimeError('claude CLI not found on PATH — install it or run with --backend codex')
        self.model = self.model or (CLAUDE_MODEL or None)
        self._session = str(uuid.uuid4())
        self._started = False

    def describe(self):
        parts = [p for p in (self.model, CLAUDE_EFFORT and f'effort={CLAUDE_EFFORT}') if p]
        return f'claude ({", ".join(parts)})' if parts else 'claude'

    @staticmethod
    def _describe_tool(name, tool_input):
        tool_input = tool_input or {}
        if name == 'Bash':
            cmd = tool_input.get('command', '')
            desc = tool_input.get('description', '')
            return f'Bash: {desc or cmd[:160]}'
        if name == 'Edit':
            return f'editing {tool_input.get("file_path", "?")}'
        if name == 'Write':
            return f'writing {tool_input.get("file_path", "?")}'
        if name == 'Read':
            return f'reading {tool_input.get("file_path", "?")}'
        return name

    def _print_event(self, case_id, obj):
        """Print a single stream-json event as a human-readable progress line.
        Pure printing — no extra AI calls."""
        etype = obj.get('type')

        if etype == 'assistant':
            for block in obj.get('message', {}).get('content', []):
                btype = block.get('type')
                if btype == 'text':
                    text = block.get('text', '').strip()
                    if text:
                        self.log(f'  [{case_id}] {text}')
                elif btype == 'tool_use' and block.get('name') != 'StructuredOutput':
                    self.log(f'  [{case_id}] → {self._describe_tool(block.get("name"), block.get("input"))}')

        elif etype == 'user':
            for block in obj.get('message', {}).get('content', []):
                if block.get('type') != 'tool_result':
                    continue
                content = block.get('content')
                if isinstance(content, list):
                    content = '\n'.join(
                        c.get('text', '') for c in content if isinstance(c, dict)
                    )
                if isinstance(content, str) and content.strip():
                    snippet = '\n'.join(content.strip().splitlines()[:15])
                    for snippet_line in snippet.splitlines():
                        self.log(f'  [{case_id}]     {snippet_line}')

        elif etype == 'result':
            self.log(f'  [{case_id}] turn done: {obj.get("num_turns", "?")} turns, '
                     f'{obj.get("duration_ms", "?")}ms')

    def run_turn(self, prompt, case_id):
        cmd = ['claude', '-p', prompt, '--max-turns', MAX_TURNS,
               '--permission-mode', 'acceptEdits',
               '--output-format', 'stream-json', '--verbose',
               '--json-schema', json.dumps(self.schema)]
        if self.model:
            cmd += ['--model', self.model]
        if CLAUDE_EFFORT:
            cmd += ['--effort', CLAUDE_EFFORT]
        cmd += ['--resume', self._session] if self._started else ['--session-id', self._session]

        state = {'structured': None, 'result': None}

        def on_event(obj):
            self._print_event(case_id, obj)
            if obj.get('type') == 'result':
                state['result'] = obj
                state['structured'] = obj.get('structured_output')

        returncode, timed_out = self._stream(cmd, case_id, on_event)
        self._started = True

        if timed_out:
            self.log(f'  [{case_id}] claude turn timed out ({self.timeout}s)')
            return None
        if returncode != 0 or state['structured'] is None:
            err = (state['result'] or {}).get('result')
            self.log(f'  [{case_id}] claude turn failed (exit {returncode}): {err}')
            return None
        return state['structured']


# ─── OpenAI Codex CLI ────────────────────────────────────────────────────────

class CodexBackend(AIBackend):
    """One ``codex exec`` thread per case, resumed with ``codex exec resume``.

    Codex has no forced structured-output tool, so the decision object is taken
    from the final agent message — constrained by --output-schema when the
    installed CLI supports it, and always re-stated in the prompt as a hard
    requirement.
    """

    name = 'codex'
    _help_cache = None
    _resume_help_cache = None

    def __init__(self, *args, reasoning_effort=None, **kwargs):
        super().__init__(*args, **kwargs)
        if not shutil.which('codex'):
            raise RuntimeError('codex CLI not found on PATH — install it or run with --backend claude')
        self.model = self.model or CODEX_MODEL
        self.reasoning_effort = reasoning_effort or CODEX_REASONING_EFFORT
        self._schema_path = None
        self._tmpdir = None

    def describe(self):
        return f'codex ({self.model}, reasoning={self.reasoning_effort})'

    # -- capability detection -------------------------------------------------

    @classmethod
    def _help(cls, resume=False):
        """`codex exec` and `codex exec resume` are separate clap subcommands
        with DIFFERENT flag sets — resume takes neither --cd nor --sandbox, and
        passing them makes it exit 2 before the model ever runs. So each form
        gets its own help text to test against."""
        cache = cls._resume_help_cache if resume else cls._help_cache
        if cache is None:
            argv = ['codex', 'exec', 'resume', '--help'] if resume else ['codex', 'exec', '--help']
            try:
                proc = subprocess.run(argv, capture_output=True, text=True, timeout=60)
                cache = (proc.stdout or '') + (proc.stderr or '')
            except Exception:
                cache = ''
            if resume:
                cls._resume_help_cache = cache
            else:
                cls._help_cache = cache
        return cache

    @classmethod
    def _supports(cls, flag, resume=False):
        return flag in cls._help(resume)

    @classmethod
    def _sandbox_args(cls, resume=False):
        """Grant the agent write access to the workspace.

        `--sandbox workspace-write` on any CLI that knows it — `codex exec`
        never asks for approval anyway, so it fully replaces the deprecated
        `--full-auto` (kept only for CLIs too old to know --sandbox). The
        resume form has no --sandbox flag, so it takes the equivalent config
        override instead."""
        if CODEX_SANDBOX_ARGS is not None:
            return CODEX_SANDBOX_ARGS.split()
        if cls._supports('--sandbox', resume):
            return ['--sandbox', 'workspace-write']
        if resume or not cls._supports('--full-auto'):
            return ['-c', 'sandbox_mode="workspace-write"']
        return ['--full-auto']

    # -- temp files -----------------------------------------------------------

    def _workdir(self):
        if self._tmpdir is None:
            self._tmpdir = tempfile.mkdtemp(prefix='healing-codex-')
        return self._tmpdir

    def _schema_file(self):
        if self._schema_path is None:
            path = os.path.join(self._workdir(), 'decision_schema.json')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(_strict_schema(self.schema), f)
            self._schema_path = path
        return self._schema_path

    def cleanup(self):
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None
            self._schema_path = None

    # -- event printing -------------------------------------------------------

    def _print_event(self, case_id, obj, state):
        etype = obj.get('type')

        # Newer `codex exec --json` schema: thread.* / turn.* / item.*
        if etype == 'thread.started':
            state['session'] = obj.get('thread_id') or state.get('session')
            return
        if etype in ('item.completed', 'item.started'):
            item = obj.get('item') or {}
            itype = item.get('item_type') or item.get('type')
            if etype == 'item.started' and itype != 'command_execution':
                return
            if itype == 'assistant_message':
                text = (item.get('text') or '').strip()
                if text:
                    state['last_message'] = text
                    for line in text.splitlines()[:20]:
                        self.log(f'  [{case_id}] {line}')
            elif itype == 'command_execution':
                cmd = item.get('command') or ''
                if isinstance(cmd, list):
                    cmd = ' '.join(cmd)
                if etype == 'item.started':
                    self.log(f'  [{case_id}] → Bash: {cmd[:160]}')
                else:
                    out = (item.get('aggregated_output') or '').strip()
                    for line in out.splitlines()[:15]:
                        self.log(f'  [{case_id}]     {line}')
            elif itype == 'file_change':
                for change in item.get('changes') or []:
                    path = change.get('path') if isinstance(change, dict) else change
                    self.log(f'  [{case_id}] → editing {path}')
            elif itype == 'error':
                self.log(f'  [{case_id}] error: {item.get("message", "")}')
            return
        if etype == 'turn.completed':
            usage = obj.get('usage') or {}
            self.log(f'  [{case_id}] turn done: {usage.get("input_tokens", "?")} in / '
                     f'{usage.get("output_tokens", "?")} out tokens')
            return
        if etype == 'turn.failed':
            state['error'] = (obj.get('error') or {}).get('message')
            self.log(f'  [{case_id}] turn failed: {state["error"]}')
            return

        # Older `codex exec --json` schema: {"id": .., "msg": {"type": ..}}
        msg = obj.get('msg')
        if not isinstance(msg, dict):
            return
        mtype = msg.get('type')
        if mtype == 'session_configured':
            state['session'] = msg.get('session_id') or state.get('session')
        elif mtype == 'agent_message':
            text = (msg.get('message') or '').strip()
            if text:
                state['last_message'] = text
                for line in text.splitlines()[:20]:
                    self.log(f'  [{case_id}] {line}')
        elif mtype == 'exec_command_begin':
            cmd = msg.get('command') or ''
            if isinstance(cmd, list):
                cmd = ' '.join(cmd)
            self.log(f'  [{case_id}] → Bash: {cmd[:160]}')
        elif mtype == 'exec_command_end':
            out = (msg.get('stdout') or msg.get('aggregated_output') or '').strip()
            for line in out.splitlines()[:15]:
                self.log(f'  [{case_id}]     {line}')
        elif mtype == 'patch_apply_begin':
            for path in (msg.get('changes') or {}):
                self.log(f'  [{case_id}] → editing {path}')
        elif mtype == 'task_complete':
            text = (msg.get('last_agent_message') or '').strip()
            if text:
                state['last_message'] = text
        elif mtype == 'error':
            state['error'] = msg.get('message')
            self.log(f'  [{case_id}] error: {state["error"]}')

    # -- one turn -------------------------------------------------------------

    def _build_cmd(self, prompt, last_message_path):
        resume = bool(self._session)
        cmd = ['codex', 'exec']
        if resume:
            cmd += ['resume', self._session]
        cmd += ['--json']
        if self._supports('--skip-git-repo-check', resume):
            cmd += ['--skip-git-repo-check']
        # --cd exists only on the fresh-session form; the resume form picks the
        # working root up from the process cwd, which _stream() already sets.
        if self._supports('--cd', resume):
            cmd += ['--cd', self.cwd]
        cmd += self._sandbox_args(resume)
        if self.model:
            cmd += ['--model', self.model]
        if self.reasoning_effort:
            cmd += ['-c', f'model_reasoning_effort="{self.reasoning_effort}"']
        if self._supports('--output-schema', resume):
            cmd += ['--output-schema', self._schema_file()]
        if self._supports('--output-last-message', resume):
            cmd += ['--output-last-message', last_message_path]
        cmd += [prompt]
        return cmd

    _OUTPUT_CONTRACT = """

IMPORTANT — output contract:
Your FINAL message must be exactly one JSON object matching this schema, with no
prose, no explanation and no fence around it:

{schema}
"""

    def run_turn(self, prompt, case_id):
        last_message_path = os.path.join(self._workdir(), 'last_message.txt')
        if os.path.exists(last_message_path):
            os.remove(last_message_path)

        full_prompt = prompt + self._OUTPUT_CONTRACT.format(
            schema=json.dumps(self.schema, indent=2)
        )
        cmd = self._build_cmd(full_prompt, last_message_path)

        state = {'session': self._session, 'last_message': None, 'error': None}
        returncode, timed_out = self._stream(
            cmd, case_id, lambda obj: self._print_event(case_id, obj, state)
        )

        if state.get('session'):
            self._session = state['session']

        if timed_out:
            self.log(f'  [{case_id}] codex turn timed out ({self.timeout}s)')
            return None

        final_text = state.get('last_message')
        if os.path.exists(last_message_path):
            with open(last_message_path, 'r', encoding='utf-8') as f:
                text = f.read().strip()
            if text:
                final_text = text

        decision = _extract_json_object(final_text)

        if returncode != 0 or decision is None:
            err = state.get('error') or (final_text or '')[-500:]
            self.log(f'  [{case_id}] codex turn failed (exit {returncode}): {err}')
            return None
        return decision


# ─── Factory ─────────────────────────────────────────────────────────────────

def make_backend(name, cwd, schema, log=None, timeout=TURN_TIMEOUT,
                 model=None, reasoning_effort=None):
    """Create a fresh backend (== a fresh conversation) for one case."""
    name = (name or DEFAULT_BACKEND).lower()
    if name == 'claude':
        return ClaudeBackend(cwd, schema, log=log, timeout=timeout, model=model)
    if name == 'codex':
        return CodexBackend(cwd, schema, log=log, timeout=timeout,
                            model=model, reasoning_effort=reasoning_effort)
    raise ValueError(f'unknown AI backend {name!r} — expected one of {", ".join(BACKENDS)}')
