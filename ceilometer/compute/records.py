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
"""The instances of this node, read from the records nova-compute keeps.

A compute driver without a hypervisor definition to read an instance's
owner and flavor from (as libvirt has) is otherwise asked of nova's API by
every agent, every so often. Such a driver can instead write, in a
directory of its node, one ``<uuid>.json`` for each instance the node
holds -- whose it is, its flavor, its state -- and ``_node.json`` each time
it has compared the directory with nova's database. They are read here and
nothing is asked of nova, glance or keystone. What an instance uses still
comes from the driver's inspector.

Unlike what a node is allocated in Zun's records, an instance may have
been evacuated from a node that is cut off but still running, where the
records are no longer put right. So records are used only while they can
be believed to be of now: of this boot of the node, of this host and
driver, and compared with the database no longer ago than a limit.
"""

import hashlib
import os
import time

from ceilometer import node_records

#: Where the kernel says which boot of the node this is.
_BOOT_ID = '/proc/sys/kernel/random/boot_id'

#: The status nova's API gives a server in a state, with no task under way.
_STATUS = {
    'active': 'ACTIVE',
    'building': 'BUILD',
    'stopped': 'SHUTOFF',
    'resized': 'VERIFY_RESIZE',
    'paused': 'PAUSED',
    'suspended': 'SUSPENDED',
    'rescued': 'RESCUE',
    'error': 'ERROR',
    'deleted': 'DELETED',
    'soft-delete': 'SOFT_DELETED',
    'shelved': 'SHELVED',
    'shelved_offloaded': 'SHELVED_OFFLOADED',
}


class Unusable(ValueError):
    """The records of the node are not to be reported from."""


def boot_id():
    with open(_BOOT_ID) as f:
        return f.read().strip()


def boottime():
    """Seconds since the node booted; a clock set anew does not move it."""
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def read(top, host, driver, max_age, boot_id, boottime):
    """(node, records) of ``host`` below ``top``, or raise Unusable.

    ``driver`` is the one the records are expected of, None for any;
    ``boot_id`` and ``boottime`` are the node's own, now.
    """
    path = os.path.join(top, host)
    try:
        node = node_records.node(path)
    except (OSError, ValueError) as exc:
        # Not a host without instances: one that has not said what it has.
        raise Unusable('%s of %s cannot be read (it is written once '
                       'nova-compute has compared the directory with the '
                       'database): %s' % (node_records.NODE_FILE, path, exc))
    if node['host'] != host:
        raise Unusable('the records in %s are of host %r' % (
            path, node['host']))
    if driver is not None and node.get('driver') != driver:
        raise Unusable('the records in %s are of driver %r, not %r' % (
            path, node.get('driver'), driver))
    if node.get('boot_id') != boot_id:
        raise Unusable('the records in %s are of another boot of the node'
                       % path)
    synced = node.get('synced_boottime')
    if isinstance(synced, bool) or not isinstance(synced, (int, float)):
        raise Unusable('the records in %s do not say when they were last '
                       'compared with the database' % path)
    if synced > boottime:
        raise Unusable('the records in %s say they were compared with the '
                       'database later than now' % path)
    if boottime - synced > max_age:
        raise Unusable('the records in %s were last compared with the '
                       'database %d s ago, more than %d s' % (
                           path, boottime - synced, max_age))
    try:
        return node, node_records.trusted(path, host, 'Nova')
    except OSError as exc:
        raise Unusable('the records in %s cannot be listed: %s' % (
            path, exc))


class Server:
    """An instance, with the attributes nova's API names them by."""

    def __init__(self, **attributes):
        self.__dict__.update(attributes)

    def __repr__(self):
        return '<Server: %s>' % getattr(self, 'name', 'unknown-name')

    def __eq__(self, other):
        return self.id == other.id

    def __hash__(self):
        return hash(self.id)


def server_of(record):
    """The instance of a record, as the pollsters know one of nova's."""
    project = record.get('project_id')
    host = record.get('host')
    image_ref = record.get('image_ref')
    attributes = {
        'id': record['uuid'],
        'name': record.get('display_name'),
        'tenant_id': project,
        'user_id': record.get('user_id'),
        'flavor': record.get('flavor'),
        'image': {'id': image_ref} if image_ref else None,
        'image_meta': record.get('image_meta') or {},
        'metadata': record.get('metadata') or {},
        # As nova's API makes it up for whoever owns the instance.
        'hostId': hashlib.sha224(
            ((project or '') + (host or '')).encode('utf-8')).hexdigest(),
        'status': _STATUS.get(record.get('vm_state'), 'UNKNOWN'),
        'OS-EXT-SRV-ATTR:instance_name': record.get('instance_name'),
        'OS-EXT-SRV-ATTR:host': host,
        'OS-EXT-SRV-ATTR:root_device_name': record.get('root_device_name'),
        'OS-EXT-STS:vm_state': record.get('vm_state'),
        # Not recorded: it changes several times within one operation.
        'OS-EXT-STS:task_state': None,
        'OS-EXT-AZ:availability_zone': record.get('availability_zone'),
    }
    for name in ('architecture', 'os_type', 'kernel_id', 'ramdisk_id',
                 'reservation_id'):
        attributes[name] = record.get(name)
    return Server(**attributes)
