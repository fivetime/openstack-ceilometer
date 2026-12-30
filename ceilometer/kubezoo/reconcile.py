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
"""End the Gnocchi resources of pods that are no longer billed.

The same job as the Zun reconcile, for the same reason: a resource ends on
its pod's delete.end, and a notification lost on its way leaves the resource
open for ever.

kubemeter lists every pod it meters that exists or was deleted lately (GET
/v1/pods). Against that, an open resource whose pod is:

- listed and billed: left alone;
- listed but no longer billed: ended at the pod's own end time, which
  kubemeter reports -- the same time delete.end would have carried;
- not listed: ended at the last time it was seen, its last measure or
  failing that its start, as the Zun reconcile does. Marked
  ``ended_by=reconcile`` so it is never mistaken for an end an event gave.

If the list cannot be read, nothing is ended: not being able to ask is not
an answer. A resource that started within MARGIN of the reading is left
alone too.

"Not listed" is only an absence, and a list that answers but is short -- a
wrong namespace, a permission gone -- would stop the billing of pods that
still run. So before a resource is ended for it:

- the list is read again REREAD seconds later, and a pod in either reading
  is not gone;
- a pod measured within SAMPLED of now is left, and the run fails: one side
  says it is gone, the other that it runs, and a person has to look;
- if more than max_gone are gone, or more than half of what is open (of
  FEW or more), none of them is ended and the run fails, unless forced.

Ends normally come from events and never pass here, so tenants deleting many
pods at once do not run into this.
"""

import datetime
import time

from oslo_log import log
from oslo_utils import timeutils

from ceilometer.container.reconcile import _last_seen
from ceilometer.container.reconcile import _open_resources

LOG = log.getLogger(__name__)

#: A resource younger than this is not ended: it may have been created
#: after the list was read.
MARGIN = datetime.timedelta(minutes=10)

#: Seconds between the two readings a pod must be missing from.
REREAD = 30

#: A pod with a measure younger than this is not taken for gone.
SAMPLED = datetime.timedelta(minutes=5)

#: How many may be gone in one run, unless the operator says otherwise.
MAX_GONE = 20

#: With fewer resources open than this, all of them may be gone.
FEW = 4

ENDED_BY = 'reconcile'


class Incomplete(Exception):
    """Some resources were not ended; the rest were."""

    WHY = 'could not be ended'

    def __init__(self, ended, failed):
        self.ended = ended
        self.failed = failed
        super().__init__('%d %s resource(s) %s: %s' % (
            len(failed), failed[0][0], self.WHY,
            ', '.join(rid for _, rid, _ in failed)))


class TooMany(Incomplete):
    """So many pods are gone that the list itself is in doubt."""

    WHY = ('left open: too many are missing from the list at once. If they '
           'are really gone, run again with --force')


def _pod_uid(resource):
    # A pod UID is a UUID, so Gnocchi keeps it as the id; the original id is
    # what was sent, and is the safer of the two to compare.
    return resource.get('original_resource_id') or resource['id']


def _started(resource):
    return timeutils.parse_isotime(str(resource['started_at']))


def reconcile(kubemeter, gnocchi, now=None, dry_run=False,
              resource_type='k8s_pod', max_gone=MAX_GONE, force=False):
    """End what Gnocchi holds open and kubemeter no longer bills.

    Answers [(resource_type, id, ended_at)] for each resource ended (or
    that would have been, with dry_run).
    """
    began = now or timeutils.utcnow(with_timezone=True)
    pods = {p['pod_uid']: p for p in kubemeter.pods()}
    resources = list(_open_resources(gnocchi, resource_type))
    old = [r for r in resources if _started(r) <= began - MARGIN]
    if any(_pod_uid(r) not in pods for r in old):
        time.sleep(REREAD)
        pods.update((p['pod_uid'], p) for p in kubemeter.pods())

    ended, failed, gone = [], [], []

    def end(resource, ended_at, why, **more):
        entry = (resource_type, resource['id'], ended_at)
        LOG.info('%(type)s %(id)s: %(why)s; ending it at %(at)s',
                 {'type': resource_type, 'id': resource['id'], 'why': why,
                  'at': ended_at})
        if not dry_run:
            try:
                gnocchi.resource.update(resource_type, resource['id'],
                                        {'ended_at': ended_at, **more})
            except Exception as exc:
                LOG.error('%(type)s %(id)s could not be ended at %(at)s: '
                          '%(err)s', {'type': resource_type,
                                      'id': resource['id'], 'at': ended_at,
                                      'err': exc})
                failed.append(entry)
                return
        ended.append(entry)

    for resource in old:
        pod = pods.get(_pod_uid(resource)) or {}
        if pod.get('billing'):
            continue
        if pod.get('ended_at'):
            # Never before the start: Gnocchi refuses that (400), and the
            # Zun reconcile learnt it the hard way (570d6e06).
            finished = timeutils.parse_isotime(pod['ended_at'])
            end(resource, max(finished, _started(resource)).isoformat(),
                'it has finished')
        else:
            gone.append(resource)

    if not force and (len(gone) > max_gone or
                      (len(resources) >= FEW and
                       len(gone) * 2 > len(resources))):
        raise TooMany(ended, failed + [(resource_type, r['id'], None)
                                       for r in gone])
    for resource in gone:
        seen, until = _last_seen(gnocchi, resource)
        if until is not None and until > began - SAMPLED:
            LOG.error('%(type)s %(id)s is not in the list but was measured '
                      'at %(at)s; leaving it open',
                      {'type': resource_type, 'id': resource['id'],
                       'at': seen})
            failed.append((resource_type, resource['id'], seen))
            continue
        end(resource, seen, 'it is gone', ended_by=ENDED_BY)
    if failed:
        raise Incomplete(ended, failed)
    return ended
