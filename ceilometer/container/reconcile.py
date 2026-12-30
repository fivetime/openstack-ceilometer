#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.
"""End the Gnocchi resources of Zun objects that no longer exist.

A resource ends on Zun's delete event. A notification is sent once and
not retried: one lost on its way -- the bus down at the moment of the
delete -- leaves its resource open for ever (Gnocchi's
metric_inactive_after closes it later, at the time it noticed, not the
time the object went, and says nothing of why).

This compares what Gnocchi holds open with what Zun's database has now --
every container and capsule, of every project, listed through the API --
and ends what Zun no longer has at the last time it was seen -- its last
measure, or failing that when the resource started -- marking it
``ended_by=reconcile`` so it is never mistaken for an end an event gave.
No compute host is asked anything: one that is down changes nothing, and
whether an object exists is the database's to say.

Ending a resource stops its billing, so nothing is ended on doubt:

- a list that could not be read to its last page ends nothing at all: not
  being able to ask is not an answer;
- what another project owns must be found when asked for by name, or
  nothing is ended: Zun answers "not found" for what the asker may not
  see, and that must not be taken for gone;
- an object missing from the list is asked for by name, and only "not
  found" means gone;
- a resource that started after the listing began, less a margin, is left
  alone: it may have been created after the list was read;
- one measured in the last few minutes is left open: something still
  reports it (a record left behind on a node, say), and the run fails
  naming it;
- if too many are missing at once the list itself is in doubt: none is
  ended and the run fails, until a person who has checked runs it with
  ``--force``.

One resource Gnocchi will not end does not stop the rest: it is logged,
the others are ended, and the run then fails naming it, so that the job
that runs this still shows that something was left open.
"""

import datetime

from oslo_log import log
from oslo_utils import timeutils

LOG = log.getLogger(__name__)

#: The resource types reconciled, and the Zun kind each holds.
RESOURCE_TYPES = {'zun_container': 'container', 'zun_capsule': 'capsule'}

#: A resource younger than this, counted from the start of the reading, is
#: not ended: it may have been created after its host was read.
MARGIN = datetime.timedelta(minutes=10)

ENDED_BY = 'reconcile'

#: A resource with a measure younger than this is not taken for gone.
SAMPLED = datetime.timedelta(minutes=5)

#: How many may be gone in one run, unless the operator says otherwise.
MAX_GONE = 20

#: With fewer resources open than this, all of them may be gone.
FEW = 4


class Incomplete(Exception):
    """Some resources were not ended; the rest were."""

    WHY = 'could not be ended'

    def __init__(self, ended, failed):
        self.ended = ended
        self.failed = failed
        super().__init__('%d Zun resource(s) %s: %s' % (
            len(failed), self.WHY, ', '.join(rid for _, rid, _ in failed)))


class TooMany(Incomplete):
    """So many are gone at once that the list itself is in doubt."""

    WHY = ('left open: too many are missing from Zun at once. If they are '
           'really gone, run again with --force')


class Unreliable(Exception):
    """Zun does not find what it listed: its "not found" proves nothing."""


def _open_resources(gnocchi, resource_type, page=1000):
    marker = None
    while True:
        batch = gnocchi.resource.search(
            resource_type=resource_type,
            query={'=': {'ended_at': None}},
            limit=page, marker=marker)
        yield from batch
        if len(batch) < page:
            return
        marker = batch[-1]['id']


def _stamp(stamp):
    return (stamp if isinstance(stamp, datetime.datetime)
            else timeutils.parse_isotime(str(stamp)))


def _last_seen(gnocchi, resource):
    """(when it was last seen, until when it may have been measured).

    The first is the latest measure of any of its metrics, or when it
    started; the second the end of the latest bucket holding a measure,
    None if it has none.

    Never earlier than it started. A measure is stamped with the start of
    its granularity bucket, so a resource created part way into a bucket
    and gone before the next has its last measure before its start -- and
    Gnocchi refuses an ended_at before started_at (400), which used to stop
    the whole run at that resource, every run.

    Measures not yet aggregated count too (refresh): without them a dry
    run and the run after it could name different times, and the last
    point -- the one a lost delete leaves -- is the likeliest to be still
    waiting. Only resources already found gone are read, so it is cheap.
    """
    latest = until = None
    for metric_id in (resource.get('metrics') or {}).values():
        try:
            measures = gnocchi.metric.get_measures(metric_id, refresh=True)
        except Exception as exc:
            LOG.debug('no measures for %s: %s', metric_id, exc)
            continue
        if measures:
            stamp = _stamp(measures[-1][0])
            if latest is None or stamp > latest:
                latest = stamp
            # A measure may be of any moment in its bucket: stamped 11:50
            # at a granularity of five minutes, it may be of 11:54.
            covers = max(_stamp(m[0]) + datetime.timedelta(seconds=m[1])
                         for m in measures)
            if until is None or covers > until:
                until = covers
    if latest is None:
        return resource['started_at'], until
    started = timeutils.parse_isotime(str(resource['started_at']))
    if latest < started:
        return resource['started_at'], until
    return latest.isoformat(), until


