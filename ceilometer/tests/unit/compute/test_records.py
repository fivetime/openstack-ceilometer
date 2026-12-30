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
import hashlib
import json
import os
from unittest import mock

import fixtures
from oslotest import base

from ceilometer.compute import discovery
from ceilometer.compute.pollsters import util
from ceilometer.compute import records
from ceilometer import service

HOST = 'node-1.example.com'
BOOT = '5a0c1e7e-0000-4000-8000-000000000001'
UUID = '6b0c1d2e-3f40-4a5b-8c6d-7e8f90a1b2c3'
OTHER = '11111111-2222-4333-8444-555555555555'


def _node(**changed):
    node = {'schema': 1, 'host': HOST, 'driver': 'kata', 'boot_id': BOOT,
            'synced_at': '2026-12-30T04:00:12.345678+00:00',
            'synced_boottime': 1000.0,
            'full_synced_at': '2026-12-30T03:17:40.123456+00:00',
            'interval': 60, 'full_interval': 3600}
    node.update(changed)
    return {k: v for k, v in node.items() if v is not None}


def _record(uuid=UUID, **changed):
    record = {
        'schema': 1, 'uuid': uuid, 'host': HOST,
        'recorded_at': '2026-12-30T03:58:01.000000+00:00',
        'instance_name': 'instance-0000a1b2', 'display_name': 'web-1',
        'project_id': 'p-1', 'user_id': 'u-1', 'vm_state': 'active',
        'flavor': {'id': 'f-small', 'name': 'm1.small', 'vcpus': 1,
                   'ram': 2048, 'disk': 20, 'ephemeral': 0, 'swap': 0,
                   'extra_specs': {}},
        'image_ref': 'i-1',
        'image_meta': {'base_image_ref': 'i-1', 'disk_format': 'raw'},
        'metadata': {'metering.server_group': 'g-1'},
        'availability_zone': 'nova', 'root_device_name': '/dev/vda',
        'os_type': None, 'architecture': None, 'kernel_id': '',
        'ramdisk_id': '', 'reservation_id': 'r-1',
        'created_at': '2026-12-01T08:00:00+00:00',
        'launched_at': '2026-12-01T08:00:21+00:00'}
    record.update(changed)
    return record


