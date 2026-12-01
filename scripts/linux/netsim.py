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
  post         one HTTP POST of a JSON body (--data -: read from standard input, so a body that carries a test password
               never appears in a process's arguments), printing the answer (the backend world's control calls, round 4)
  upload       POSTs --bytes bytes to a URL (the traffic sink's /up) and prints a JSON verdict (round 4)
  http         a tiny web server: /whoami answers the caller's address, /generate_204 answers 204, anything
               else 200 "ok"; every request's peer is appended to --log (the cloud metadata service, the
               "public" web site, a server's own web service, a container's published service)
  udp-echo     echoes every datagram back to its sender (a public UDP service; on the server, bound to the
               wildcard address like a DNS or game server whose replies have no source until routed)
  udp-once     one datagram to --connect, prints a JSON verdict
  http-once    one GET of --url from --bind, prints a JSON verdict
  http-poll    GETs --url every --interval seconds until --stop-file exists and writes --report (a remote user
               of the server's web service while the tunnel comes and goes)

Addresses may be IPv4 or IPv6 ("[2001:db8::2]:8080" or "2001:db8::2:8080" for --listen/--connect).
They are test tools: never part of a package.
"""
import argparse
import http.client
import http.server
import json
import socket
import socketserver
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


def _split(address):
    """host:port or [v6]:port -> (host, port, family)."""
    if address.startswith('['):
        host, port = address[1:].split(']:', 1)
    else:
        host, port = address.rsplit(':', 1)
    family = socket.AF_INET6 if ':' in host else socket.AF_INET
    return host, int(port), family


def dns(args):
    answer = socket.inet_aton(args.answer)
    server = socket.socket(socket.AF_INET6 if ':' in args.listen else socket.AF_INET, socket.SOCK_DGRAM)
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
    host, port, family = _split(args.listen)
    server = socket.socket(family, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((host, port))
    server.listen(64)
    while True:
        conn, _ = server.accept()
        threading.Thread(target=_echo, args=(conn,), daemon=True).start()


def _connect(bind, target, timeout):
    host, port, family = _split(target)
    conn = socket.socket(family, socket.SOCK_STREAM)
    conn.settimeout(timeout)
    if bind:
        conn.bind((bind, 0))
    conn.connect((host, port))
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
    with urllib.request.urlopen(args.url, timeout=args.timeout) as response:  # noqa: S310 - a loopback test counter
        sys.stdout.write(response.read().decode())


def post(args):
    data = sys.stdin.read() if args.data == '-' else args.data
    request = urllib.request.Request(args.url, data=data.encode(), method='POST', headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:  # noqa: S310 - a loopback test world
            body = response.read().decode()
            sys.stdout.write(body if body.strip() else '{}')
    except urllib.error.HTTPError as error:
        sys.stdout.write(json.dumps({'http_error': error.code, 'body': error.read().decode(errors='replace')[:300]}))


def upload(args):
    """POST exactly --bytes bytes (streamed in 64 KiB blocks) and report what was sent."""
    began = time.time()
    block = bytes(range(256)) * 256

    def body():
        left = args.bytes
        while left > 0:
            part = block[:min(len(block), left)]
            left -= len(part)
            yield part
    request = urllib.request.Request(args.url, data=body(), method='POST', headers={'Content-Length': str(args.bytes), 'Content-Type': 'application/octet-stream'})
    try:
        with urllib.request.urlopen(request, timeout=args.timeout) as response:  # noqa: S310 - a controlled test target
            answer = json.loads(response.read().decode() or '{}')
        print(json.dumps({'ok': answer.get('received') == args.bytes, 'bytes': args.bytes, 'received': answer.get('received'),
                          'seconds': round(time.time() - began, 3)}))
    except Exception as error:  # noqa: BLE001 - the verdict is the output
        print(json.dumps({'ok': False, 'error': str(error)[:300], 'seconds': round(time.time() - began, 3)}))


def download(args):
    """GET a URL to the end and report the body size (traffic through the tunnel for the daemon suite)."""
    began = time.time()
    try:
        total = 0
        with urllib.request.urlopen(args.url, timeout=args.timeout) as response:  # noqa: S310 - a controlled test target
            while True:
                chunk = response.read(1 << 16)
                if not chunk:
                    break
                total += len(chunk)
        print(json.dumps({'ok': True, 'bytes': total, 'seconds': round(time.time() - began, 3)}))
    except Exception as error:  # noqa: BLE001 - the verdict is the output
        print(json.dumps({'ok': False, 'error': str(error)[:300], 'seconds': round(time.time() - began, 3)}))


def http_serve(args):
    host, port, family = _split(args.listen)
    log = args.log

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            peer = self.client_address[0]
            if log:
                with open(log, 'a', encoding='utf-8') as out:
                    out.write('%f %s %s\n' % (time.time(), peer, self.path))
            if self.path.startswith('/generate_204'):
                self.send_response(204)
                self.end_headers()
                return
            body = (peer + '\n').encode() if self.path.startswith('/whoami') or self.path.startswith('/latest') else b'ok\n'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        address_family = family
        daemon_threads = True
        allow_reuse_address = True

    Server((host, port), Handler).serve_forever()


def udp_echo(args):
    host, port, family = _split(args.listen)
    server = socket.socket(family, socket.SOCK_DGRAM)
    server.bind((host, port))
    while True:
        data, peer = server.recvfrom(65535)
        server.sendto(data, peer)


def udp_once(args):
    host, port, family = _split(args.connect)
    began = time.time()
    with socket.socket(family, socket.SOCK_DGRAM) as conn:
        conn.settimeout(args.timeout)
        if args.bind:
            conn.bind((args.bind, 0))
        payload = b'asterlink-udp-%f' % began
        try:
            for _ in range(3):
                conn.sendto(payload, (host, port))
                try:
                    data, peer = conn.recvfrom(65535)
                except socket.timeout:
                    continue
                if peer[0] != host:
                    print(json.dumps({'ok': False, 'seconds': round(time.time() - began, 3),
                                      'error': 'answer came from %s, not %s' % (peer[0], host)}))
                    return
                if data == payload:
                    print(json.dumps({'ok': True, 'seconds': round(time.time() - began, 3)}))
                    return
            print(json.dumps({'ok': False, 'seconds': round(time.time() - began, 3), 'error': 'no echo'}))
        except OSError as error:
            print(json.dumps({'ok': False, 'seconds': round(time.time() - began, 3), 'error': str(error) or error.__class__.__name__}))


def _http_get_status(url, bind, timeout):
    """GET url from the source address bind (a remote user's address), return the status."""
    parsed = urllib.parse.urlsplit(url)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=timeout,
                                      source_address=(bind, 0) if bind else None)
    try:
        conn.request('GET', parsed.path or '/')
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


def http_once(args):
    began = time.time()
    try:
        status = _http_get_status(args.url, args.bind, args.timeout)
        print(json.dumps({'ok': status == 200, 'status': status, 'seconds': round(time.time() - began, 3)}))
    except OSError as error:
        print(json.dumps({'ok': False, 'seconds': round(time.time() - began, 3), 'error': str(error) or error.__class__.__name__}))


def http_poll(args):
    result = {'requests': 0, 'ok': 0, 'failures': [], 'first_failure_after_seconds': None}
    began = time.time()
    deadline = began + args.max_seconds
    while time.time() < deadline:
        try:
            with open(args.stop_file, 'rb'):
                break
        except OSError:
            pass
        result['requests'] += 1
        try:
            status = _http_get_status(args.url, args.bind, args.timeout)
            if status == 200:
                result['ok'] += 1
            else:
                raise OSError('HTTP %d' % status)
        except OSError as error:
            if result['first_failure_after_seconds'] is None:
                result['first_failure_after_seconds'] = round(time.time() - began, 2)
            if len(result['failures']) < 20:
                result['failures'].append('%.1fs: %s' % (time.time() - began, error))
        time.sleep(args.interval)
    result['seconds'] = round(time.time() - began, 2)
    result['all_ok'] = result['requests'] > 0 and result['ok'] == result['requests']
    with open(args.report, 'w', encoding='utf-8') as out:
        json.dump(result, out)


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
    p.add_argument('--timeout', type=float, default=10)
    p = sub.add_parser('post')
    p.add_argument('url')
    p.add_argument('--data', default='{}')
    p.add_argument('--timeout', type=float, default=60)
    p = sub.add_parser('upload')
    p.add_argument('url')
    p.add_argument('--bytes', type=int, required=True)
    p.add_argument('--timeout', type=float, default=120)
    p = sub.add_parser('download')
    p.add_argument('url')
    p.add_argument('--timeout', type=float, default=60)
    p = sub.add_parser('http')
    p.add_argument('--listen', required=True)
    p.add_argument('--log', default='')
    p = sub.add_parser('udp-echo')
    p.add_argument('--listen', required=True)
    p = sub.add_parser('udp-once')
    p.add_argument('--bind', default='')
    p.add_argument('--connect', required=True)
    p.add_argument('--timeout', type=float, default=2.0)
    p = sub.add_parser('http-once')
    p.add_argument('--url', required=True)
    p.add_argument('--bind', default='')
    p.add_argument('--timeout', type=float, default=4.0)
    p = sub.add_parser('http-poll')
    p.add_argument('--url', required=True)
    p.add_argument('--bind', default='')
    p.add_argument('--interval', type=float, default=2.0)
    p.add_argument('--timeout', type=float, default=4.0)
    p.add_argument('--max-seconds', type=float, default=1800)
    p.add_argument('--stop-file', required=True)
    p.add_argument('--report', required=True)
    args = parser.parse_args()
    {'dns': dns, 'echo-server': echo_server, 'echo-client': echo_client, 'echo-once': echo_once, 'get': get, 'post': post, 'upload': upload,
     'download': download, 'http': http_serve,
     'udp-echo': udp_echo, 'udp-once': udp_once, 'http-once': http_once, 'http-poll': http_poll}[args.command](args)


if __name__ == '__main__':
    main()
