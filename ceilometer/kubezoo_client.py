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
"""A client for kubemeter's stats API.

kubezoo tenants run pods on a shared Kubernetes cluster. Which of those pods
a tenant is billed for, which Keystone project it belongs to and how big it
is are decided by kubemeter (github.com/fivetime/kubemeter), beside the
kubezoo code that owns those rules; this asks it, the way the Zun pollsters
ask zun-api for a host's stats rather than reading the runtime.

The cloud's own services run pods for tenants too: the workers of a function
service, say. Another kubemeter, given those services' namespaces, answers
for them with the same API, and is configured in a group of its own.

Not a Keystone service: kubemeter runs in the Kubernetes cluster whose pods
it meters and is reached by URL with a bearer token.
"""

from urllib import parse

from oslo_config import cfg
import requests


def _opts(whose):
    return [
        cfg.StrOpt('stats_endpoint',
                   help='Base URL of the stats API of the kubemeter that '
                        'meters %s, e.g. http://kubemeter.example.svc:8090. '
                        'Unset, these pods are not polled.' % whose),
        cfg.StrOpt('stats_token_file',
                   help='File holding the bearer token the stats API '
                        'requires.'),
        cfg.StrOpt('stats_ca_file',
                   help='CA bundle to verify an https stats endpoint with.'),
        cfg.IntOpt('stats_timeout', default=10, min=1,
                   help='Seconds to wait for one answer.'),
    ]


OPTS = _opts('kubezoo tenants\' pods')
PLATFORM_OPTS = _opts('the pods platform services run for tenants')

#: The Gnocchi resource type of the pods each configuration group asks for.
RESOURCE_TYPES = {'kubezoo': 'k8s_pod', 'k8s_platform': 'k8s_platform_pod'}


class Client:
    """Reads the real nodes and the billed pods on them."""

    def __init__(self, conf, group='kubezoo'):
        opts = conf[group]
        if not opts.stats_endpoint:
            raise ValueError('[%s] stats_endpoint is not set' % group)
        self.endpoint = opts.stats_endpoint.rstrip('/')
        self.timeout = opts.stats_timeout
        self.session = requests.Session()
        if opts.stats_token_file:
            with open(opts.stats_token_file) as f:
                token = f.read().strip()
            self.session.headers['Authorization'] = 'Bearer ' + token
        if opts.stats_ca_file:
            self.session.verify = opts.stats_ca_file

    def _get(self, path):
        resp = self.session.get(self.endpoint + path, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    def nodes(self):
        """The names of the real nodes -- not the capsule plane's."""
        return self._get('/v1/nodes').get('nodes') or []

    def node_pods(self, node):
        """One node's billed pods, read now.

        Answers {'node', 'sampled_at', 'results': [...],
        'unavailable': [...]}.
        """
        return self._get('/v1/nodes/%s/pods' % parse.quote(node, safe=''))

    def pods(self):
        """Every pod metered that exists or was deleted lately.

        Answers [{'pod_uid', 'billing', 'ended_at'?}].
        """
        return self._get('/v1/pods').get('pods') or []
