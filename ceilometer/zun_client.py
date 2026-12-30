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
"""A small client for the parts of Zun's API that metering reads.

openstacksdk knows Zun's service type but has no proxy for it, so this
speaks to the API through a keystoneauth adapter. It asks for API 1.56,
the first version with a whole host's readings in one call.
"""

from keystoneauth1 import adapter
from oslo_config import cfg

from ceilometer import keystone_client

SERVICE_OPTS = [
    cfg.StrOpt('zun',
               default='container',
               help='Zun service type.'),
]

#: The first Zun API version with GET /v1/hosts/{host}/stats.
API_VERSION = '1.56'

#: The first with ``fields`` on the lists of containers and capsules, and
#: the columns reconciling needs beside the uuid, which is always given.
FIELDS_VERSION = '1.82'
FIELDS = 'project_id'

#: Objects asked for in one page; Zun's own limit may make it fewer.
PAGE = 1000


class Client:
    """Reads Zun's hosts and what runs on them."""

    def __init__(self, conf):
        creds = conf.service_credentials
        self.api = adapter.Adapter(
            session=keystone_client.get_session(conf),
            service_type=conf.service_types.zun,
            interface=creds.interface,
            region_name=creds.region_name,
            default_microversion=API_VERSION)
        self._prefix = None
        # Whether Zun lists only the columns asked for; None until asked.
        self._fields = None

    def _url(self, path):
        """A path under Zun's v1 API, however its endpoint was registered.

        Zun registers its endpoint with the version in it (``.../v1``);
        an endpoint registered without it still works.
        """
        if self._prefix is None:
            endpoint = (self.api.get_endpoint() or '').rstrip('/')
            self._prefix = '' if endpoint.endswith('/v1') else 'v1/'
        return self._prefix + path

    def hosts(self):
        """The name of every Zun compute host, following the pages."""
        names, marker = [], None
        while True:
            params = {'marker': marker} if marker else {}
            page = self.api.get(self._url('hosts'), params=params).json()
            hosts = page.get('hosts') or []
            names.extend(h['hostname'] for h in hosts if h.get('hostname'))
            if not page.get('next') or not hosts:
                return names
            marker = hosts[-1]['uuid']

    def host_stats(self, host, kinds, label=None):
        """One host's objects of these kinds, read now.

        Answers {'host', 'results': [...], 'unavailable': [...]}; see
        Zun's GET /v1/hosts/{host}/stats.
        """
        params = {'type': ','.join(kinds)}
        if label:
            params['label'] = label
        return self.api.get(self._url('hosts/%s/stats' % host),
                            params=params).json()

    def _everything(self, what):
        """Every object of this kind in Zun's database, of every project.

        Only its uuid and project where Zun can list just those (1.82): a
        whole object costs Zun a row and, for a capsule, a query for its
        containers, and there may be a million. A Zun that has not that
        version answers 406 and is asked for whole objects instead.

        Raises if any page fails or is not a list: part of a list would
        make what is on the missing pages look deleted.
        """
        objects, marker = [], None
        while True:
            params = {'all_projects': 1, 'limit': PAGE}
            if marker:
                params['marker'] = marker
            if self._fields is not False:
                response = self.api.get(
                    self._url(what), params=dict(params, fields=FIELDS),
                    microversion=FIELDS_VERSION, raise_exc=False)
                if response.status_code == 406 and self._fields is None:
                    self._fields = False
                    continue
                self._fields = True
            else:
                response = self.api.get(self._url(what), params=params,
                                        raise_exc=False)
            if response.status_code != 200:
                raise RuntimeError('Zun answered %s listing %s' % (
                    response.status_code, what))
            page = response.json()
            if not isinstance(page.get(what), list):
                raise ValueError('Zun answered for %s without a list' % what)
            objects.extend(page[what])
            if not page.get('next') or not page[what]:
                return objects
            marker = page[what][-1]['uuid']

    def containers(self):
        """Every standalone container, whatever its status or project."""
        return self._everything('containers')

    def capsules(self):
        """Every capsule, whatever its status or project."""
        return self._everything('capsules')

    def exists(self, kind, uuid):
        """Whether Zun has this object: False only if it says not found.

        Zun also answers not found for what the asker may not see; the
        caller has to know these credentials see every project.
        """
        params = {'all_projects': 1} if kind == 'container' else None
        response = self.api.get(self._url('%ss/%s' % (kind, uuid)),
                                params=params, raise_exc=False)
        if response.status_code == 404:
            return False
        if response.status_code != 200:
            raise RuntimeError('Zun answered %s for %s %s' % (
                response.status_code, kind, uuid))
        return True

    def project_id(self):
        """The project these credentials are scoped to."""
        return self.api.session.get_project_id()
