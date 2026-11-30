#!/usr/bin/env python3
"""Small, stdlib-only actors for the Linux network-namespace topology (handoff_linux.md 11.1).

scripts/test-native-linux.py starts each of them inside a namespace with `ip netns exec`:

  dns          the on-link 'router' resolver: answers every A query with --answer and appends one line per
               query to --log, so the driver can count lookups that left through the physical interface
  echo-server  a TCP line-echo service standing in for sshd / a hosted service on the 'server'
  echo-client  an established, SSH-like session from a remote address: one line every --interval seconds,
               each must come back within --timeout; runs until --stop-file exists, then writes --report
  echo-once    one fresh inbound connection (connect, one line, echo) - prints a JSON verdict
  get          one HTTP GET, printing the body (the driver reads token-gated counters with it)

They are test tools: never part of a package.
"""
import argparse
import json
import socket
import struct
import sys
import threading
import time
import urllib.request


def dns(args):
    answer = socket.inet_aton(args.answer)
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind((args.listen, 53))
    while True:
        data, peer = server.recvfrom(1500)
        if len(data) < 12:
            continue
        with open(args.log, 'a', encoding='utf-8') as log:
            log.write('%f %s\n' % (time.time(), peer[0]))
        qd = struct.unpack('>H', data[4:6])[0]
        i = 12
        for _ in range(qd):
            while i < len(data) and data[i] != 0:
                i += 1 + data[i]
            i += 5
        question = data[12:i]
        header = data[:2] + b'\x81\x80' + struct.pack('>HHHH', qd, 1, 0, 0)
        record = b'\xc0\x0c' + struct.pack('>HHIH', 1, 1, 30, 4) + answer
        server.sendto(header + question + record, peer)


def _echo(conn):
    with conn:
        while True:
            data = conn.recv(4096)
            if not data:
                return
            conn.sendall(data)


def echo_server(args):
    host, port = args.listen.rsplit(':', 1)
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, int(port)))
    server.listen(64)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=_echo, args=(conn,), daemon=True).start()


def _connect(bind, target, timeout):
    host, port = target.rsplit(':', 1)
    conn = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    if bind:
        conn.bind((bind, 0))
    conn.connect((host, int(port)))
    return conn


def _round_trip(conn, line):
    conn.sendall(line)
    got = b''
    while len(got) < len(line):
        part = conn.recv(len(line) - len(got))
        if not part:
            raise ConnectionError('closed by the server')
        got += part
    if got != line:
        raise ConnectionError('echo mismatch')


def echo_client(args):
    result = {'sent': 0, 'echoed': 0, 'first_failure_after_seconds': None, 'error': None}
    began = time.time()
    try:
        conn = _connect(args.bind, args.connect, args.timeout)
    except OSError as error:
        result['error'] = 'connect: %s' % error
        conn = None
    if conn:
        with conn:
            deadline = began + args.max_seconds
            while time.time() < deadline:
                try:
                    with open(args.stop_file, 'rb'):
                        break
                except OSError:
                    pass
                result['sent'] += 1
                try:
                    _round_trip(conn, b'ping %d\n' % result['sent'])
                    result['echoed'] += 1
                except OSError as error:
                    result['first_failure_after_seconds'] = round(time.time() - began, 2)
                    result['error'] = str(error) or error.__class__.__name__
                    break
                time.sleep(args.interval)
    result['seconds'] = round(time.time() - began, 2)
    result['survived'] = result['error'] is None and result['sent'] > 0
    with open(args.report, 'w', encoding='utf-8') as out:
        json.dump(result, out)


def echo_once(args):
    began = time.time()
    try:
        with _connect(args.bind, args.connect, args.timeout) as conn:
            _round_trip(conn, b'hello\n')
        print(json.dumps({'ok': True, 'seconds': round(time.time() - began, 3)}))
    except OSError as error:
        print(json.dumps({'ok': False, 'seconds': round(time.time() - began, 3), 'error': str(error) or error.__class__.__name__}))


def get(args):
    with urllib.request.urlopen(args.url, timeout=10) as response:  # noqa: S310 - a loopback test counter
        sys.stdout.write(response.read().decode())


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('dns')
    p.add_argument('--listen', required=True)
    p.add_argument('--answer', required=True)
    p.add_argument('--log', required=True)
    p = sub.add_parser('echo-server')
    p.add_argument('--listen', required=True)
    for name in ('echo-client', 'echo-once'):
        p = sub.add_parser(name)
        p.add_argument('--bind', default='')
        p.add_argument('--connect', required=True)
        p.add_argument('--timeout', type=float, default=3.0)
        if name == 'echo-client':
            p.add_argument('--interval', type=float, default=0.3)
            p.add_argument('--max-seconds', type=float, default=300)
            p.add_argument('--stop-file', required=True)
            p.add_argument('--report', required=True)
    p = sub.add_parser('get')
    p.add_argument('url')
    args = parser.parse_args()
    {'dns': dns, 'echo-server': echo_server, 'echo-client': echo_client, 'echo-once': echo_once, 'get': get}[args.command](args)


if __name__ == '__main__':
    main()