def _listed(zun):
    """{kind: {uuid: object}} of everything Zun has, or raise."""
    return {'container': {c['uuid']: c for c in zun.containers()},
            'capsule': {c['uuid']: c for c in zun.capsules()}}


def _check_it_sees_every_project(zun, listed):
    """Ask by name for one object another project owns; it must be found.

    The objects of the asker's own project prove nothing: those it would
    find whatever it may see.
    """
    own = zun.project_id()
    for kind, objects in listed.items():
        for uuid, obj in objects.items():
            if obj.get('project_id') == own:
                continue
            if not zun.exists(kind, uuid):
                raise Unreliable(
                    'Zun lists %(kind)s %(uuid)s of project %(project)s but '
                    'does not find it when asked: these credentials do not '
                    'see every project, so nothing is ended' % {
                        'kind': kind, 'uuid': uuid,
                        'project': obj.get('project_id')})
            return


def reconcile(zun, gnocchi, now=None, dry_run=False, max_gone=MAX_GONE,
              force=False):
    """End what Gnocchi holds open and Zun no longer has.

    Answers [(resource_type, id, ended_at)] for each resource ended (or
    that would have been, with dry_run).
    """
    began = now or timeutils.utcnow(with_timezone=True)
    listed = _listed(zun)
    _check_it_sees_every_project(zun, listed)
    cutoff = began - MARGIN
    ended, failed, missing = [], [], []
    opened = 0
    for resource_type, kind in RESOURCE_TYPES.items():
        for resource in _open_resources(gnocchi, resource_type):
            opened += 1
            if resource['id'] in listed[kind]:
                continue
            started = timeutils.parse_isotime(str(resource['started_at']))
            if started > cutoff:
                continue
            missing.append((resource_type, kind, resource))
    if not force and (len(missing) > max_gone or
                      (opened >= FEW and len(missing) * 2 > opened)):
        raise TooMany([], [(resource_type, resource['id'], None)
                           for resource_type, _, resource in missing])
    for resource_type, kind, resource in missing:
        try:
            if zun.exists(kind, resource['id']):
                continue        # created or listed late: it is there
        except Exception as exc:
            LOG.error('%(type)s %(id)s is not in the list, and asking for '
                      'it failed; leaving it open: %(err)s',
                      {'type': resource_type, 'id': resource['id'],
                       'err': exc})
            failed.append((resource_type, resource['id'], None))
            continue
        ended_at, until = _last_seen(gnocchi, resource)
        if until is not None and until > began - SAMPLED:
            LOG.error('%(type)s %(id)s is gone from Zun but was measured '
                      'at %(at)s or after; leaving it open',
                      {'type': resource_type, 'id': resource['id'],
                       'at': ended_at})
            failed.append((resource_type, resource['id'], ended_at))
            continue
        LOG.info('%(type)s %(id)s is gone from Zun; ending it at '
                 '%(at)s, when it was last seen',
                 {'type': resource_type, 'id': resource['id'],
                  'at': ended_at})
        if not dry_run:
            try:
                gnocchi.resource.update(resource_type, resource['id'],
                                        {'ended_at': ended_at,
                                         'ended_by': ENDED_BY})
            except Exception as exc:
                LOG.error('%(type)s %(id)s could not be ended at '
                          '%(at)s: %(err)s',
                          {'type': resource_type, 'id': resource['id'],
                           'at': ended_at, 'err': exc})
                failed.append((resource_type, resource['id'], ended_at))
                continue
        ended.append((resource_type, resource['id'], ended_at))
    if failed:
        raise Incomplete(ended, failed)
    return ended
