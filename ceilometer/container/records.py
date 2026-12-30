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
"""What Zun holds on this node, read from the records zun-compute leaves.

The central pollsters ask Zun's API, which asks zun-compute: with
zun-compute down, a node's containers go unsampled though they still hold
what they were given. Here an agent on the node itself reads the records
zun-compute keeps in a directory (Zun's ``[metering] record_dir``), the
way the compute agent reads the hypervisor rather than nova: nothing is
asked of Zun or of Keystone, and what is held goes on being sampled
whatever becomes of zun-compute.

The directory holds one ``<uuid>.json`` per container or capsule -- the
entry the API would answer with, less its reading, plus ``schema`` and
``recorded_at`` -- and ``_node.json``, written each time zun-compute has
reconciled the directory with its database: the host the records are of,
when, and how often. Only what is held is read from a record (``cpu``,
``memory``, ``disk``), under the same meter names and resource ids as the
central pollsters; what was used needs the runtime and stays with them.

A sample is stamped with the time the record was read. A record is not
left out for being old: an allocation does not change while zun-compute is
down, since every change goes through it. How long ago the directory was
reconciled goes to the heartbeat instead, for a monitor to judge.

A record that cannot be trusted -- unparsable, of a schema not known, not
naming the object its file is named for, or of another host -- is skipped
and named in a warning, never guessed at. Until zun-compute has reconciled
a directory once there is no ``_node.json`` and nothing is reported.
"""

import json
import os
import re

from oslo_config import cfg
from oslo_log import log
from oslo_utils import timeutils

from ceilometer.container import discovery
from ceilometer.container import zun
from ceilometer.polling import plugin_base

LOG = log.getLogger(__name__)

OPTS = [
    cfg.StrOpt('record_dir',
               help='Directory where zun-compute on this node keeps a '
                    'record of each container and capsule it holds (Zun\'s '
                    '[metering] record_dir). Read by the polling agent of '
                    'the "zun" namespace. Unset: nothing is read.'),
]

SCHEMA = 1
NODE_FILE = '_node.json'

_RECORD = re.compile(
    r'^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
    r'\.json$')

#: What a record carries that the entry the API answers with does not.
_OWN_FIELDS = ('schema', 'recorded_at')


class RecordsToRead:
    """This node's records, which kind to read, and an optional label."""

    def __init__(self, path, kind, label=None):
        self.path = path
        self.kind = kind
        self.label = label

    def __str__(self):
        return self.path

    def __repr__(self):
        return 'RecordsToRead(%r, %r, %r)' % (self.path, self.kind,
                                              self.label)

    def __eq__(self, other):
        return (isinstance(other, RecordsToRead) and
                (self.path, self.kind, self.label) ==
                (other.path, other.kind, other.label))

    def __hash__(self):
        return hash((self.path, self.kind, self.label))


class _RecordsDiscovery(plugin_base.DiscoveryBase):
    KIND = None

    def discover(self, manager, param=None):
        path = self.conf.zun.record_dir
        if not path:
            return []
        return [RecordsToRead(path, self.KIND, discovery._label(param))]

    @property
    def group_id(self):
        # Each agent reads its own node: there is nothing to share out.
        return None


class ContainerRecordsDiscovery(_RecordsDiscovery):
    """This node's records, to read standalone containers from."""
    KIND = 'container'


class CapsuleRecordsDiscovery(_RecordsDiscovery):
    """This node's records, to read capsules from."""
    KIND = 'capsule'


def _load(path):
    with open(path) as f:
        content = json.load(f)
    if not isinstance(content, dict):
        raise ValueError('not an object')
    if content.get('schema') != SCHEMA:
        raise ValueError('schema %r is not known' % (content.get('schema'),))
    return content


def read(path):
    """(node, entries): what ``_node.json`` says and every record trusted.

    Raises if the directory or its ``_node.json`` cannot be read.
    """
    node = _load(os.path.join(path, NODE_FILE))
    host = node.get('host')
    if not host:
        raise ValueError('%s names no host' % NODE_FILE)
    entries = []
    for name in sorted(os.listdir(path)):
        match = _RECORD.match(name)
        if not match:
            continue    # _node.json, a file being written, anything else
        try:
            record = _load(os.path.join(path, name))
            if record.get('uuid') != match.group(1):
                raise ValueError('it names %r' % (record.get('uuid'),))
            if record.get('host') != host:
                raise ValueError('it is of host %r, not %r' % (
                    record.get('host'), host))
        except FileNotFoundError:
            continue    # deleted since the directory was listed
        except (OSError, ValueError) as exc:
            LOG.warning('Zun record %(name)s in %(path)s is skipped: '
                        '%(err)s', {'name': name, 'path': path, 'err': exc})
            continue
        entries.append({k: v for k, v in record.items()
                        if k not in _OWN_FIELDS})
    return node, entries


class _RecordPollster(plugin_base.PollsterBase):
    KIND = None
    METER = None

    @property
    def default_discovery(self):
        return 'zun_%s_records' % self.KIND

    def _entries(self, manager, cache, path):
        """The records, read once per polling cycle, with when."""
        key = ('zun.records', path)
        if key not in cache:
            try:
                node, entries = read(path)
            except (OSError, ValueError) as exc:
                LOG.warning('Zun records in %(path)s could not be read '
                            '(%(file)s is written once zun-compute has '
                            'reconciled the directory): %(err)s',
                            {'path': path, 'file': NODE_FILE, 'err': exc})
                cache[key] = (None, [])
                return cache[key]
            now = timeutils.utcnow(with_timezone=True).isoformat()
            send = getattr(manager, 'heartbeat', None)
            if send is not None:
                # read: this agent read the directory, now. synced: when
                # zun-compute last reconciled it, as it said itself -- one
                # that stops moving means zun-compute is down or cannot
                # reach its database, while the records go on being read.
                send('zun.records.read.%s' % node['host'], now)
                if node.get('synced_at'):
                    send('zun.records.synced.%s' % node['host'],
                         node['synced_at'])
            cache[key] = (now, entries)
        return cache[key]

    def get_samples(self, manager, cache, resources):
        for resource in resources or []:
            now, entries = self._entries(manager, cache, resource.path)
            for entry in entries:
                if (resource.label and
                        resource.label not in (entry.get('labels') or {})):
                    continue
                found = zun.sample_of(self.conf, self.KIND, self.METER,
                                      entry, now)
                if found is not None:
                    yield found


def _pollster(kind, meter):
    class_name = '%s%sRecordPollster' % (kind.capitalize(),
                                         meter.capitalize())
    return type(class_name, (_RecordPollster,),
                {'KIND': kind, 'METER': meter,
                 '__doc__': 'Pollster for %s.%s, from this node\'s '
                            'records.' % (zun.KINDS[kind]['prefix'], meter)})


for _kind in ('container', 'capsule'):
    for _meter in zun._ALLOCATIONS:
        _cls = _pollster(_kind, _meter)
        globals()[_cls.__name__] = _cls
del _kind, _meter, _cls
