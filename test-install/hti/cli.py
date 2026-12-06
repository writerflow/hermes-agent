"""Subcommand wiring for `python -m hti`."""
from __future__ import annotations

from . import config as hti_config
from . import launcher


def _cfg(args):
    return hti_config.load(args.config)


def cmd_launch(args):
    cfg = _cfg(args)
    res = launcher.launch(cfg, args.run_id, args.image, control=args.control)
    return {'run_id': res.run_id, 'container': res.container_id, 'role': res.meta.get('role'),
            'probes': res.probes.facts}


def cmd_stop(args):
    cfg = _cfg(args)
    notes = launcher.stop(cfg, args.run_id, purge=args.purge, purge_images=args.purge)
    return {'run_id': args.run_id, 'purged': args.purge, 'notes': notes}


def cmd_status(args):
    from .docker import DockerCLI
    d = DockerCLI()
    return {'containers': d.ps_ids('hti.run'), 'networks': d.network_ids('hti.run'),
            'images': d.image_ids('hti.role')}


def register(sub):
    p = sub.add_parser('launch', help='start the gateway container under every guard')
    p.add_argument('--config', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--image', required=True)
    p.add_argument('--control', action='store_true', help='allow an image labelled hti.role=control')
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser('stop', help='CONT a stopped owner, stop load, remove the run')
    p.add_argument('--config', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--purge', action='store_true',
                   help='also remove the run folder, hti images and the hti-builder cache')
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser('status', help='list anything labelled hti.run or hti.role')
    p.set_defaults(func=cmd_status)
