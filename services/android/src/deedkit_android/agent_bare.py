"""Ordinary Codex on serial-specific adb, retaining the service's lifecycle and native sandbox."""

import asyncio
import hashlib
import json
import os
from pathlib import Path
import time

from . import agent_diagnostics, engines
from .agent_run import AgentRun, MINUTE_S, MAX_NOTES
from .config import Refused

MODEL = 'gpt-6.1-terra'
PERSISTENT_MODEL, PERSISTENT_TIER = 'gpt-6.1-sol', 'ultrafast'


def admission(call, config):
    if call.engine not in (None, 'codex'):
        raise Refused('bare_mode_codex_only', 422)
    if call.secrets:
        raise Refused('secrets_not_supported', 422)
    if call.save_as or call.param_names:
        raise Refused('save_as_not_supported', 422)
    engine = config.engines.get('codex')
    if engine is None:
        return None
    tier = call.service_tier or engine.service_tier
    if not config.agent.persistent and tier is not None:
        raise Refused('service_tier_requires_persistent_bare', 422)
    if config.agent.persistent and engine.version != '0.166.0':
        raise Refused('native_version_unsupported')
    return engine.model_copy(update={'model': call.model or engine.model or (PERSISTENT_MODEL if config.agent.persistent else MODEL),
                                     'reasoning_effort': call.effort or engine.reasoning_effort,
                                     'service_tier': tier or PERSISTENT_TIER if config.agent.persistent else None})


