#!/usr/bin/env python3
"""Key management for the encrypted BPSK link.

Each node has one private key (keys/node_<addr>.key) that never leaves that
machine, and every node has the same keys/roster.json: address -> PUBLIC key.
The roster holds nothing secret, so it can be copied around freely - what
matters is that the public keys in it are the right ones, which is what the
fingerprints are for.

Setting up two nodes, A (addr 1) and B (addr 2):

    on A:  python3 bpsk_keys.py init --addr 1 --name "Node A"
    on B:  python3 bpsk_keys.py init --addr 2 --name "Bench B"

Each prints an `add` line. Run A's line on B and B's line on A:

    on B:  python3 bpsk_keys.py add --addr 1 --key <A's public key> --name "Node A"
    on A:  python3 bpsk_keys.py add --addr 2 --key <B's public key> --name "Bench B"

Or merge a copied roster instead:  python3 bpsk_keys.py merge other_roster.json

Then read the fingerprints aloud across the bench (`show` on both) - if they
match, nobody substituted a key in transit.

r7, many nodes: every node needs every other node's public key. The easy way
is one shared roster: run `init` on each node, collect the `add` lines (or the
roster.json files) in one place, and copy that keys/roster.json to every other
node as ./roster.json, where `merge roster.json` adds what is missing. The
collecting node itself needs no merge. A node added later is one more `init` on it and one
more `add` (or merge) everywhere else - nothing else changes. The hub only
admits addresses that are in its roster.

Commands:  init | add | remove | merge | show
Options:   --keys DIR   key directory (default: ./keys, as the flowgraph uses)
"""

import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import bpsk_crypto as C                                         # noqa: E402
import bpsk_secure as S                                         # noqa: E402


def _roster(keys):
    path = os.path.join(keys, 'roster.json')
    network, nodes = S.load_roster(path)
    return path, network, nodes


def cmd_init(a):
    os.makedirs(a.keys, exist_ok=True)
    path, network, nodes = _roster(a.keys)
    if a.network:
        network = a.network
    key_path = os.path.join(a.keys, 'node_%d.key' % a.addr)
    if os.path.exists(key_path):
        priv = S.read_private(key_path)
        print('existing key for address %d kept (%s)' % (a.addr, key_path))
    else:
        priv = C.generate_private()
        S.write_private(key_path, priv)
        print('new private key for address %d written to %s (mode 600)'
              % (a.addr, key_path))
    pub = C.x25519_base(priv)
    old = nodes.get(a.addr)
    if old is not None and old['public_key'] != pub:
        print('roster entry for %d replaced (it held a different key)' % a.addr)
    nodes[a.addr] = {'public_key': pub,
                     'name': a.name or (old or {}).get('name', '')}
    S.save_roster(path, network, nodes)
    print('\npublic key   %s\nfingerprint  %s\nnetwork      %s\n'
          % (pub.hex(), S.fingerprint(pub), network))
    print('on every other node, run:\n  python3 bpsk_keys.py add --addr %d '
          '--key %s%s' % (a.addr, pub.hex(),
                          (' --name "%s"' % a.name) if a.name else ''))
    return 0


def cmd_add(a):
    try:
        pub = bytes.fromhex(a.key.strip())
    except ValueError:
        pub = b''
    if len(pub) != 32:
        print('error: --key must be 64 hex characters (a 32-byte X25519 '
              'public key)')
        return 2
    path, network, nodes = _roster(a.keys)
    if a.network:
        network = a.network
    nodes[a.addr] = {'public_key': pub,
                     'name': a.name or nodes.get(a.addr, {}).get('name', '')}
    S.save_roster(path, network, nodes)
    print('address %d added, fingerprint %s' % (a.addr, S.fingerprint(pub)))
    print('confirm that fingerprint with the operator of node %d' % a.addr)
    return 0


def cmd_remove(a):
    path, network, nodes = _roster(a.keys)
    if nodes.pop(a.addr, None) is None:
        print('address %d is not in the roster' % a.addr)
        return 1
    S.save_roster(path, network, nodes)
    print('address %d removed - it can no longer open a session with this '
          'node' % a.addr)
    return 0


