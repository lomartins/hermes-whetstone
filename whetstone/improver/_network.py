"""Linux network-namespace bridge to a provider-scoped TCP relay.

The job sees only a filesystem Unix socket for this relay. It cannot use
host interfaces, DNS, or abstract sockets. The relay permits CONNECT to
configured provider names over public IPv4 TCP/443; TLS stays end to end.
"""

import ipaddress
import os
import re
import select
import socket
import threading
import time
from contextlib import contextmanager

HOSTS = {
    'claude': {'api.anthropic.com'},
    'codex': {'chatgpt.com', 'api.openai.com'},
    'opencode': {'opencode.ai'},
}
# Runs inside the isolated namespace. It does not make policy decisions or
# possess host privileges; every byte to the host crosses the checked relay.
BRIDGE = r'''
import os, select, socket, subprocess, sys, threading
loop = '.'.join(map(str, (127, 0, 0, 1)))
with socket.socket() as server:
    server.bind((loop, 0))
    server.listen(8)
    env = dict(os.environ)
    proxy = 'http://' + loop + ':' + str(server.getsockname()[1])
    env.update(HTTPS_PROXY=proxy, HTTP_PROXY=proxy, https_proxy=proxy, http_proxy=proxy, NODE_USE_ENV_PROXY='1')
    process = subprocess.Popen(sys.argv[1:], env=env)
    def pipe(client):
        try:
            with client, socket.socket(socket.AF_UNIX) as upstream:
                upstream.connect('/runner/relay.sock')
                peer = {client: upstream, upstream: client}
                while process.poll() is None:
                    for source in select.select(list(peer), [], [], .25)[0]:
                        chunk = source.recv(32768)
                        if not chunk:
                            return
                        peer[source].sendall(chunk)
        except OSError:
            pass
    server.settimeout(.1)
    while process.poll() is None:
        try:
            client, _ = server.accept()
        except TimeoutError:
            continue
        threading.Thread(target=pipe, args=(client,), daemon=True).start()
    sys.exit(process.returncode)
'''


def _serve(client, deadline, hosts, resolver):
    denied = b'HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n'
    with client:
        try:
            buf = bytearray()
            until = min(deadline, time.monotonic() + 3)
            while b'\r\n\r\n' not in buf and len(buf) < 8192:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    return
                client.settimeout(remaining)
                chunk = client.recv(1024)
                if not chunk:
                    return
                buf.extend(chunk)
            request = re.fullmatch(rb'CONNECT ([A-Za-z0-9.-]{1,253}):443 HTTP/1\.[01]', buf.partition(b'\r\n')[0])
            if not request or not buf.endswith(b'\r\n\r\n') or request[1].decode().lower() not in hosts:
                client.sendall(denied)
                return
            addresses = resolver(request[1].decode().lower(), 443, socket.AF_INET, socket.SOCK_STREAM)
            for af, kind, proto, _, addr in addresses:
                ip = ipaddress.ip_address(addr[0])
                if af != socket.AF_INET or addr[1] != 443 or not ip.is_global or ip.is_multicast or ip.is_reserved:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with socket.socket(af, kind, proto) as upstream:
                    upstream.settimeout(min(remaining, 3))
                    try:
                        upstream.connect(addr)
                    except OSError:
                        continue
                    client.sendall(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    peer = {client: upstream, upstream: client}
                    while (remaining := deadline - time.monotonic()) > 0:
                        for source in select.select(list(peer), [], [], min(remaining, .25))[0]:
                            data = source.recv(32768)
                            if not data:
                                return
                            peer[source].sendall(data)
                    return
            client.sendall(denied)
        except (OSError, ValueError):
            return


@contextmanager
def relay(folder, *, deadline, hosts=(), resolver=socket.getaddrinfo):
    path = folder / 'relay.sock'
    stopped = threading.Event()
    slots = threading.BoundedSemaphore(8)
    with socket.socket(socket.AF_UNIX) as listener:
        # Use an fd-relative name to fit Linux sockaddr_un even when the
        # user's private directory has a long absolute name.
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        try:
            listener.bind(f'/proc/self/fd/{fd}/{path.name}')
        finally:
            os.close(fd)
        path.chmod(0o600)
        listener.listen(8)
        listener.settimeout(.1)

        def handle(client):
            try:
                _serve(client, deadline, hosts, resolver)
            finally:
                slots.release()

        def accept():
            while not stopped.is_set() and deadline > time.monotonic():
                try:
                    client, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                if slots.acquire(blocking=False):
                    threading.Thread(target=handle, args=(client,), daemon=True).start()
                else:
                    client.close()

        worker = threading.Thread(target=accept, daemon=True)
        worker.start()
        try:
            yield path
        finally:
            stopped.set()
            worker.join(.2)
            path.unlink(missing_ok=True)
