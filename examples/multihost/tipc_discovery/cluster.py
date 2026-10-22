'''
Deploy two isolated TIPC nodes and test discovery over link faults.

Run inside ``unshare -Urn``: every interface and namespace created
here belongs to that disposable user/network namespace. No host
bearer, route, WG interface or persistent namespace name is changed.

'''
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time


class Cluster:
    '''
    Own two anonymous namespaces, their actor processes and evidence.

    '''
    def __init__(self, directory: Path) -> None:
        '''
        Keep all process handles for bounded cleanup on every exit.

        '''
        self.directory = directory
        self.processes: list[subprocess.Popen] = []
        self.files = ExitStack()
        self.sequence: int = 0
        self.nodes: dict[str, int] = {}

    def run(self, *argv: str, node: str|None = None) -> str:
        '''
        Execute a checked command in the selected disposable node.

        '''
        command: list[str] = list(argv)
        if node is not None:
            command = [
                'nsenter', '-t', str(self.nodes[node]), '-n',
                *command,
            ]
        try:
            return subprocess.check_output(
                command,
                text=True,
                stderr=subprocess.STDOUT,
                timeout=10,
            )
        except subprocess.CalledProcessError as error:
            print(error.output, file=sys.stderr, flush=True)
            raise

    def start(self, label: str, argv: list[str]) -> subprocess.Popen:
        '''
        Capture output in a file so a child cannot fill a pipe.

        '''
        output = self.files.enter_context(
            (self.directory / f'{label}.log').open('w'),
        )
        proc: subprocess.Popen = subprocess.Popen(
            argv,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.processes.append(proc)
        return proc

    def wait(self, path: Path, timeout: float = 25) -> None:
        '''
        Wait for an owned readiness/result file within a deadline.

        '''
        deadline: float = time.monotonic() + timeout
        while not path.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(f'no result at {path}')
            time.sleep(.02)

    def configure(self) -> None:
        '''
        Connect two anonymous namespaces using two independent veths.

        '''
        node: str
        for node in ('a', 'b'):
            proc: subprocess.Popen = self.start(
                f'namespace-{node}',
                ['unshare', '-n', 'sleep', '600'],
            )
            # Wait for unshare before using the PID as a namespace.
            outer: int = os.stat('/proc/self/ns/net').st_ino
            deadline: float = time.monotonic() + 5
            pid: int = proc.pid
            namespace: str = f'/proc/{pid}/ns/net'
            while os.stat(namespace).st_ino == outer:
                if time.monotonic() > deadline:
                    raise TimeoutError('namespace did not start')
                time.sleep(.01)
            self.nodes[node] = proc.pid
            self.run('ip', 'link', 'set', 'lo', 'up', node=node)
            self.run(
                'tipc', 'node', 'set', 'netid', '7421', node=node,
            )
            self.run(
                'tipc', 'node', 'set', 'identity',
                '1' if node == 'a' else '2', node=node,
            )
        path: int
        for path in (0, 1):
            self.run(
                'ip', 'link', 'add', f'a{path}',
                'type', 'veth', 'peer', 'name', f'b{path}',
            )
            for node in ('a', 'b'):
                iface: str = f'{node}{path}'
                self.run(
                    'ip', 'link', 'set', iface, 'netns',
                    str(self.nodes[node]),
                )
                host: int = 1 if node == 'a' else 2
                self.run(
                    'ip', 'addr', 'add', f'10.74.{path}.{host}/24',
                    'dev', iface, node=node,
                )
                self.run(
                    'ip', 'link', 'set', iface, 'up', node=node,
                )
                self.bearer(node, path, enable=True)

    def bearer(self, node: str, path: int, enable: bool) -> None:
        '''
        Change only a TIPC bearer, keeping TCP routes operational.

        '''
        args: list[str] = [
            'tipc', 'bearer', 'enable' if enable else 'disable',
            'media', 'udp', 'name', f'path{path}',
        ]
        if enable:
            host: int = 1 if node == 'a' else 2
            peer: int = 2 if node == 'a' else 1
            args += [
                'localip', f'10.74.{path}.{host}',
                'remoteip', f'10.74.{path}.{peer}',
            ]
        self.run(*args, node=node)

    def links(self, count: int) -> None:
        '''
        Require the actual number of live links before probing RPC.

        '''
        deadline: float = time.monotonic() + 20
        while True:
            output: str = self.run('tipc', 'link', 'list', node='b')
            lines: list[str] = [
                line for line in output.splitlines()
                if ': up' in line and 'broadcast' not in line
            ]
            if len(lines) == count:
                return
            if time.monotonic() > deadline:
                raise TimeoutError(
                    f'expected {count} links: {output}',
                )
            time.sleep(.05)

    def actor(
        self,
        node: str,
        label: str,
        module: str,
        *args: str,
    ) -> subprocess.Popen:
        '''
        Start an actor using this checkout in the chosen node.

        '''
        return self.start(label, [
            'nsenter', '-t', str(self.nodes[node]), '-n',
            sys.executable, '-m',
            'examples.multihost.tipc_discovery.' + module,
            *args,
        ])

    def probe(self, operation: str, name: str = 'service') -> dict:
        '''
        Ask the persistent observer for one ordered assertion.

        '''
        seq: int = self.sequence
        command: Path = self.directory / f'{seq}.cmd'
        temp: Path = command.with_suffix('.tmp')
        temp.write_text(json.dumps({'op': operation, 'name': name}))
        temp.replace(command)
        result: Path = self.directory / f'{seq}.json'
        self.wait(result)
        self.sequence += 1
        return json.loads(result.read_text())

    def close(self) -> None:
        '''
        Stop and reap only process groups retained by this run.

        '''
        proc: subprocess.Popen
        for proc in reversed(self.processes):
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
        for proc in reversed(self.processes):
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
        self.files.close()


def exercise(directory: Path, proto: str) -> None:
    '''
    Prove independent trees, failover, partition/rejoin and restart.

    '''
    cluster: Cluster = Cluster(directory)
    try:
        cluster.configure()
        cluster.links(2)
        ready: Path = directory / 'service.ready'
        service: subprocess.Popen = cluster.actor(
            'a', 'service', 'service', '--proto', proto,
            '--host', '10.74.0.1', '--ready', str(ready),
        )
        cluster.wait(ready)
        cluster.actor('b', 'observer', 'probe', str(directory),
                      '--proto', proto)
        cluster.wait(directory / 'observer.ready')
        first: dict = cluster.probe('rpc')
        cluster.probe('rpc', 'service.worker')
        print('PASS cross-node root and child RPC', flush=True)

        for failed_path in (0, 1):
            cluster.bearer('a', failed_path, enable=False)
            cluster.links(1)
            assert cluster.probe('rpc')['uuid'] == first['uuid']
            print(f'PASS surviving bearer {1 - failed_path}',
                  flush=True)
            cluster.bearer('a', failed_path, enable=True)
            cluster.links(2)

        cluster.bearer('a', 0, enable=False)
        cluster.bearer('a', 1, enable=False)
        cluster.links(0)
        cluster.probe('absent')
        cluster.probe('absent', 'service.worker')
        print('PASS partition withdraws root and child', flush=True)
        cluster.bearer('a', 0, enable=True)
        cluster.links(1)
        assert cluster.probe('rpc')['uuid'] == first['uuid']
        print('PASS rejoin rediscovers same actor', flush=True)

        service.kill()
        service.wait(timeout=5)
        cluster.probe('absent')
        ready.unlink()
        cluster.actor('a', 'restart', 'service', '--proto', proto,
                      '--host', '10.74.0.1', '--ready', str(ready))
        cluster.wait(ready)
        assert cluster.probe('rpc')['uuid'] != first['uuid']
        print('PASS process death and fresh incarnation', flush=True)

        local_ready: Path = directory / 'uds.ready'
        cluster.actor('a', 'uds', 'service', '--proto', 'uds',
                      '--name', 'local-only', '--ready',
                      str(local_ready))
        cluster.wait(local_ready)
        cluster.probe('unreachable', 'local-only')
        print('PASS remote UDS visibility without false locality',
              flush=True)
        report: dict = {
            'proto': proto,
            'assertions': 8,
            'result': 'passed',
        }
        (directory / 'result.json').write_text(json.dumps(report))
    finally:
        cluster.close()


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        '--proto', choices=['tcp', 'tipc'], default='tcp',
    )
    cli.add_argument('--output')
    args = cli.parse_args()
    destination: Path = Path(args.output or tempfile.mkdtemp(
        prefix='tractor-tipc-cluster-',
    ))
    destination.mkdir(parents=True, exist_ok=True)
    print(f'Evidence: {destination}', flush=True)
    exercise(destination, args.proto)
