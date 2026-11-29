"""ASGI server launcher: runs the dashboard on a 0700 Unix socket and an isolated /healthz probe on loopback."""
from __future__ import annotations

import argparse
import asyncio
import importlib
import os
from pathlib import Path
import signal
import socket

import uvicorn

from .webapp import create_app, create_health_app


class _UnixTransportASGI:
    """Marks every request received on the dedicated UDS listener as trusted Unix transport."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') in ('http', 'websocket'):
            scope = dict(scope)
            scope['wrg.transport'] = 'unix'
        await self.app(scope, receive, send)


def _bind_unix(uds: str, mode: int = 0o700) -> socket.socket:
    uds_path = Path(uds)
    uds_path.parent.mkdir(parents=True, exist_ok=True)
    uds_path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(uds)
    os.chmod(uds, mode)
    sock.listen(128)
    sock.setblocking(False)
    return sock


def _bind_tcp(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(64)
    sock.setblocking(False)
    return sock


async def _serve(app, uds: str, health_host: str, health_port: int, umask: int) -> None:
    os.umask(umask)
    uds_sock = _bind_unix(uds, mode=0o777 & ~umask)
    main_server = uvicorn.Server(uvicorn.Config(
        _UnixTransportASGI(app),
        log_level='warning',
        access_log=False,
        timeout_graceful_shutdown=5,
        http='h11',
    ))

    servers: list[tuple[uvicorn.Server, socket.socket]] = [(main_server, uds_sock)]
    tcp_sock: socket.socket | None = None
    if health_host and health_port >= 0:
        tcp_sock = _bind_tcp(health_host, health_port)
        addr = tcp_sock.getsockname()
        print(f'WRG_HEALTH_LISTEN http://{addr[0]}:{addr[1]}', flush=True)
        health_server = uvicorn.Server(uvicorn.Config(
            create_health_app(),
            log_level='warning',
            access_log=False,
            timeout_graceful_shutdown=3,
            http='h11',
        ))
        servers.append((health_server, tcp_sock))

    for server, _ in servers:
        server.install_signal_handlers = lambda: None  # type: ignore[method-assign]

    loop = asyncio.get_running_loop()

    def _request_exit() -> None:
        for server, _ in servers:
            server.should_exit = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_exit)
        except NotImplementedError:
            pass

    try:
        await asyncio.gather(*(server.serve(sockets=[sock]) for server, sock in servers))
    finally:
        for _, sock in servers:
            try:
                sock.close()
            except OSError:
                pass
        Path(uds).unlink(missing_ok=True)


def _load_app(target: str):
    if ':' not in target:
        return create_app()
    mod_name, attr = target.split(':', 1)
    mod = importlib.import_module(mod_name)
    obj = getattr(mod, attr.rstrip('()'))
    return obj() if callable(obj) else obj


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='WSL Resource Guard ASGI web server')
    parser.add_argument('--uds', default='/run/wrg-web/http.sock')
    parser.add_argument('--health-host', default='127.0.0.1')
    parser.add_argument('--health-port', type=int, default=8765)
    parser.add_argument('--umask', default='0077')
    parser.add_argument('--app', default='wsl_resource_guard.webapp:create_app')
    args = parser.parse_args(argv)
    umask = int(args.umask, 8)
    app = _load_app(args.app)
    asyncio.run(_serve(app, args.uds, args.health_host, args.health_port, umask))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
