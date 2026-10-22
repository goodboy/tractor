'''
Discover a service on another host without knowing its IPC address.

'''
from __future__ import annotations

import argparse
import json

import trio
import tractor
from tractor.discovery import DiscoveryConfig

from examples.multihost.tipc_discovery.service import echo


async def main(args: argparse.Namespace) -> None:
    '''
    Await discovery, call the named service, and print its identity.

    '''
    async with tractor.open_root_actor(
        name='client',
        discovery=DiscoveryConfig(
            backend='tipc',
            service_type=args.service_type,
        ),
        enable_transports=[args.proto],
        loglevel='error',
    ):
        with trio.fail_after(args.timeout):
            async with tractor.wait_for_actor(args.name) as portal:
                result: dict[str, str] = await portal.run(
                    echo, value='cross-host RPC',
                )
                print(json.dumps(result), flush=True)


def parser() -> argparse.ArgumentParser:
    '''
    Select service name and IPC separately from discovery.

    '''
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--proto', choices=['tcp', 'uds', 'tipc'],
                     default='tcp')
    cli.add_argument('--name', default='service')
    cli.add_argument('--timeout', type=float, default=15)
    cli.add_argument('--service-type', type=int, default=0x74720001)
    return cli


if __name__ == '__main__':
    trio.run(main, parser().parse_args())