def cmd_merge(a):
    path, network, nodes = _roster(a.keys)
    if not os.path.isfile(a.file):
        print('error: %s does not exist (nothing merged). Copy the other '
              'node\'s keys/roster.json here first.' % a.file)
        return 1
    if os.path.exists(path) and os.path.samefile(a.file, path):
        print('error: %s is this node\'s own roster - nothing to merge.'
              % a.file)
        return 1
    other_net, other = S.load_roster(a.file)
    if other_net != network:
        print('warning: %s is for network "%s", this roster is "%s". Keys '
              'are bound to the network name - every node must use the same '
              'one.' % (a.file, other_net, network))
    added = same = conflicts = 0
    for addr, entry in sorted(other.items()):
        cur = nodes.get(addr)
        if cur is None:
            nodes[addr] = entry
            added += 1
            print('address %d added, fingerprint %s'
                  % (addr, S.fingerprint(entry['public_key'])))
        elif cur['public_key'] == entry['public_key']:
            same += 1
        else:
            conflicts += 1
            print('address %d: CONFLICT - keeping the existing key %s, the '
                  'file has %s. Remove it first if the new one is right.'
                  % (addr, S.fingerprint(cur['public_key']),
                     S.fingerprint(entry['public_key'])))
    S.save_roster(path, network, nodes)
    print('%d added, %d already present (same key), %d conflicts - %d '
          'entries in %s' % (added, same, conflicts, len(other), a.file))
    return 1 if conflicts else 0


def cmd_show(a):
    path, network, nodes = _roster(a.keys)
    own = {int(n[5:-4]) for n in os.listdir(a.keys)
           if n.startswith('node_') and n.endswith('.key')} \
        if os.path.isdir(a.keys) else set()
    print('roster %s  (network "%s")\n' % (path, network))
    print('  addr  fingerprint           name')
    for addr, entry in sorted(nodes.items()):
        print('  %4d  %s   %s%s' % (addr, S.fingerprint(entry['public_key']),
                                    entry.get('name') or '-',
                                    '   <- private key here' if addr in own
                                    else ''))
    print('\ncrypto backend: %s' % C.BACKEND)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--keys', default='keys', help='key directory')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init', help='create this node\'s key, add it to the roster')
    p.add_argument('--addr', type=int, required=True)
    p.add_argument('--name', default='')
    p.add_argument('--network', default='')
    p = sub.add_parser('add', help='add another node\'s public key')
    p.add_argument('--addr', type=int, required=True)
    p.add_argument('--key', required=True)
    p.add_argument('--name', default='')
    p.add_argument('--network', default='')
    p = sub.add_parser('remove', help='revoke a node')
    p.add_argument('--addr', type=int, required=True)
    p = sub.add_parser('merge', help='add every node from another roster.json')
    p.add_argument('file')
    sub.add_parser('show', help='list the roster with fingerprints')
    a = ap.parse_args(argv)
    if getattr(a, 'addr', None) is not None and not 0 <= a.addr <= 254:
        ap.error('--addr must be 0..254 (255 is broadcast)')
    try:
        return {'init': cmd_init, 'add': cmd_add, 'remove': cmd_remove,
                'merge': cmd_merge, 'show': cmd_show}[a.cmd](a)
    except S.KeyError_ as exc:
        print('error: %s' % exc)
        return 2


def provision(nodes, network='bpsk-lab'):
    """Create keys for several nodes and give each the full roster.

    nodes: {addr: keys_dir}. For the offline demo and the tests - on real
    hardware each node runs `init` itself so no private key is ever copied.
    """
    pubs = {}
    for addr, keys in nodes.items():
        store = S.KeyStore(keys, addr, create=True)
        pubs[addr] = store.public
    for addr, keys in nodes.items():
        S.save_roster(os.path.join(keys, 'roster.json'), network,
                      {a: {'public_key': p, 'name': 'Node %d' % a}
                       for a, p in pubs.items()})
    return pubs


if __name__ == '__main__':
    sys.exit(main())
