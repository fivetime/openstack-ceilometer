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
"""A Zun object whose delete event was lost still ends, when last seen."""

import datetime
from unittest import mock

from oslotest import base

from ceilometer.container import reconcile

NOW = datetime.datetime(2026, 10, 17, 12, 0, tzinfo=datetime.UTC)
OLD = '2026-10-17T08:00:00+00:00'


def _resource(rid, host='node-1', started=OLD, metrics=None):
    return {'id': rid, 'host': host, 'started_at': started,
            'metrics': metrics if metrics is not None else {'cpu': 'm-' + rid}}


class ReconcileTest(base.BaseTestCase):

    def setUp(self):
        super().setUp()
        self.zun = mock.Mock()
        self.zun.project_id.return_value = 'service'
        self.containers = [{'uuid': 'alive', 'project_id': 'p-1'}]
        self.capsules = [{'uuid': 'cap-alive', 'project_id': 'p-2'}]
        self.zun.containers.side_effect = lambda: self.containers
        self.zun.capsules.side_effect = lambda: self.capsules
        self.found = {'alive', 'cap-alive'}
        self.zun.exists.side_effect = lambda kind, uuid: uuid in self.found
        self.gnocchi = mock.Mock()
        self.open = {'zun_container': [], 'zun_capsule': []}
        self.gnocchi.resource.search.side_effect = (
            lambda resource_type, query, limit, marker:
            self.open[resource_type])
        self.gnocchi.metric.get_measures.return_value = [
            ['2026-10-17T09:00:00+00:00', 300.0, 1.0],
            ['2026-10-17T09:55:00+00:00', 300.0, 1.0]]

    def _run(self, **kw):
        return reconcile.reconcile(self.zun, self.gnocchi, now=NOW, **kw)

    def test_gone_is_ended_when_last_seen_and_marked(self):
        self.open['zun_container'] = [_resource('gone')]

        ended = self._run()

        self.assertEqual([('zun_container', 'gone',
                           '2026-10-17T09:55:00+00:00')], ended)
        self.gnocchi.resource.update.assert_called_once_with(
            'zun_container', 'gone',
            {'ended_at': '2026-10-17T09:55:00+00:00',
             'ended_by': 'reconcile'})

    def test_what_zun_still_has_is_left(self):
        self.open['zun_container'] = [_resource('alive')]
        self.open['zun_capsule'] = [_resource('cap-alive')]

        self.assertEqual([], self._run())
        self.gnocchi.resource.update.assert_not_called()

    def test_nothing_is_asked_of_a_host(self):
        """The database is listed: a host that is down changes nothing."""
        self.open['zun_container'] = [_resource('gone')]

        self._run()

        self.zun.hosts.assert_not_called()
        self.zun.host_stats.assert_not_called()

    def test_each_kind_is_looked_for_in_its_own_list(self):
        self.capsules.append({'uuid': 'x', 'project_id': 'p-1'})
        self.open['zun_container'] = [_resource('x')]

        ended = self._run()

        self.assertEqual(['x'], [rid for _, rid, _ in ended])
        self.zun.exists.assert_any_call('container', 'x')

    def test_a_list_that_could_not_be_read_ends_nothing(self):
        """Not being able to ask is not an answer, for any of them."""
        self.open['zun_container'] = [_resource('gone')]
        self.zun.capsules.side_effect = RuntimeError('page 3: timed out')

        self.assertRaises(RuntimeError, self._run)

        self.gnocchi.resource.update.assert_not_called()

    def test_a_young_resource_is_left(self):
        """It may have been created after the list was read."""
        self.open['zun_capsule'] = [
            _resource('new', started='2026-10-17T11:55:00+00:00')]

        self.assertEqual([], self._run())
        self.zun.exists.assert_called_once_with('container', 'alive')

    def test_not_listed_but_found_when_asked_for_is_left(self):
        self.found.add('raced')
        self.open['zun_container'] = [_resource('raced')]

        self.assertEqual([], self._run())
        self.gnocchi.resource.update.assert_not_called()

    def test_only_not_found_means_gone(self):
        """Any other answer leaves it open, and the run says so."""
        def exists(kind, uuid):
            if uuid == 'unsure':
                raise RuntimeError('HTTP 500')
            return uuid in self.found
        self.zun.exists.side_effect = exists
        self.open['zun_container'] = [_resource('unsure'), _resource('gone')]

        exc = self.assertRaises(reconcile.Incomplete, self._run)

        self.assertEqual(['gone'], [rid for _, rid, _ in exc.ended])
        self.assertEqual(['unsure'], [rid for _, rid, _ in exc.failed])

    def test_one_just_measured_is_left_and_the_run_says_so(self):
        """Something still reports it: a record left on a node, say."""
        self.gnocchi.metric.get_measures.return_value = [
            ['2026-10-17T11:57:00+00:00', 60.0, 1.0]]
        self.open['zun_container'] = [_resource('sampled')]

        exc = self.assertRaises(reconcile.Incomplete, self._run)

        self.assertEqual(['sampled'], [rid for _, rid, _ in exc.failed])
        self.gnocchi.resource.update.assert_not_called()

    def test_a_measure_covers_its_whole_bucket(self):
        """Stamped 11:52 in five-minute buckets, it may be of 11:56."""
        self.gnocchi.metric.get_measures.return_value = [
            ['2026-10-17T11:52:00+00:00', 300.0, 1.0]]
        self.open['zun_container'] = [_resource('sampled')]

        exc = self.assertRaises(reconcile.Incomplete, self._run)

        self.assertEqual(['sampled'], [rid for _, rid, _ in exc.failed])
        self.gnocchi.resource.update.assert_not_called()

    def test_too_many_gone_at_once_ends_none(self):
        self.open['zun_container'] = [
            _resource('g%d' % i) for i in range(21)] + [
            _resource('alive')] * 30

        exc = self.assertRaises(reconcile.TooMany, self._run)

        self.assertEqual(21, len(exc.failed))
        self.gnocchi.resource.update.assert_not_called()

    def test_as_many_as_allowed_are_ended(self):
        self.open['zun_container'] = [
            _resource('g%d' % i) for i in range(20)] + [
            _resource('alive')] * 30

        self.assertEqual(20, len(self._run()))

    def test_more_than_half_gone_ends_none(self):
        self.open['zun_container'] = [_resource('a'), _resource('b'),
                                      _resource('c'), _resource('alive')]

        self.assertRaises(reconcile.TooMany, self._run)
        self.gnocchi.resource.update.assert_not_called()

    def test_of_a_few_all_may_be_gone(self):
        self.open['zun_container'] = [_resource('a'), _resource('b'),
                                      _resource('c')]

        self.assertEqual(3, len(self._run()))

    def test_a_person_who_checked_may_force_it(self):
        self.open['zun_container'] = [_resource('a'), _resource('b'),
                                      _resource('c'), _resource('alive')]

        self.assertEqual(3, len(self._run(force=True)))

    def test_what_another_project_owns_must_be_found_or_nothing_ends(self):
        """Not found is believed only from one who can see every project.

        Asked by one who cannot, Zun answers not found for what others
        own: every one of theirs would be taken for gone.
        """
        self.found.clear()
        self.open['zun_container'] = [_resource('gone')]

        self.assertRaises(reconcile.Unreliable, self._run)

        self.zun.exists.assert_called_once_with('container', 'alive')
        self.gnocchi.resource.update.assert_not_called()

    def test_its_own_objects_prove_nothing(self):
        self.containers[:] = [{'uuid': 'mine', 'project_id': 'service'}]
        self.capsules[:] = [{'uuid': 'cap-alive', 'project_id': 'p-2'}]
        self.open['zun_container'] = [_resource('gone')]

        self._run()

        self.zun.exists.assert_any_call('capsule', 'cap-alive')
        self.assertNotIn(mock.call('container', 'mine'),
                         self.zun.exists.call_args_list)

    def test_measures_waiting_to_be_aggregated_count(self):
        """A dry run and the run after it name the same time."""
        self.open['zun_container'] = [_resource('gone')]

        self._run(dry_run=True)

        self.assertTrue(all(
            c.kwargs.get('refresh')
            for c in self.gnocchi.metric.get_measures.call_args_list))

    def test_never_measured_ends_when_it_started(self):
        self.open['zun_container'] = [_resource('quiet', metrics={})]

        ended = self._run()

        self.assertEqual(OLD, ended[0][2])

    def test_a_dry_run_changes_nothing(self):
        self.open['zun_container'] = [_resource('gone')]

        ended = self._run(dry_run=True)

        self.assertEqual(1, len(ended))
        self.gnocchi.resource.update.assert_not_called()

    def test_only_open_resources_are_asked_for(self):
        self._run()

        for call in self.gnocchi.resource.search.call_args_list:
            self.assertEqual({'=': {'ended_at': None}},
                             call.kwargs['query'])

    def test_a_last_measure_before_the_start_ends_it_when_it_started(self):
        """A measure is stamped with the start of its bucket.

        Created at 00:30:47 and gone before 00:31, its last measure reads
        00:30:00 -- before it started, which Gnocchi refuses (400).
        """
        started = '2026-10-17T09:55:47+00:00'
        self.open['zun_container'] = [_resource('brief', started=started)]

        ended = self._run()

        self.assertEqual([('zun_container', 'brief', started)], ended)

    def test_one_gnocchi_refuses_does_not_stop_the_rest(self):
        self.open['zun_container'] = [_resource('refused'), _resource('ok')]
        self.open['zun_capsule'] = [_resource('cap')]

        def update(resource_type, rid, attrs):
            if rid == 'refused':
                raise RuntimeError('HTTP 400')
        self.gnocchi.resource.update.side_effect = update

        exc = self.assertRaises(reconcile.Incomplete, self._run)

        self.assertEqual(['ok', 'cap'], [rid for _, rid, _ in exc.ended])
        self.assertEqual(['refused'], [rid for _, rid, _ in exc.failed])
        self.assertEqual(3, self.gnocchi.resource.update.call_count)
