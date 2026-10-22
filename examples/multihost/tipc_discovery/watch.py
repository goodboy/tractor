'''
Watch actor names, full identities and endpoints without actor IPC.

'''
import trio
from tractor.discovery import DiscoveryConfig, open_discovery


async def main() -> None:
    '''
    Print observed snapshots, including continuity resets.

    '''
    async with open_discovery(
        DiscoveryConfig(backend='tipc'),
    ) as discovery:
        async for snapshot in discovery.watch():
            print(snapshot, flush=True)


if __name__ == '__main__':
    trio.run(main)
