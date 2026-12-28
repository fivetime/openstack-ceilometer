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
"""What ceilometer-upgrade does to Gnocchi's resource types."""

import copy
from unittest import mock

from gnocchiclient import exceptions as gnocchi_exc
from oslotest import base

from ceilometer import gnocchi_client


class _Types:
    """Gnocchi's resource types, as far as an upgrade uses them."""

    def __init__(self):
        self.types = {}
        self.updates = []

    def get(self, name):
        if name not in self.types:
            raise gnocchi_exc.ResourceTypeNotFound()
        return {'name': name, 'attributes': self.types[name]}

    def create(self, resource_type):
        self.types[resource_type['name']] = {
            name: {k: v for k, v in value.items() if k != 'options'}
            for name, value in resource_type['attributes'].items()}

    def update(self, name, operations):
        self.updates.append((name, operations))
        for op in operations:
            attribute = op['path'].replace('/attributes/', '')
            if op['op'] == 'remove':
                del self.types[name][attribute]
            else:
                self.types[name][attribute] = {
                    k: v for k, v in op['value'].items() if k != 'options'}


class UpgradeResourceTypesTest(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.types = _Types()
        client = mock.Mock(resource_type=self.types)
        client.build.get.return_value = '4.7.1'
        patch = mock.patch.object(gnocchi_client, 'get_gnocchiclient',
                                  return_value=client)
        patch.start()
        self.addCleanup(patch.stop)

    def test_an_attribute_no_longer_reported_is_removed(self):
        gnocchi_client.upgrade_resource_types(mock.Mock())
        fresh = copy.deepcopy(self.types.types)
        self.assertNotIn('platform_workload', fresh['k8s_pod'])

        self.types.types['k8s_pod']['platform_workload'] = {
            'type': 'string', 'min_length': 0, 'max_length': 255,
            'required': False}
        gnocchi_client.upgrade_resource_types(mock.Mock())

        self.assertEqual(fresh, self.types.types)

    def test_a_removed_attribute_is_removed_once(self):
        gnocchi_client.upgrade_resource_types(mock.Mock())
        self.types.updates.clear()
        gnocchi_client.upgrade_resource_types(mock.Mock())
        self.assertNotIn('k8s_pod', [name for name, _ in self.types.updates])
