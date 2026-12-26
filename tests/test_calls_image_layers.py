"""A changing parent snapshot duplicates the entire calls environment on the release disk."""
import re
from pathlib import Path

from scripts import production


# reads: services/calls/Dockerfile
# spec: ANYM-137, ANYM-215
def test_calls_places_the_locked_environment_directly_on_the_pinned_base():
    text = (Path(__file__).resolve().parents[1] / 'services/calls/Dockerfile').read_text()
    stages = production.dockerfile_stages(text)
    chain = production.stage_chain(stages, '')
    deps = [stage for stage in chain if 'uv.lock' in stage['copies']]
    assert len(deps) == 1 and deps[0] != stages[-1]
    assert set(deps[0]['copies']) == {'pyproject.toml', 'uv.lock'}
    base = stages[-1]['base']
    assert base and base == deps[0]['base']

    lines = list(production.dockerfile_lines(text))
    start = lines.index(f"FROM {base} AS {deps[0]['name']}")
    assert re.fullmatch(rf'FROM python:\S+@sha256:[a-f0-9]{{64}} AS {base}', lines[start - 1])
    final = lines.index(f'FROM {base}')
    # Normalize directories and links as well as regular files. Preserve the interpreter target.
    sync, = [line for line in lines[start:final] if line.startswith('RUN uv sync ')]
    assert '--frozen' in sync and '--no-dev' in sync
    assert re.search(r'find /export/app -exec touch -h -d @\d+ \{\} \+', sync)
    assert lines[final + 1] == f"COPY --from={deps[0]['name']} /export/ /"
    packages, = [line.split() for line in lines[final + 2:] if 'apt-get update' in line]
    assert {'libglib2.0-0', 'libsndfile1', 'libopus0', 'libstdc++6', 'libgomp1', 'ca-certificates'} <= set(packages)
    # Browser audio uses PyAV; the Telegram adapter supplies PCM, never a file or URL.
    assert 'ffmpeg' not in packages
