"""Unified builder for v0.4.0 release & deployment artifacts (frontend dist + Windows Go agent)."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def build_frontend() -> Path:
    frontend = ROOT / 'frontend'
    pnpm = shutil.which('pnpm')
    if not pnpm:
        raise RuntimeError('pnpm is required to build frontend/')
    subprocess.run([pnpm, 'install', '--frozen-lockfile'], cwd=frontend, check=True)
    subprocess.run([pnpm, 'typecheck'], cwd=frontend, check=True)
    subprocess.run([pnpm, 'build'], cwd=frontend, check=True)
    dist = ROOT / 'wsl_resource_guard' / 'web' / 'dist'
    if not (dist / 'index.html').is_file():
        raise RuntimeError('Frontend build did not produce wsl_resource_guard/web/dist/index.html')
    print(f'Frontend built: {dist}')
    return dist


def build_windows_agent(output_dir: Path) -> Path:
    go_bin = shutil.which('go')
    if not go_bin:
        raise RuntimeError('go toolchain is required to build windows-agent/')
    agent_dir = ROOT / 'windows-agent'
    output_dir.mkdir(parents=True, exist_ok=True)
    exe = output_dir / 'wrg-host-agent.exe'
    subprocess.run([go_bin, 'test', './...'], cwd=agent_dir, check=True)
    env = dict(os.environ, GOOS='windows', GOARCH='amd64', CGO_ENABLED='0')
    subprocess.run(
        [go_bin, 'build', '-trimpath', '-ldflags=-s -w -H=windowsgui', '-o', str(exe), './cmd/wrg-host-agent'],
        cwd=agent_dir, env=env, check=True,
    )
    digest = hashlib.sha256(exe.read_bytes()).hexdigest()
    print(f'Windows agent built: {exe} ({exe.stat().st_size} bytes, sha256={digest})')
    return exe


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--frontend', action='store_true', help='Build Preact frontend into wsl_resource_guard/web/dist/')
    parser.add_argument('--windows-agent', action='store_true', help='Cross-compile wrg-host-agent.exe')
    parser.add_argument('--output', type=Path, default=ROOT / 'dist', help='Output directory for Windows binary')
    args = parser.parse_args(argv)
    do_all = not args.frontend and not args.windows_agent
    if do_all or args.frontend:
        build_frontend()
    if do_all or args.windows_agent:
        build_windows_agent(args.output.resolve())
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
