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
"""The records a service keeps on its node for a collector beside it.

A directory holds one ``<uuid>.json`` for each thing the node holds and
``_node.json``, written once the service has compared the directory with
its database: the host the records are of, and when. Zun's and Nova's are
laid out alike, and are read here the same way.
"""

import json
import os
import re

from oslo_log import log

LOG = log.getLogger(__name__)

SCHEMA = 1
NODE_FILE = '_node.json'

_RECORD = re.compile(
    r'^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})'
    r'\.json$')


def load(path):
    """What one file says, if it is of the layout known here."""
    with open(path) as f:
        content = json.load(f)
    if not isinstance(content, dict):
        raise ValueError('not an object')
    if content.get('schema') != SCHEMA:
        raise ValueError('schema %r is not known' % (content.get('schema'),))
    return content


def node(path):
    """What ``_node.json`` of the directory says; it names a host."""
    found = load(os.path.join(path, NODE_FILE))
    if not found.get('host'):
        raise ValueError('%s names no host' % NODE_FILE)
    return found


def trusted(path, host, whose, logger=LOG):
    """Every record of the directory that can be trusted, as written.

    One that cannot -- unparsable, of a layout not known, not naming what
    its file is named for, or of another host -- is skipped and named in a
    warning of ``logger``, never guessed at.
    """
    found = []
    for name in sorted(os.listdir(path)):
        match = _RECORD.match(name)
        if not match:
            continue    # _node.json, a file being written, anything else
        try:
            record = load(os.path.join(path, name))
            if record.get('uuid') != match.group(1):
                raise ValueError('it names %r' % (record.get('uuid'),))
            if record.get('host') != host:
                raise ValueError('it is of host %r, not %r' % (
                    record.get('host'), host))
        except FileNotFoundError:
            continue    # deleted since the directory was listed
        except (OSError, ValueError) as exc:
            logger.warning('%(whose)s record %(name)s in %(path)s is skipped: '
                           '%(err)s', {'whose': whose, 'name': name,
                                       'path': path, 'err': exc})
            continue
        found.append(record)
    return found