class _Base(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.top = self.useFixture(fixtures.TempDir()).path
        self.dir = os.path.join(self.top, HOST)
        os.mkdir(self.dir)
        self.now = 1030.0     # CLOCK_BOOTTIME, 30 s after the last sync

    def put(self, name, content):
        with open(os.path.join(self.dir, name), 'w') as f:
            f.write(content if isinstance(content, str)
                    else json.dumps(content))

    def read(self, **kwargs):
        args = dict(host=HOST, driver='kata', max_age=3600, boot_id=BOOT,
                    boottime=self.now)
        args.update(kwargs)
        return records.read(self.top, **args)


class TestRead(_Base):

    def test_the_records_of_this_host(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record())
        node, found = self.read()
        self.assertEqual(HOST, node['host'])
        self.assertEqual([UUID], [r['uuid'] for r in found])

    def test_a_host_never_synced_is_not_one_without_instances(self):
        self.put(UUID + '.json', _record())
        self.assertRaises(records.Unusable, self.read)

    def test_no_directory_for_this_host(self):
        self.assertRaises(records.Unusable, self.read, host='another')

    def test_a_schema_not_known(self):
        self.put('_node.json', _node(schema=2))
        self.assertRaises(records.Unusable, self.read)

    def test_the_records_of_another_host(self):
        self.put('_node.json', _node(host='node-2.example.com'))
        self.assertRaises(records.Unusable, self.read)

    def test_the_records_of_another_driver(self):
        self.put('_node.json', _node(driver='incus'))
        self.assertRaises(records.Unusable, self.read)

    def test_any_driver_where_none_is_asked_for(self):
        self.put('_node.json', _node(driver='incus'))
        self.assertEqual([], self.read(driver=None)[1])

    def test_records_of_before_a_reboot(self):
        self.put('_node.json', _node(boot_id='of-the-last-boot'))
        self.put(UUID + '.json', _record())
        self.assertRaises(records.Unusable, self.read)

    def test_synced_later_than_now(self):
        self.put('_node.json', _node(synced_boottime=self.now + 1))
        self.assertRaises(records.Unusable, self.read)

    def test_no_time_of_the_last_sync(self):
        self.put('_node.json', _node(synced_boottime=None))
        self.assertRaises(records.Unusable, self.read)

    def test_stale_but_within_the_limit_is_read(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record())
        self.assertEqual(1, len(self.read(boottime=1000.0 + 3600)[1]))

    def test_older_than_the_limit(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record())
        self.assertRaises(records.Unusable, self.read,
                          boottime=1000.0 + 3601)

    def test_one_bad_record_does_not_cost_the_others(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record())
        self.put(OTHER + '.json', '{"schema": 1, "uuid": ')
        self.assertEqual([UUID], [r['uuid'] for r in self.read()[1]])

    def test_a_record_naming_another_instance_than_its_file(self):
        self.put('_node.json', _node())
        self.put(OTHER + '.json', _record())
        self.assertEqual([], self.read()[1])

    def test_a_record_of_another_host(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record(host='node-2.example.com'))
        self.assertEqual([], self.read()[1])

    def test_a_record_of_a_schema_not_known(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record(schema=2))
        self.assertEqual([], self.read()[1])

    def test_files_being_written_are_not_records(self):
        self.put('_node.json', _node())
        self.put('.' + UUID + '.json.tmp', _record())
        self.assertEqual([], self.read()[1])


class TestServer(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.conf = service.prepare_service([], [])

    def test_it_is_described_as_nova_describes_it(self):
        server = records.server_of(_record())
        found = util._get_metadata_from_object(self.conf, server)
        self.assertEqual(UUID, server.id)
        self.assertEqual('p-1', server.tenant_id)
        self.assertEqual('u-1', server.user_id)
        self.assertEqual({
            'display_name': 'web-1',
            'name': 'instance-0000a1b2',
            'instance_id': UUID,
            'instance_type': 'm1.small',
            'host': hashlib.sha224(('p-1' + HOST).encode()).hexdigest(),
            'instance_host': HOST,
            'flavor': _record()['flavor'],
            'status': 'active',
            'state': 'active',
            'task_state': None,
            'image': {'id': 'i-1'},
            'image_ref': 'i-1',
            'image_ref_url': None,
            'image_meta': {'base_image_ref': 'i-1', 'disk_format': 'raw'},
            'architecture': None,
            'OS-EXT-AZ:availability_zone': 'nova',
            'kernel_id': '',
            'os_type': None,
            'ramdisk_id': '',
            'reservation_id': 'r-1',
            'vcpus': 1, 'memory_mb': 2048, 'disk_gb': 20,
            'ephemeral_gb': 0, 'root_gb': 20,
            'user_metadata': {'server_group': 'g-1'},
        }, found)

    def test_the_name_an_inspector_finds_it_by(self):
        server = records.server_of(_record())
        self.assertEqual('instance-0000a1b2', util.instance_name(server))
        self.assertEqual(
            '/dev/vda',
            getattr(server, 'OS-EXT-SRV-ATTR:root_device_name'))

    def test_booted_from_a_volume(self):
        server = records.server_of(_record(image_ref=None, image_meta={}))
        found = util._get_metadata_from_object(self.conf, server)
        self.assertIsNone(found['image'])
        self.assertIsNone(found['image_ref'])

    def test_status_is_what_the_api_says_of_the_state(self):
        for state, status in (('active', 'ACTIVE'), ('stopped', 'SHUTOFF'),
                              ('building', 'BUILD'), ('paused', 'PAUSED'),
                              ('suspended', 'SUSPENDED'),
                              ('rescued', 'RESCUE'),
                              ('resized', 'VERIFY_RESIZE'),
                              ('shelved', 'SHELVED'),
                              ('error', 'ERROR'),
                              ('something new', 'UNKNOWN')):
            self.assertEqual(
                status, records.server_of(_record(vm_state=state)).status)


class TestDiscovery(_Base):

    def setUp(self):
        super().setUp()
        self.conf = service.prepare_service([], [])
        self.conf.set_override('host', HOST)
        self.conf.set_override('hypervisor_inspector', 'kata')
        self.conf.set_override('instance_discovery_method', 'node_records',
                               group='compute')
        self.conf.set_override('record_dir', self.top, group='compute')
        self.useFixture(fixtures.MockPatchObject(
            records, 'boot_id', return_value=BOOT))
        self.useFixture(fixtures.MockPatchObject(
            records, 'boottime', side_effect=lambda: self.now))
        self.manager = mock.Mock()
        nova = self.useFixture(fixtures.MockPatch(
            'ceilometer.nova_client.Client')).mock
        self.nova = nova

    def discover(self):
        return list(discovery.InstanceDiscovery(self.conf).discover(
            self.manager))

    def test_instances_come_from_the_records_and_nova_is_not_asked(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record())
        found = self.discover()
        self.assertEqual([UUID], [s.id for s in found])
        self.nova.assert_not_called()

    def test_one_in_error_or_deleted_is_left_out(self):
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record(vm_state='error'))
        self.put(OTHER + '.json', _record(uuid=OTHER, vm_state='deleted'))
        self.assertEqual([], self.discover())

    def test_nothing_of_a_host_whose_records_cannot_be_used(self):
        self.put('_node.json', _node(boot_id='of-the-last-boot'))
        self.put(UUID + '.json', _record())
        self.assertEqual([], self.discover())

    def test_nothing_once_the_last_sync_is_older_than_the_limit(self):
        self.conf.set_override('record_max_age', 120, group='compute')
        self.put('_node.json', _node())
        self.put(UUID + '.json', _record())
        self.now = 1000.0 + 121
        self.assertEqual([], self.discover())

    def test_the_heartbeats_say_when_it_read_and_when_nova_synced(self):
        self.put('_node.json', _node())
        self.discover()
        said = {c.args[0]: c.args[1]
                for c in self.manager.heartbeat.call_args_list}
        self.assertEqual({'nova.records.read.' + HOST,
                          'nova.records.synced.' + HOST,
                          'nova.records.full_synced.' + HOST}, set(said))
        self.assertEqual('2026-12-30T04:00:12.345678+00:00',
                         said['nova.records.synced.' + HOST])
        self.assertEqual('2026-12-30T03:17:40.123456+00:00',
                         said['nova.records.full_synced.' + HOST])

    def test_no_heartbeat_of_records_that_cannot_be_used(self):
        self.discover()
        self.manager.heartbeat.assert_not_called()

    def test_no_directory_named(self):
        self.conf.set_override('record_dir', None, group='compute')
        self.assertEqual([], self.discover())
