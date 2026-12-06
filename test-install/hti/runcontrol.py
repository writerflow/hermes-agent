"""Apply guard events to the run.

A pause or abort, in order: stop scheduling new work, stop the slow-disk load,
end any quiet-owner outage at once (SIGCONT), then write the record. The owner is
sent CONT even if stopping the load failed; that failure is raised after the record.
"""
from __future__ import annotations


class RunControl:
    def __init__(self, scheduler, loadgen, quiet_owner, record, purge):
        self.scheduler = scheduler
        self.loadgen = loadgen
        self.quiet_owner = quiet_owner
        self.record = record
        self.purge = purge
        self.paused = False
        self.aborted = False

    def _halt(self, kind, reason, t):
        errors = []
        for step in (self.scheduler.stop_scheduling, self.loadgen.stop, self.quiet_owner.end_now):
            try:
                step()
            except Exception as exc:  # keep going: the next step may be the one that protects the host
                errors.append(exc)
        self.record.write({'event': kind, 'reason': reason, 't': t,
                           'errors': [str(e) for e in errors]})
        return errors

    def pause(self, reason, t=None):
        self.paused = True
        errors = self._halt('pause', reason, t)
        if errors:
            raise errors[0]

    def abort(self, reason, t=None, purge=True):
        self.aborted = True
        self.paused = True
        errors = self._halt('abort', reason, t)
        if purge:
            self.purge(reason)
        if errors:
            raise errors[0]

    def resume(self, reason, t=None):
        if self.aborted:
            return
        self.record.write({'event': 'resume', 'reason': reason, 't': t})
        self.paused = False
        self.scheduler.resume_scheduling()

    def apply(self, events):
        for ev in events:
            if ev.kind == 'pause':
                self.pause(ev.reason, ev.t)
            elif ev.kind == 'abort':
                self.abort(ev.reason, ev.t, purge=ev.purge)
            elif ev.kind == 'resume':
                self.resume(ev.reason, ev.t)
