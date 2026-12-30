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
"""What Zun holds on a node, read from the records zun-compute leaves."""

import json
import os
import tomllib
from unittest import mock

import fixtures
from oslotest import base

from ceilometer.container import records
from ceilometer.container import zun
from ceilometer import service

C1 = '11111111-1111-4111-8111-111111111111'
C2 = '22222222-2222-4222-8222-222222222222'
CAP = '33333333-3333-4333-8333-333333333333'
NOW = '2026-12-29T10:00:00+00:00'


def _record(uuid, kind='container', **kw):
    record = {
        'schema': 1, 'recorded_at': '2026-12-29T09:00:00+00:00',
        'uuid': uuid, 'container_type': kind, 'name': 'n-' + uuid[:4],
        'project_id': 'p-1', 'user_id': 'u-1', 'host': 'node-1',
        'image': 'img', 'runtime': 'kata-qemu', 'status': 'Running',
        'started_at': '2026-12-29T08:00:00+00:00',
        'allocation': {'cpu': 1.0, 'memory_mb': 512, 'disk_gb': 10},
        'allocation_counts': True,
        'labels': {'metering.server_group': 'web'},
    }
    record.update(kw)
    return record


class RecordsTest(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.dir = self.useFixture(fixtures.TempDir()).path
        self.conf = service.prepare_service([], [])
        self.conf.set_override('record_dir', self.dir, group='zun')
        self.useFixture(fixtures.MockPatch(
            'oslo_utils.timeutils.utcnow',
            return_value=mock.Mock(isoformat=lambda: NOW)))
        self._write('_node.json', {
            'schema': 1, 'host': 'node-1', 'interval': 60,
            'synced_at': '2026-12-29T09:59:30+00:00'})
        self.manager = mock.Mock()

    def _write(self, name, content):
        with open(os.path.join(self.dir, name), 'w') as f:
            f.write(content if isinstance(content, str)
                    else json.dumps(content))

    def _put(self, *recs):
        for rec in recs:
            self._write(rec['uuid'] + '.json', rec)

    def _resources(self, cls, param=None):
        return cls(self.conf).discover(self.manager, param)

    def _samples(self, cls, cache=None, param=None):
        resources = self._resources(
            {'container': records.ContainerRecordsDiscovery,
             'capsule': records.CapsuleRecordsDiscovery}[cls.KIND], param)
        return list(cls(self.conf).get_samples(
            self.manager, {} if cache is None else cache, resources))

    def _beats(self):
        return {c.args[0]: c.args[1]
                for c in self.manager.heartbeat.call_args_list}

    def test_what_is_held_is_sampled_at_the_time_it_was_read(self):
        self._put(_record(C1))

        for cls, volume, unit in (
                (records.ContainerCpuRecordPollster, 1.0, 'vcpu'),
                (records.ContainerMemoryRecordPollster, 512, 'MB'),
                (records.ContainerDiskRecordPollster, 10, 'GB')):
            (s,) = self._samples(cls)
            self.assertEqual(
                ('container.' + cls.METER, volume, unit, C1, 'p-1', 'u-1',
                 NOW),
                (s.name, s.volume, s.unit, s.resource_id, s.project_id,
                 s.user_id, s.timestamp))

    def test_the_same_metadata_as_the_api_gives(self):
        """Or the two would rewrite the resource in turn while both run."""
        rec = _record(C1)
        self._put(rec)

        (s,) = self._samples(records.ContainerCpuRecordPollster)

        entry = {k: v for k, v in rec.items()
                 if k not in ('schema', 'recorded_at')}
        self.assertEqual(zun.metadata(self.conf, entry), s.resource_metadata)
        self.assertNotIn('schema', s.resource_metadata)
        self.assertNotIn('recorded_at', s.resource_metadata)

    def test_what_does_not_count_is_not_sampled(self):
        self._put(_record(C1, allocation_counts=False), _record(C2))

        samples = self._samples(records.ContainerCpuRecordPollster)

        self.assertEqual([C2], [s.resource_id for s in samples])

    def test_each_kind_reads_only_its_own(self):
        self._put(_record(C1), _record(CAP, 'capsule', children=[C2]))

        (c,) = self._samples(records.ContainerCpuRecordPollster)
        (cap,) = self._samples(records.CapsuleCpuRecordPollster)

        self.assertEqual((C1, 'container.cpu'), (c.resource_id, c.name))
        self.assertEqual((CAP, 'capsule.cpu'), (cap.resource_id, cap.name))
        self.assertEqual([C2], cap.resource_metadata['children'])

    def test_a_label_narrows_what_is_read(self):
        self._put(_record(C1, labels={'metering.autoscale': '1'}),
                  _record(C2))

        samples = self._samples(records.ContainerCpuRecordPollster,
                                param='label=metering.autoscale')

        self.assertEqual([C1], [s.resource_id for s in samples])

    def _skipped(self, name, content):
        self._put(_record(C1))
        self._write(name, content)
        with mock.patch.object(records.LOG, 'warning') as warning:
            samples = self._samples(records.ContainerCpuRecordPollster)
        self.assertEqual([C1], [s.resource_id for s in samples])
        return warning

    def test_a_file_being_written_is_not_read(self):
        warning = self._skipped('.%s.json.tmp' % C2, '{"uuid": ')
        warning.assert_not_called()

    def test_a_file_not_named_for_an_object_is_not_read(self):
        warning = self._skipped('notes.json', _record(C2))
        warning.assert_not_called()

    def test_a_record_that_does_not_parse_is_skipped_and_named(self):
        warning = self._skipped(C2 + '.json', '{"uuid": ')
        self.assertIn(C2, str(warning.call_args))

    def test_an_empty_record_is_skipped_and_named(self):
        warning = self._skipped(C2 + '.json', '')
        self.assertIn(C2, str(warning.call_args))

    def test_a_record_that_is_not_an_object_is_skipped(self):
        warning = self._skipped(C2 + '.json', '[]')
        self.assertIn(C2, str(warning.call_args))

    def test_a_schema_not_known_is_not_guessed_at(self):
        warning = self._skipped(C2 + '.json', _record(C2, schema=2))
        self.assertIn(C2, str(warning.call_args))

    def test_a_record_naming_another_object_is_skipped(self):
        warning = self._skipped(C2 + '.json', _record(C1, name='other'))
        self.assertIn(C2, str(warning.call_args))

    def test_a_record_of_another_host_is_skipped(self):
        warning = self._skipped(C2 + '.json', _record(C2, host='node-2'))
        self.assertIn('node-2', str(warning.call_args))

    def test_a_warning_is_given_once_a_cycle_not_once_a_meter(self):
        self._put(_record(C1))
        self._write(C2 + '.json', '')
        cache = {}
        with mock.patch.object(records.LOG, 'warning') as warning:
            for cls in (records.ContainerCpuRecordPollster,
                        records.ContainerMemoryRecordPollster,
                        records.ContainerDiskRecordPollster):
                self._samples(cls, cache=cache)
        self.assertEqual(1, warning.call_count)

    def test_a_node_never_reconciled_reports_nothing(self):
        """No _node.json: nothing says whose records these are."""
        self._put(_record(C1))
        os.unlink(os.path.join(self.dir, '_node.json'))

        with mock.patch.object(records.LOG, 'warning') as warning:
            samples = self._samples(records.ContainerCpuRecordPollster)

        self.assertEqual([], samples)
        self.assertIn('_node.json', str(warning.call_args))
        self.assertEqual({}, self._beats())

    def test_a_node_file_of_a_schema_not_known_reports_nothing(self):
        self._put(_record(C1))
        self._write('_node.json', {'schema': 2, 'host': 'node-1'})

        with mock.patch.object(records.LOG, 'warning'):
            self.assertEqual(
                [], self._samples(records.ContainerCpuRecordPollster))

    def test_a_directory_that_cannot_be_read_reports_nothing(self):
        self.conf.set_override('record_dir', self.dir + '/absent',
                               group='zun')

        with mock.patch.object(records.LOG, 'warning') as warning:
            samples = self._samples(records.ContainerCpuRecordPollster)

        self.assertEqual([], samples)
        self.assertIn('absent', str(warning.call_args))
        self.assertEqual({}, self._beats())

    def test_a_stale_reconcile_still_reports(self):
        """What is held stays held while zun-compute is down."""
        self._put(_record(C1))
        self._write('_node.json', {
            'schema': 1, 'host': 'node-1', 'interval': 60,
            'synced_at': '2026-12-01T00:00:00+00:00'})

        samples = self._samples(records.ContainerCpuRecordPollster)

        self.assertEqual([C1], [s.resource_id for s in samples])

    def test_the_heartbeat_tells_reading_from_reconciling(self):
        """Read now; reconciled when zun-compute last said so."""
        self._put(_record(C1))
        cache = {}

        self._samples(records.ContainerCpuRecordPollster, cache=cache)
        self._samples(records.ContainerMemoryRecordPollster, cache=cache)

        self.assertEqual(
            {'zun.records.read.node-1': NOW,
             'zun.records.synced.node-1': '2026-12-29T09:59:30+00:00'},
            self._beats())
        self.assertEqual(2, self.manager.heartbeat.call_count)

    def test_no_directory_configured_is_nothing_to_poll(self):
        self.conf.set_override('record_dir', None, group='zun')

        self.assertEqual(
            [], self._resources(records.ContainerRecordsDiscovery))

    def test_it_asks_nothing_of_keystone(self):
        self.assertIsNone(records.ContainerRecordsDiscovery
                          .KEYSTONE_REQUIRED_FOR_SERVICE)

    def test_only_what_is_held_is_registered_and_under_the_same_names(self):
        """Usage needs the runtime; a record cannot give it."""
        with open('pyproject.toml', 'rb') as f:
            eps = tomllib.load(f)['project']['entry-points']
        polls = eps['ceilometer.poll.zun']
        self.assertEqual(
            {'container.cpu', 'container.memory', 'container.disk',
             'capsule.cpu', 'capsule.memory', 'capsule.disk'}, set(polls))
        for name, target in polls.items():
            module, cls = target.split(':')
            self.assertEqual('ceilometer.container.records', module)
            cls = getattr(records, cls)
            self.assertEqual(name, '%s.%s' % (
                zun.KINDS[cls.KIND]['prefix'], cls.METER))
            # the same name as in the central namespace, so the same
            # polling.yaml entry selects either
            self.assertIn(name, eps['ceilometer.poll.central'])
        self.assertEqual(
            {'zun_container_records':
             'ceilometer.container.records:ContainerRecordsDiscovery',
             'zun_capsule_records':
             'ceilometer.container.records:CapsuleRecordsDiscovery'},
            dict(eps['ceilometer.discover.zun']))
