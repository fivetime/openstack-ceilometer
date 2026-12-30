#
# Copyright 2014 OpenStack Foundation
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

import sys

from oslo_config import cfg
from oslo_log import log
import tenacity

from ceilometer import service

LOG = log.getLogger(__name__)


def upgrade():
    conf = cfg.ConfigOpts()
    conf.register_cli_opts([
        cfg.BoolOpt('skip-gnocchi-resource-types',
                    help='Skip gnocchi resource-types upgrade.',
                    default=False),
        cfg.IntOpt('retry',
                   min=0,
                   help='Number of times to retry on failure. '
                   'Default is to retry forever.'),
    ])

    service.prepare_service(conf=conf)
    if conf.skip_gnocchi_resource_types:
        LOG.info("Skipping Gnocchi resource types upgrade")
    else:
        LOG.debug("Upgrading Gnocchi resource types")
        from ceilometer import gnocchi_client
        from gnocchiclient import exceptions
        if conf.retry is None:
            stop = tenacity.stop_never
        else:
            stop = tenacity.stop_after_attempt(conf.retry)
        tenacity.Retrying(
            stop=stop,
            retry=tenacity.retry_if_exception_type((
                exceptions.ConnectionFailure,
                exceptions.UnknownConnectionError,
                exceptions.ConnectionTimeout,
                exceptions.SSLError,
            ))
        )(gnocchi_client.upgrade_resource_types, conf)


def zun_reconcile():
    """End the Gnocchi resources of Zun objects that no longer exist."""
    from ceilometer.container import reconcile
    conf = cfg.ConfigOpts()
    conf.register_cli_opts([
        cfg.BoolOpt('dry-run', default=False,
                    help='List what would be ended without ending it.'),
        cfg.IntOpt('max-gone', default=reconcile.MAX_GONE, min=0,
                   help='If more resources than this are missing from Zun, '
                        'end none of them and fail.'),
        cfg.BoolOpt('force', default=False,
                    help='End them however many they are. For a person who '
                         'has checked that they are really gone.'),
    ])
    service.prepare_service(conf=conf)
    from ceilometer import gnocchi_client
    from ceilometer import zun_client
    try:
        ended = reconcile.reconcile(zun_client.Client(conf),
                                    gnocchi_client.get_gnocchiclient(conf),
                                    dry_run=conf.dry_run,
                                    max_gone=conf.max_gone, force=conf.force)
    except reconcile.Incomplete as exc:
        LOG.info('%d Zun resource(s) ended', len(exc.ended))
        LOG.error('%s', exc)
        sys.exit(1)
    except reconcile.Unreliable as exc:
        LOG.error('%s', exc)
        sys.exit(1)
    LOG.info('%(n)d Zun resource(s) %(verb)s', {
        'n': len(ended),
        'verb': 'would be ended' if conf.dry_run else 'ended'})


def kubezoo_reconcile():
    """End the Gnocchi resources of Kubernetes pods no longer billed."""
    from ceilometer.kubezoo import reconcile
    from ceilometer import kubezoo_client
    conf = cfg.ConfigOpts()
    conf.register_cli_opts([
        cfg.BoolOpt('dry-run', default=False,
                    help='List what would be ended without ending it.'),
        cfg.StrOpt('source', default='kubezoo',
                   choices=sorted(kubezoo_client.RESOURCE_TYPES),
                   help='Whose pods: the configuration group naming the '
                        'stats API to ask.'),
        cfg.IntOpt('max-gone', default=reconcile.MAX_GONE, min=0,
                   help='If more resources than this have no pod any more, '
                        'end none of them and fail.'),
        cfg.BoolOpt('force', default=False,
                    help='End them however many they are. For a person who '
                         'has checked that the pods are really gone.'),
    ])
    service.prepare_service(conf=conf)
    from ceilometer import gnocchi_client
    resource_type = kubezoo_client.RESOURCE_TYPES[conf.source]
    try:
        ended = reconcile.reconcile(kubezoo_client.Client(conf, conf.source),
                                    gnocchi_client.get_gnocchiclient(conf),
                                    resource_type=resource_type,
                                    dry_run=conf.dry_run,
                                    max_gone=conf.max_gone, force=conf.force)
    except reconcile.Incomplete as exc:
        LOG.info('%(n)d %(type)s resource(s) ended',
                 {'n': len(exc.ended), 'type': resource_type})
        LOG.error('%s', exc)
        sys.exit(1)
    LOG.info('%(n)d %(type)s resource(s) %(verb)s', {
        'n': len(ended), 'type': resource_type,
        'verb': 'would be ended' if conf.dry_run else 'ended'})
