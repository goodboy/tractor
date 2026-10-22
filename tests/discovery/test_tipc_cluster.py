'''
Opt-in deployment proof using real namespaces, TIPC and UDP bearers.

'''
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.skipif(
    os.environ.get('TRACTOR_TIPC_CLUSTER') != '1',
    reason='set TRACTOR_TIPC_CLUSTER=1 for the cluster deployment',
)
@pytest.mark.parametrize('proto', ['tcp', 'tipc'])
def test_two_node_cluster(tmp_path: Path, proto: str) -> None:
    '''
    Independent actor trees must discover across nodes without a
    registrar, survive either bearer loss, withdraw on partition,
    rediscover on rejoin and replace a killed actor's incarnation.

    The example controller observes actual link counts and keeps one
    discovery client alive across all faults. Every process belongs
    to a disposable PID namespace, so watchdog failure cannot leave
    actors or network namespace keepers behind.

    '''
    result: subprocess.CompletedProcess = subprocess.run(
        [
            'unshare', '-Urnpf', '--kill-child', '--mount-proc',
            sys.executable, '-m',
            'examples.multihost.tipc_discovery.cluster',
            '--proto', proto,
            '--output', str(tmp_path),
        ],
        text=True,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report: dict = json.loads((tmp_path / 'result.json').read_text())
    assert report == {
        'proto': proto,
        'assertions': 8,
        'result': 'passed',
    }
