"""Subcommand wiring for `python -m hti`."""
from __future__ import annotations

from . import config as hti_config
from . import launcher


def _cfg(args):
    return hti_config.load(args.config)


def cmd_launch(args):
    cfg = _cfg(args)
    extra = dict(kv.split('=', 1) for kv in (args.env or []))
    if extra and not args.control:
        raise launcher.Refused('--env is for control runs only; pass --control')
    res = launcher.launch(cfg, args.run_id, args.image, control=args.control, extra_env=extra)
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


class PreflightRefused(Exception):
    exit_code = 2


def cmd_preflight(args):
    from .preflight import preflight
    ok, reasons, readings = preflight(_cfg(args))
    if not ok:
        raise PreflightRefused('; '.join(reasons))
    return {'ok': True, 'readings': readings}


def cmd_image(args):
    from . import images
    cfg = _cfg(args)
    if args.image_cmd == 'build-sampler':
        return images.build_sampler(cfg)
    if args.image_cmd == 'build-pin':
        tag = images.build_pin(cfg, args.pin_clone)
    else:
        tag = images.build_control(cfg, args.pin_clone, args.which)
    return {'tag': tag, 'size': images.read_sizes(cfg).get(tag)}


def cmd_baseline(args):
    from . import baseline
    cfg = _cfg(args)
    launcher.check_root(cfg)
    rule = args.rule or ('day' if args.duration >= 24 * 3600 else 'interim')
    samples = baseline.sample_series(baseline.PressureReader(), args.duration)
    out = baseline.write_thresholds(cfg, args.out, samples, rule)
    return {'thresholds': str(out), 'samples': len(samples), 'rule': rule}


def cmd_decide(args):
    import json
    from .evaluate import decide
    controls = json.loads(open(args.controls, encoding='utf-8').read()) if args.controls else {}
    out = decide(args.record, args.mode, controls)
    return {'decision': f'{args.record}/decision.json', 'u1': out['u1']['result'], 'u2': out['u2']['result']}


def cmd_window(args):
    from .window import run_window
    cfg = _cfg(args)
    return run_window(cfg, args.run_id, args.image, args.hours, control=args.control)


def register(sub):
    p = sub.add_parser('window', help='launch the image and run a deciding window under the live guard')
    p.add_argument('--config', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--image', required=True)
    p.add_argument('--hours', type=float, required=True,
                   help='wall-clock hours; paused time does not count toward the window (window.json)')
    p.add_argument('--control', action='store_true', help='allow an image labelled hti.role=control')
    p.set_defaults(func=cmd_window)

    p = sub.add_parser('decide', help='apply the U1 and U2 evaluators to a record; writes decision.json')
    p.add_argument('--record', required=True, help='the run record folder (<root>/<run-id>/record)')
    p.add_argument('--mode', choices=('control', 'deciding'), required=True)
    p.add_argument('--controls', help='JSON: u1_control_fired, u2_control_fired, diagnostic_failed')
    p.set_defaults(func=cmd_decide)

    p = sub.add_parser('baseline', help='sample live gateway I/O pressure (read only) and write thresholds')
    p.add_argument('--config', required=True)
    p.add_argument('--duration', type=int, required=True, help='seconds; 600 for an interim host-test baseline')
    p.add_argument('--out', default='thresholds.toml', help='file name directly under the run root')
    p.add_argument('--rule', choices=('day', 'interim'))
    p.set_defaults(func=cmd_baseline)

    p = sub.add_parser('preflight', help='run every start guard and report them together')
    p.add_argument('--config', required=True)
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser('image', help='disk-gated image builds through hti-builder')
    isub = p.add_subparsers(dest='image_cmd', required=True)
    for name in ('build-pin', 'build-control'):
        q = isub.add_parser(name)
        q.add_argument('--config', required=True)
        q.add_argument('--pin-clone', required=True, help='a read-only clone that has tag v0.23.6')
        if name == 'build-control':
            q.add_argument('--which', choices=('u1', 'u2'), required=True)
        q.set_defaults(func=cmd_image)
    q = isub.add_parser('build-sampler', help='the py-spy stack sampler (observer/Dockerfile); prints its image ID')
    q.add_argument('--config', required=True)
    q.set_defaults(func=cmd_image)

    p = sub.add_parser('launch', help='start the gateway container under every guard')
    p.add_argument('--config', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--image', required=True)
    p.add_argument('--control', action='store_true', help='allow an image labelled hti.role=control')
    p.add_argument('--env', action='append', metavar='KEY=VALUE',
                   help='control runs only, e.g. HTI_U1_DELAY_S=10.0 (see hti.controls.launch_env)')
    p.set_defaults(func=cmd_launch)

    p = sub.add_parser('stop', help='CONT a stopped owner, stop load, remove the run')
    p.add_argument('--config', required=True)
    p.add_argument('--run-id', required=True)
    p.add_argument('--purge', action='store_true',
                   help='also remove the run folder, hti images and the hti-builder cache')
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser('status', help='list anything labelled hti.run or hti.role')
    p.set_defaults(func=cmd_status)
