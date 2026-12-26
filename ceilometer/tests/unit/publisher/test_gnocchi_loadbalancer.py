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
"""Load balancers from Octavia's notifications to Gnocchi's resources."""

from unittest import mock

from oslo_utils import netutils
from stevedore import extension

from ceilometer.event import converter
from ceilometer import gnocchi_client
from ceilometer.load_balancer import octavia
from ceilometer.publisher import gnocchi
from ceilometer import service
from ceilometer.tests import base
from ceilometer.tests.unit import fakes

LB_ID = 'c2f1a1b4-1c55-4d0c-8d53-6f3f0b8f9a11'
SMALL = '8f06f289-f9e4-4d98-9b81-cd808a8afcf8'
LARGE = '02b3d1ae-194a-4dbf-94b7-a902ee338f5a'


def notification(operation, **payload):
    return {
        'event_type': 'octavia.loadbalancer.%s' % operation,
        'metadata': {'message_id': 'dae6f69c-00e0-41c0-b371-41ec3b7f4451',
                     'timestamp': '2026-12-26 01:21:56.123456'},
        'publisher_id': 'octavia.driver_agent',
        'payload': dict({
            'id': LB_ID,
            'loadbalancer_id': LB_ID,
            'project_id': 'b6f3d6a2a3c04e4b9f1c1f5b9b0f0c11',
            'name': 'web',
            'description': '',
            'admin_state_up': True,
            'availability_zone': None,
            'flavor_id': SMALL,
            'provider': 'incus',
            'vip_address': '10.0.0.7',
        }, **payload)}


class TestLoadBalancerResource(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.CONF = service.prepare_service([], [])
        self.converter = converter.setup_events(
            self.CONF,
            extension.ExtensionManager('ceilometer.event.trait_plugin'))
        for name in ('ceilometer.keystone_client.get_client',
                     'ceilometer.gnocchi_client.get_gnocchiclient'):
            patcher = mock.patch(name)
            self.gnocchi = patcher.start().return_value
            self.addCleanup(patcher.stop)
        self.publisher = gnocchi.GnocchiPublisher(
            self.CONF, netutils.urlsplit('gnocchi://'))

    def publish(self, operation, **payload):
        self.publisher.publish_events([self.converter.to_event(
            'info', notification(operation, **payload))])

    def test_create_event(self):
        self.publish('create.end')
        self.gnocchi.resource.create.assert_called_once_with(
            'loadbalancer',
            {'id': LB_ID,
             'project_id': 'b6f3d6a2a3c04e4b9f1c1f5b9b0f0c11',
             'name': 'web',
             'vip_address': '10.0.0.7',
             'provider': 'incus',
             'flavor_id': SMALL,
             'started_at': mock.ANY})

    def test_create_event_without_a_flavor(self):
        self.publish('create.end', provider='ovn', flavor_id=None)
        self.assertNotIn('flavor_id',
                         self.gnocchi.resource.create.call_args.args[1])

    def test_resize_event(self):
        self.publish('update.end', flavor_id=LARGE)
        self.gnocchi.resource.update.assert_called_once_with(
            'loadbalancer', LB_ID,
            {'project_id': 'b6f3d6a2a3c04e4b9f1c1f5b9b0f0c11',
             'name': 'web',
             'vip_address': '10.0.0.7',
             'provider': 'incus',
             'flavor_id': LARGE})

    def test_failed_resize_event_is_not_an_update(self):
        self.publish('update.error')
        self.gnocchi.resource.update.assert_not_called()

    def test_delete_event_only_ends_the_resource(self):
        self.publish('delete.end')
        self.gnocchi.resource.update.assert_called_once_with(
            'loadbalancer', LB_ID, {'ended_at': mock.ANY})

    def test_polled_flavor(self):
        lbs = fakes.FakeSDKOctaviaClient.default_load_balancers
        definition = self.publisher.metric_map['loadbalancer.operating']
        for sample, lb in zip(
                octavia.LoadBalancerOperatingStatusPollster(
                    self.CONF).get_samples(None, {}, lbs), lbs, strict=True):
            self.assertEqual(
                lb.flavor_id,
                definition.sample_attributes(sample).get('flavor_id'))

    def _upgrade(self, attributes):
        self.gnocchi.build.get.return_value = '4.7.0'
        types = {'loadbalancer': {'attributes': attributes}}
        self.gnocchi.resource_type.get.side_effect = (
            lambda name: types.get(name, mock.MagicMock()))
        with mock.patch.object(
                gnocchi_client, 'resources_update_operations',
                [op for op in gnocchi_client.resources_update_operations
                 if op['resource_type'] == 'loadbalancer']):
            gnocchi_client.upgrade_resource_types(self.CONF)
        return self.gnocchi.resource_type.update

    def test_upgrade_adds_the_flavor_once(self):
        created = next(
            op['data'][0]['attributes']
            for op in gnocchi_client.resources_update_operations
            if op['resource_type'] == 'loadbalancer')
        self._upgrade(created).assert_not_called()

        old = {k: v for k, v in created.items() if k != 'flavor_id'}
        self._upgrade(old).assert_called_once_with('loadbalancer', [
            {'op': 'add', 'path': '/attributes/flavor_id',
             'value': created['flavor_id']}])
