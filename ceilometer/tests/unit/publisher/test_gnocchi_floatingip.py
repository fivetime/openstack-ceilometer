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
from ceilometer.publisher import gnocchi
from ceilometer import service
from ceilometer.tests import base

FIP_ID = '11111111-2222-4333-8444-555555555555'
OWNER = '00000000000000000000000000000002'
CALLER = '00000000000000000000000000000001'


def notification(operation, **payload):
    return {
        'event_type': 'floatingip.%s' % operation,
        'metadata': {'message_id': 'dae6f69c-00e0-41c0-b371-41ec3b7f4451',
                     'timestamp': '2027-01-01 15:26:30.123456'},
        'publisher_id': 'network.neutron-server',
        # A service, such as a load balancer controller, makes the request.
        'ctxt': {'tenant_id': CALLER, 'user_id': 'controller'},
        'payload': dict({
            'floatingip': {
                'id': FIP_ID,
                'project_id': OWNER,
                'tenant_id': OWNER,
                'floating_ip_address': '203.0.113.254',
                'status': 'DOWN',
            }}, **payload)}


class TestFloatingIPResource(base.BaseTestCase):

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

    def test_starts_when_created_and_belongs_to_its_owner(self):
        self.publish('create.end')
        self.gnocchi.resource.create.assert_called_once_with(
            'network',
            {'id': FIP_ID,
             'project_id': OWNER,
             'started_at': '2027-01-01T15:26:30.123456'})

    def test_request_to_create_creates_nothing(self):
        self.publish('create.start')
        self.gnocchi.resource.create.assert_not_called()

    def test_delete_event_only_ends_the_resource(self):
        self.publish('delete.end', floatingip_id=FIP_ID)
        self.gnocchi.resource.create.assert_not_called()
        self.gnocchi.resource.update.assert_called_once_with(
            'network', FIP_ID, {'ended_at': mock.ANY})
