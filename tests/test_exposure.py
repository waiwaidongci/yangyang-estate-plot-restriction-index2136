"""Release exposure assessment: estimation, plots, batches, staleness, budget."""
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import tracemalloc
import unittest

from service.application import Application
from service.domain import exposure, semantics, workflow
from service.errors import ServiceError
from service.domain.postings import Hit


def square(identity, plot, low=1, high=25, mode='restricted', corrects=None):
    return {'id': identity, 'plot': plot, 'mode': mode, 'corrects': corrects,
            'order': 'Cedar survey', 'polygon': [[low, low], [high, low], [high, high], [low, high]]}


def packet(name, entries):
    return {'packet': name, 'source': 'field survey', 'entries': entries}


def clear_pair(plot, low=1, high=25, lane_low=3, lane_high=23):
    """A restricted plot with an exemption corridor that makes a route clear."""
    return [square(f'{plot}-base', plot, low, high),
            square(f'{plot}-lane', plot, lane_low, lane_high, mode='corridor',
                   corrects=f'{plot}-base')]


class ExposureAssessmentTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'exposure.sqlite3',
                               workflow.configure, workflow.ACTIONS)

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def publish(self, name, entries, version):
        self.dispatch('stage-plot-survey', packet(name, entries))
        return self.dispatch('publish-plot-map', {'packet': name, 'expected_version': version})

    def capture(self, case, plot, route):
        self.dispatch('capture-field-route', {'case': case, 'query': {'plot': plot, 'route': route}})

    def sign_and_check(self, case, plot, route):
        answer = self.dispatch('route-cemetery-access', {'plot': plot, 'route': route})
        return answer, self.dispatch('capture-field-route', {'case': case, 'query': {'plot': plot, 'route': route}})

    # --- the reported rate equals the exhaustive per-case replay ----------

    def test_signed_clear_release_flips_after_closing_the_lane(self):
        self.publish('first', clear_pair('p1'), 0)
        route = [[6, 6], [19, 9]]
        signed, _ = self.sign_and_check('r1', 'p1', route)
        self.assertEqual(signed['outcome'], 'field_route_clear')

        self.publish('sealed', [square('p1-lane', 'p1', 3, 23, mode='closed',
                                       corrects='p1-base')], 1)

        report = self.dispatch('assess-release-exposure', {})
        self.assertFalse(report['stale'])
        self.assertEqual(report['released_cases'], 1)
        self.assertEqual(report['flipped_cases'], 1)
        self.assertEqual(report['exposure_rate'], 1.0)
        self.assertEqual(report['upper_bound_95'], 1.0)
        self.assertEqual(report['overall']['estimator'], 'exact_replay')
        self.assertEqual(report['overall']['assessed_cases'], 1)
        self.assertEqual(len(report['plots']), 1)
        self.assertTrue(report['plots'][0]['small_sample'])
        batch = report['field_returns']['batches'][0]
        self.assertEqual(batch['case_ids'], ['r1'])
        self.assertEqual(batch['plot'], 'p1')
        self.assertEqual(batch['cases'][0]['signed_outcome'], 'field_route_clear')
        self.assertEqual(batch['cases'][0]['live_outcome'], 'route_intersects_work_bounds')

    def test_exact_replay_matches_independent_live_search(self):
        self.publish('first', clear_pair('p1') + clear_pair('p2', 40, 60), 0)
        routes = [
            ('a', 'p1', [[6, 6], [19, 9]], True),
            ('b', 'p1', [[30, 30], [35, 35]], False),
            ('c', 'p2', [[45, 45], [55, 55]], True),
            ('d', 'p2', [[5, 5], [20, 20]], False),
        ]
        signed = {}
        for case, plot, route, _ in routes:
            answer = self.dispatch('route-cemetery-access', {'plot': plot, 'route': route})
            self.dispatch('capture-field-route', {'case': case, 'query': {'plot': plot, 'route': route}})
            signed[case] = answer['outcome']
        self.publish('sealed', [square('p2-lane', 'p2', 41, 59, mode='closed',
                                       corrects='p2-base')], 1)
        report = self.dispatch('assess-release-exposure', {})

        released = [(case, plot, route) for case, plot, route, _ in routes]
        flipped = []
        for case, plot, route in released:
            live = self.dispatch('route-cemetery-access', {'plot': plot, 'route': route})
            if signed[case] == 'field_route_clear' and live['outcome'] != signed[case]:
                flipped.append(case)
        self.assertEqual(report['released_cases'],
                         sum(1 for outcome in signed.values() if outcome == 'field_route_clear'))
        self.assertEqual(report['outcome_flipped_cases'], len(flipped))
        for plot in ('p1', 'p2'):
            row = next(item for item in report['plots'] if item['plot'] == plot)
            expected = [case for case, p, _, _ in routes
                        if p == plot and signed[case] == 'field_route_clear']
            self.assertEqual(row['released_cases'], len(expected))

    def test_zero_flip_single_case_plot_still_reports_a_ceiling(self):
        self.publish('first', clear_pair('p1'), 0)
        self.capture('a', 'p1', [[6, 6], [19, 9]])
        self.capture('b', 'p1', [[7, 7], [18, 11]])
        self.capture('solo', 'p9', [[0, 0], [1, 1]])  # p9 is unpublished, not released
        report = self.dispatch('assess-release-exposure', {})
        self.assertEqual(report['released_cases'], 2)
        self.assertEqual(report['flipped_cases'], 0)
        self.assertAlmostEqual(report['upper_bound_95'], 1 - 0.05 ** (1 / 2), places=12)
        small = next(row for row in report['plots'] if row['plot'] == 'p1')
        self.assertEqual(small['exposure_rate'], 0.0)
        self.assertAlmostEqual(small['upper_bound_95'], 1 - 0.05 ** (1 / 2), places=12)
        self.assertTrue(small['small_sample'])
        solo = next(row for row in report['plots'] if row['plot'] == 'p9')
        self.assertEqual(solo['released_cases'], 0)
        self.assertIsNone(solo['exposure_rate'])
        self.assertIsNone(solo['upper_bound_95'])
        self.assertFalse(solo['small_sample'])

    def test_case_is_counted_once_even_when_recaptured(self):
        self.publish('first', clear_pair('p1'), 0)
        query = {'plot': 'p1', 'route': [[6, 6], [19, 9]]}
        first = self.dispatch('capture-field-route', {'case': 'dup', 'query': query})
        again = self.dispatch('capture-field-route', {'case': 'dup', 'query': query})
        self.assertTrue(first['created'])
        self.assertFalse(again['created'])
        report = self.dispatch('assess-release-exposure', {})
        self.assertEqual(report['overall']['assessed_cases'], 1)
        self.assertEqual(report['overall']['cases'], 1)
        self.assertEqual(report['released_cases'], 1)

    # --- staleness -------------------------------------------------------

    def test_rerun_under_same_heads_is_stable_and_retained(self):
        self.publish('first', clear_pair('p1'), 0)
        self.capture('a', 'p1', [[6, 6], [19, 9]])
        first = self.dispatch('assess-release-exposure', {})
        second = self.dispatch('assess-release-exposure', {})
        self.assertEqual(first['assessment_id'], second['assessment_id'])
        self.assertEqual(first['plots'], second['plots'])
        stored = self.dispatch('release-exposure-report',
                               {'assessment_id': first['assessment_id']})
        self.assertEqual(stored['assessment_id'], first['assessment_id'])
        self.assertFalse(stored['stale'])

    def test_new_release_invalidates_an_old_assessment(self):
        self.publish('first', clear_pair('p1'), 0)
        self.capture('a', 'p1', [[6, 6], [19, 9]])
        first = self.dispatch('assess-release-exposure', {})
        self.publish('second', clear_pair('p2', 40, 60), 1)

        stored = self.dispatch('release-exposure-report', {'assessment_id': first['assessment_id']})
        self.assertTrue(stored['stale'])
        with self.assertRaises(ServiceError) as stale:
            self.dispatch('assess-release-exposure', {'assessment_id': first['assessment_id']})
        self.assertEqual(stale.exception.code, 'assessment_stale')
        with self.assertRaises(ServiceError) as stale_head:
            self.dispatch('assess-release-exposure', {'expected_version': 1})
        self.assertEqual(stale_head.exception.code, 'assessment_stale')
        fresh = self.dispatch('assess-release-exposure', {})
        self.assertNotEqual(fresh['assessment_id'], first['assessment_id'])

    def test_late_withdrawal_record_invalidates_an_assessment(self):
        self.publish('first', clear_pair('p1'), 0)
        self.capture('a', 'p1', [[6, 6], [19, 9]])
        first = self.dispatch('assess-release-exposure', {})
        self.dispatch('flag-evidence', {'incident': 'late', 'record': 'p1-lane',
                                        'effect': 'block', 'cause': 'Late correction',
                                        'expected_incident_sequence': 0})
        self.assertTrue(self.dispatch('release-exposure-report',
                                      {'assessment_id': first['assessment_id']})['stale'])
        with self.assertRaises(ServiceError) as caught:
            self.dispatch('assess-release-exposure', {'assessment_id': first['assessment_id']})
        self.assertEqual(caught.exception.code, 'assessment_stale')
        fresh = self.dispatch('assess-release-exposure', {})
        self.assertEqual(fresh['exposure_rate'], 1.0)
        self.assertEqual(fresh['incident_sequence'], 1)

    # --- field-return batching -------------------------------------------

    def test_field_return_batches_are_ordered_and_split_by_size(self):
        self.publish('first', clear_pair('p1'), 0)
        for index in range(7):
            self.capture(f'case-{index}', 'p1', [[6, 6 + index], [19, 9 + index]])
        self.publish('sealed', [square('p1-lane', 'p1', 3, 23, mode='closed',
                                       corrects='p1-base')], 1)
        report = self.dispatch('assess-release-exposure', {'batch_size': 3})
        batches = report['field_returns']['batches']
        self.assertEqual([item['case_count'] for item in batches], [3, 3, 1])
        self.assertEqual([item['batch'] for item in batches], [1, 2, 3])
        self.assertEqual([case for item in batches for case in item['case_ids']],
                         [f'case-{index}' for index in range(7)])
        self.assertEqual(report['field_returns']['batch_count'], 3)
        self.assertEqual(report['field_returns']['cases'], 7)

    # --- budgets ---------------------------------------------------------

    def _wide_population(self, plots=120, cases_per_plot=10):
        names = [f'p{index:03d}' for index in range(plots)]
        for start in range(0, plots, 75):
            chunk = names[start:start + 75]
            self.publish(f'wide-{start}', [item for plot in chunk for item in clear_pair(plot)],
                         start // 75)
        version = (plots + 74) // 75
        for index in range(plots * cases_per_plot):
            plot = f'p{index % plots:03d}'
            band = index // plots
            self.capture(f'c{index:04d}', plot, [[4 + band, 8 + band], [22, 12 + band]])
        self.publish('sealed', [square(f'p{index:03d}-lane', f'p{index:03d}', 3, 23,
                                       mode='closed', corrects=f'p{index:03d}-base')
                                for index in range(plots)], version)

    def test_1200_cases_across_120_plots_meet_latency_budget(self):
        self._wide_population()
        timings = []
        for _ in range(25):
            start = time.perf_counter()
            report = self.dispatch('assess-release-exposure', {'batch_size': 25})
            timings.append(time.perf_counter() - start)
        timings.sort()
        p95 = timings[int(len(timings) * 0.95) - 1]
        self.assertEqual(report['released_cases'], 1200)
        self.assertEqual(report['flipped_cases'], 1200)
        self.assertEqual(len(report['plots']), 120)
        self.assertEqual(len(report['field_returns']['batches']), 120)
        self.assertLess(p95, 0.450, f'P95 assessment took {p95 * 1000:.1f}ms')

    def test_1200_cases_across_120_plots_meet_memory_budget(self):
        self._wide_population()
        tracemalloc.start()
        report = self.dispatch('assess-release-exposure', {'batch_size': 25})
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertEqual(report['overall']['assessed_cases'], 1200)
        self.assertLess(peak, 80 * 1024 * 1024, f'peak {peak / 1024 / 1024:.1f} MiB')


class BinomialBoundTests(unittest.TestCase):
    def test_clopper_pearson_known_values(self):
        self.assertAlmostEqual(exposure.upper_bound(0, 10), 0.2588655509, places=8)
        self.assertAlmostEqual(exposure.upper_bound(1, 10), 0.3941633024, places=8)
        self.assertAlmostEqual(exposure.upper_bound(5, 10), 0.7775588990, places=8)
        self.assertAlmostEqual(exposure.upper_bound(9, 10), 0.9948838031, places=8)
        self.assertEqual(exposure.upper_bound(10, 10), 1.0)
        self.assertEqual(exposure.upper_bound(0, 0), 0.0)
        self.assertAlmostEqual(exposure.upper_bound(0, 1), 0.95, places=12)

    def test_monotone_in_successes(self):
        previous = -1.0
        for successes in range(0, 21):
            value = exposure.upper_bound(successes, 20)
            self.assertGreaterEqual(value, previous)
            previous = value


class ExposureSemanticsParityTests(unittest.TestCase):
    def test_plot_model_equals_public_evaluate(self):
        hits = [(Hit('base', 'first', 1, semantics.clean(square('base', 'cedar'))), []),
                (Hit('lane', 'second', 1, semantics.clean(
                    square('lane', 'cedar', mode='corridor', corrects='base'))), [])]
        value = semantics.query({'plot': 'cedar', 'route': [[6, 6], [19, 9]]})
        self.assertEqual(semantics.evaluate(hits, value),
                         semantics.PlotModel('cedar', hits).evaluate(value['route']))
