"""`hti preflight`: every start guard at once, reported together. Reads only."""
from __future__ import annotations

import os

from . import iocontrol, launcher
from .disk import check_start


def preflight(cfg, statvfs=os.statvfs, devices=None, weight_state=None, thresholds_check=None,
              docker_root_check=None):
    """(ok, reasons, readings). Each check runs even when an earlier one failed."""
    from . import images
    devices = devices or iocontrol.resolve_devices
    weight_state = weight_state or iocontrol.weight_state
    reasons, readings = [], {}

    def attempt(name, fn):
        try:
            return fn()
        except Exception as exc:  # each guard reports; preflight never stops at the first
            if getattr(exc, 'exit_code', None) is None and not isinstance(exc, OSError):
                raise
            reasons.append(f'{name}: {exc}')
            return None

    root_ok = attempt('run root', lambda: launcher.check_root(cfg)) is None and not reasons
    attempt('limits', lambda: launcher.check_limits(cfg))
    if root_ok:
        pin_measured = any(v.get('role') == 'pin' for v in images.read_sizes(cfg).values())
        images_bytes = 0 if pin_measured else images.planned_bytes(cfg, 'pin')
        verdict = check_start(launcher.start_budgets(cfg, images_bytes), statvfs=statvfs)
        readings['disk'] = verdict.readings
        reasons += [str(f) for f in verdict.findings]
        devs = attempt('devices', lambda: devices(cfg))
        if devs:
            readings['devices'] = {k: v.majmin for k, v in devs.items()}
            attempt('io weight', lambda: launcher.check_io_weight(cfg, devs, weight_state))
    if docker_root_check is None:
        from .docker import DockerCLI
        docker_root_check = lambda c: launcher.check_docker_root(c, DockerCLI())  # noqa: E731
    attempt('docker root', lambda: docker_root_check(cfg))
    if cfg.thresholds_file is None:
        reasons.append('thresholds: no thresholds_file in the config; run hti baseline first')
    elif thresholds_check is not None:
        attempt('thresholds', lambda: thresholds_check(cfg))
    else:
        from . import baseline
        attempt('thresholds', lambda: baseline.check_thresholds_file(cfg))
    return not reasons, reasons, readings
