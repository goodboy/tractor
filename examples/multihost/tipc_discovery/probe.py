'''
Persistent observer controlled by the isolated deployment runner.

The file protocol belongs to the test controller; service discovery
itself uses kernel events. Keeping one observer alive across failures
makes stale membership and rejoin behavior observable.

'''
from __future__ import annotations

import argparse
import json
from pathlib import Path

import trio
import tractor
from tractor.discovery import (
    DiscoveryConfig,
    NoReachableEndpoint,
    open_discovery,
)
from tractor.discovery._backend import select_endpoints
from examples.multihost.tipc_discovery.service import echo


async def main(args: argparse.Namespace) -> None:
    '''
    Execute ordered probes in one actor and discovery subscription.

    '''
    directory: Path = Path(args.directory)
    async with tractor.open_root_actor(
        name='observer',
        discovery=DiscoveryConfig(backend='tipc'),
        enable_transports=[args.proto],
        loglevel='error',
    ):
        async with open_discovery() as discovery:
            (directory / 'observer.ready').touch()
            sequence: int = 0
            while True:
                command_path: Path = directory / f'{sequence}.cmd'
                while not command_path.exists():
                    await trio.sleep(.02)
                command: dict = json.loads(command_path.read_text())
                name: str = command.get('name', 'service')
                with trio.fail_after(20):
                    if command['op'] == 'absent':
                        async for snapshot in discovery.watch():
                            if not snapshot.find(name):
                                break
                        result: dict = {'absent': name}
                    else:
                        records = await discovery.wait_for(name)
                        if command['op'] == 'unreachable':
                            try:
                                select_endpoints(records[0], ['uds'])
                            except NoReachableEndpoint:
                                result = {'unreachable': name}
                            else:
                                raise AssertionError(
                                    'remote UDS endpoint selected',
                                )
                        else:
                            async with tractor.find_actor(
                                name,
                                raise_on_none=True,
                            ) as portal:
                                result = await portal.run(
                                    echo,
                                    value=str(sequence),
                                )
                    output: Path = directory / f'{sequence}.json'
                    temporary: Path = output.with_suffix('.tmp')
                    temporary.write_text(json.dumps(result))
                    temporary.replace(output)
                sequence += 1


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('directory')
    cli.add_argument('--proto', default='tcp')
    trio.run(main, cli.parse_args())
