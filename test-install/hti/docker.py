"""Thin Docker CLI wrapper. Every call is an argv list; nothing goes through a shell."""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

BUILDER = 'hti-builder'


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str


def subprocess_runner(argv, input=None, timeout=None):
    p = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)
    return RunResult(p.returncode, p.stdout, p.stderr)


class DockerError(Exception):
    def __init__(self, argv, result):
        self.argv = argv
        self.result = result
        super().__init__(f'{" ".join(argv[:4])} … exited {result.returncode}: {result.stderr.strip()[:500]}')


class DockerCLI:
    def __init__(self, runner=None, binary='docker'):
        self.runner = runner or subprocess_runner
        self.binary = binary

    def call(self, args, input=None, timeout=None, check=True):
        argv = [self.binary, *args]
        res = self.runner(argv, input=input, timeout=timeout)
        if check and res.returncode != 0:
            raise DockerError(argv, res)
        return res

    # containers
    def run(self, args) -> str:
        return self.call(['run', *args]).stdout.strip()

    def exec(self, cid, argv, user=None, input=None, timeout=None, check=True, detach=False, env=None):
        args = ['exec']
        if detach:
            args.append('-d')
        if input is not None:
            args.append('-i')
        if user:
            args += ['-u', user]
        for key, value in sorted((env or {}).items()):
            args += ['-e', f'{key}={value}']
        return self.call([*args, cid, *argv], input=input, timeout=timeout, check=check)

    def inspect(self, ref) -> dict:
        return json.loads(self.call(['inspect', ref]).stdout)[0]

    def ps_ids(self, label) -> list[str]:
        return self.call(['ps', '-aq', '--filter', f'label={label}']).stdout.split()

    def rm_force(self, ids):
        if ids:
            self.call(['rm', '-f', *ids])

    # networks
    def network_create(self, name, internal=True, labels=()):
        args = ['network', 'create']
        if internal:
            args.append('--internal')
        for label in labels:
            args += ['--label', label]
        return self.call([*args, name]).stdout.strip()

    def network_internal(self, name) -> bool:
        out = self.call(['network', 'inspect', '--format', '{{.Internal}}', name]).stdout.strip()
        return out == 'true'

    def network_ids(self, label) -> list[str]:
        return self.call(['network', 'ls', '-q', '--filter', f'label={label}']).stdout.split()

    def network_rm(self, ids):
        if ids:
            self.call(['network', 'rm', *ids])

    # images
    def image_inspect(self, ref) -> dict | None:
        res = self.call(['image', 'inspect', ref], check=False)
        if res.returncode != 0:
            return None
        return json.loads(res.stdout)[0]

    def image_ids(self, label) -> list[str]:
        return self.call(['image', 'ls', '-q', '--filter', f'label={label}']).stdout.split()

    def image_rm(self, refs):
        if refs:
            self.call(['image', 'rm', '-f', *refs])

    def build(self, context, tag, labels=(), builder=BUILDER, dockerfile=None, build_args=()):
        args = ['buildx', 'build', '--builder', builder, '--load', '-t', tag]
        for label in labels:
            args += ['--label', label]
        for arg in build_args:
            args += ['--build-arg', arg]
        if dockerfile:
            args += ['-f', str(dockerfile)]
        return [self.binary, *args, str(context)]

    def builder_prune(self, builder=BUILDER):
        return self.call(['buildx', 'prune', '--builder', builder, '-af'], check=False)

    def builder_rm(self, builder=BUILDER):
        return self.call(['buildx', 'rm', builder], check=False)