class BareRun(AgentRun):
    def __init__(self, *args):
        super().__init__(*args)
        self.command_starts, self.model_ms = {}, 0.0
        self.skills_updated, self.learning_error = [], None
        self.skills = Path(self.config.codex_home) / 'skills'
        self.skills_before = {}
        self.stderr, self.stderr_reader, self.commands_started = bytearray(), None, 0

    def prompt(self, *, current_orders=None):
        host = self.agents.read_config()
        request = self.request
        # Use the validated request, not executor substitutions: those stringify bools/ints.
        # Lease/auth tokens and secret declarations have no place in model input.
        body = {name: getattr(request, name) for name in (
            'goal', 'owner_instruction', 'params', 'apps', 'outputs')}
        if current_orders:
            body['current_orders'] = current_orders
        prompt = (f'Android phone on this host: {host.adb} -s {host.devices[self.device]}.\n'
                  "You are the owner's agent that does orders and tasks on this phone.\n")
        if request.relay_messages:
            prompt += ('Prepare the order. Use a native question for missing details and for confirmation '
                       'of the basket and total before payment. Your chat updates are forwarded automatically.\n')
        return prompt + 'Caller input (nonsecret JSON):\n' + json.dumps(body, ensure_ascii=False) + '\n'

    def skill_files(self):
        """Change metadata only. Codex authors and discovers ordinary skills itself."""
        result = {}
        for path in self.skills.rglob('*'):
            try:
                if path.is_file() and not path.is_symlink():
                    with path.open('rb') as stream:
                        result[str(path.relative_to(self.skills))] = hashlib.file_digest(stream, 'sha256').hexdigest()
            except OSError:
                continue
        return result

    async def spawn(self):
        prompt = self.prompt()
        host = self.agents.read_config()
        self.skills.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.dir / '.agents').mkdir(mode=0o700)
        (self.dir / '.agents' / 'skills').symlink_to(self.skills, target_is_directory=True)
        self.skills_before = self.skill_files()
        command = [self.config.binary, 'exec', '--json', '--ephemeral', '--skip-git-repo-check',
                   '--sandbox', 'workspace-write', '-C', str(self.dir), '-m', self.config.model,
                   '--add-dir', str(self.skills),
                   '-c', 'model_reasoning_effort=' + json.dumps(self.config.reasoning_effort),
                   '-c', 'sandbox_workspace_write.network_access=true', '-c', 'approval_policy=never',
                   '-o', str(self.dir / 'final.txt'), '-']
        env = engines.environment('codex', self.config, self.dir)
        env['PATH'] = str(Path(host.adb).parent) + os.pathsep + env['PATH']
        env['ANDROID_SERIAL'] = host.devices[self.device]
        for name in ('TMPDIR', 'LANG'):
            if name in os.environ:
                env[name] = os.environ[name]
        process = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, cwd=self.dir, start_new_session=True,
            limit=4 * 1024 * 1024)
        self.process = process
        self.stderr_reader = asyncio.create_task(self.read_stderr())
        if self.state != 'running':
            await engines.kill_group(process)
            raise OSError('run_already_stopped')
        (self.dir / 'marker.json').write_text(json.dumps({'pid': process.pid, 'token': self.dir.name}))
        (self.dir / 'marker.json').chmod(0o600)
        self.process = process  # cancellation can now kill it, including during stdin drain
        process.stdin.write(prompt.encode())
        try:
            await process.stdin.drain()
            process.stdin.close()
        except (OSError, ConnectionError):
            pass
        return process

    async def read_stderr(self):
        while chunk := await self.process.stderr.read(4096):
            self.stderr.extend(chunk)
            del self.stderr[:-16384]  # memory only; no raw diagnostic log or phone dump

    async def supervise(self):
        heartbeat, reader = asyncio.create_task(self.keep_lease()), None
        try:
            async with asyncio.timeout(self.request.max_minutes * MINUTE_S):
                await self.spawn()
                self.engine_started = time.monotonic()
                reader = asyncio.create_task(self.read_stream())
                await self.process.wait()
                await reader  # consume all command completions and token usage before finalizing
                await self.stderr_reader
                if self.state == 'running':
                    error = None
                    try:
                        path = self.dir / 'final.txt'
                        if path.stat().st_size > 65536:
                            raise ValueError('result_too_large')
                        text = path.read_text()
                        if not text.strip():
                            raise ValueError('no_final_message')
                        if self.process.returncode == 0:
                            self.finished = {'summary': text, 'data': {}}
                    except (OSError, ValueError):
                        error = 'invalid_or_missing_result'
                    await self.end('succeeded' if self.finished else 'failed', exit_code=self.process.returncode,
                                   **({'error': error} if error else {}))
        except TimeoutError:
            await self.end('timed_out')
        except (OSError, ValueError):
            await self.end('failed', error='engine_start_failed')
        finally:
            heartbeat.cancel()
            if reader and not reader.done():
                reader.cancel()
            if self.stderr_reader and not self.stderr_reader.done():
                self.stderr_reader.cancel()
            await asyncio.gather(heartbeat, *([reader] if reader else []),
                                 *([self.stderr_reader] if self.stderr_reader else []), return_exceptions=True)

    async def read_stream(self):
        async for line in self.process.stdout:
            try:
                event = json.loads(line)
                item = event.get('item') or {}
                if item.get('type') == 'command_execution':
                    key = item.get('id', '')
                    if event.get('type') == 'item.started':
                        self.commands_started += 1
                        self.command_starts[key] = time.monotonic()
                        if len(self.actions) + len(self.command_starts) > self.request.max_actions:
                            await self.end('action_cap')
                            return
                    elif event.get('type') == 'item.completed':
                        start = self.command_starts.pop(key, time.monotonic())
                        elapsed = round((time.monotonic() - start) * 1000, 2)
                        self.device_ms += elapsed
                        entry = {'tool': 'command', 'command': str(item.get('command', ''))[:300],
                                 'exit_code': item.get('exit_code'), 'elapsed_ms': elapsed}
                        self.actions.append(entry)
                        await self.event('action', **{**entry, 'command': entry['command'][:120]})
            except (ValueError, AttributeError, TypeError):
                continue
            note = self.stream.feed(line)
            if note and self.notes < MAX_NOTES:
                self.notes += 1
                await self.event('note', text=note)

    async def final(self, state, extra):
        finished = self.finished or {}
        if self.stderr_reader and not self.stderr_reader.done():
            try:
                await asyncio.wait_for(self.stderr_reader, 1)
            except (TimeoutError, asyncio.CancelledError):
                pass
        if state == 'succeeded':
            self.skills_updated = sorted(name for name, digest in self.skill_files().items()
                                         if self.skills_before.get(name) != digest)
        screenshot = None
        try:
            async with asyncio.timeout(10):
                shot = await self.agents.devices.capture_image(self.owner, self.device, 'file', None)
                screenshot = shot.get('image_file')
        except (Refused, OSError, TimeoutError):
            pass
        data = {key: value for key, value in finished.get('data', {}).items() if value is not None}
        total = round((time.monotonic() - self.started) * 1000, 2)
        usages = [self.stream.final] if self.stream.final else list(self.stream.messages.values())
        observed = any(type(usage.get(key)) is int for usage in usages if isinstance(usage, dict)
                       for keys in engines.TOKEN_KEYS.values() for key in keys)
        return {'summary': finished.get('summary', ''), 'data': data,
                'missing_outputs': [key for key in self.request.outputs if key not in data],
                'screenshots': [screenshot] if screenshot else [], 'final_screenshot': screenshot or 'unavailable',
                'action_log': self.actions, 'finished': self.finished is not None,
                'timings': {'engine_ms': self.engine_ms, 'total_ms': total, 'device_ms': self.device_ms,
                            'commands': len(self.actions), 'commands_started': self.commands_started,
                            'model_ms': max(0, self.engine_ms - self.device_ms)},
                'tokens': self.stream.tokens(), 'token_usage_observed': observed,
                'engine': 'codex', 'model': self.config.model,
                'effort': self.config.reasoning_effort, 'mode': 'bare', 'prompt_version': 2,
                'skills_updated': self.skills_updated, 'learning_error': self.learning_error,
                'engine_errors': agent_diagnostics.receipt(self.stream.errors, bytes(self.stderr),
                    [self.request.goal, self.request.owner_instruction, *self.params.values()]), **extra}
