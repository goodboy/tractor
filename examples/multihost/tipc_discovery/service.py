'''
Run a named service using TIPC discovery and separately chosen IPC.

'''
from __future__ import annotations

import argparse
import json
from pathlib import Path

import trio
import tractor
from tractor.discovery import DiscoveryConfig


async def echo(value: str) -> dict[str, str]:
    '''
    Return the value and full service actor identity.

    '''
    actor: tractor.Actor = tractor.current_actor()
    return {
        'value': value,
        'name': actor.name,
        'uuid': actor.aid.uuid,
    }


async def serve(args: argparse.Namespace) -> None:
    '''
    Publish root and child services after binding their listeners.

    TCP endpoints bind the supplied LAN IP, never a remote loopback.
    The UDS service remains discoverable but only locally dialable.

    '''
    bind_addrs: list|None = (
        [(args.host, 0)] if args.proto == 'tcp' else None
    )
    async with tractor.open_nursery(
        name=args.name,
        discovery=DiscoveryConfig(
            backend='tipc',
            service_type=args.service_type,
        ),
        enable_transports=[args.proto],
        tpt_bind_addrs=bind_addrs,
        enable_modules=[
            'examples.multihost.tipc_discovery.service',
        ],
        loglevel='error',
    ) as nursery:
        await nursery.start_actor(
            args.name + '.worker',
            bind_addrs=bind_addrs,
            enable_modules=[
                'examples.multihost.tipc_discovery.service',
            ],
        )
        actor: tractor.Actor = tractor.current_actor()
        ready: str = json.dumps({
            'uid': actor.aid.uid,
            'endpoints': actor.accept_addrs,
        })
        if args.ready:
            Path(args.ready).write_text(ready)
        print(ready, flush=True)
        await trio.sleep_forever()


def parser() -> argparse.ArgumentParser:
    '''
    Expose only deployment choices required by the minimal example.

    '''
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--proto', choices=['tcp', 'uds', 'tipc'],
                     default='tcp')
    cli.add_argument('--host', default='127.0.0.1')
    cli.add_argument('--name', default='service')
    cli.add_argument('--service-type', type=int, default=0x74720001)
    cli.add_argument('--ready')
    return cli


if __name__ == '__main__':
    try:
        trio.run(serve, parser().parse_args())
    except KeyboardInterrupt:
        pass
