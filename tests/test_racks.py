from concurrent.futures import ThreadPoolExecutor
import itertools
from pathlib import Path
import random
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import racks, workflow
from service.errors import ServiceError
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY

STORY = [4, 1, 2, 1, 6, 1]
STORY_SEGMENTS = [{'from': 1, 'to': 1, 'cells': 2}, {'from': 1, 'to': 6, 'cells': 2},
                  {'from': 5, 'to': 5, 'cells': 4}]
STORY_SLOTS = [{'slot': 1, 'stall': 4, 'neighbor': 0}, {'slot': 2, 'stall': 2, 'neighbor': 1},
               {'slot': 3, 'stall': 2, 'neighbor': 0}, {'slot': 4, 'stall': 2, 'neighbor': 1},
               {'slot': 5, 'stall': 6, 'neighbor': 0}, {'slot': 6, 'stall': 2, 'neighbor': 1}]


class RackSetup:
    def start(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / 'racks.db'
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

    def invoke(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)[0]

    def invoke_full(self, action, data, request_id=None):
        return self.app.dispatch(action, data, request_id)

    def report_story(self, scope='river-stall'):
        for slot, pots in enumerate(STORY, 1):
            self.invoke('report-slot-pots', {'scope': scope, 'slot': slot, 'pots': pots, 'at': 10 * slot})


class StoryTests(RackSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_closing_reports_keep_demand_and_hide_peak_in_recent_window(self):
        self.report_story()
        self.invoke('report-slot-pots', {'scope': 'river-stall', 'slot': 6, 'pots': 1, 'at': 70})
        last = self.invoke('report-slot-pots', {'scope': 'river-stall', 'slot': 2, 'pots': 1, 'at': 80})
        self.assertEqual(last['demand'], STORY)
        recent = self.invoke('recent-slot-reports', {'scope': 'river-stall', 'limit': 3})
        self.assertEqual([row['pots'] for row in recent['records']], [1, 1, 1])
        self.assertEqual([row['sequence'] for row in recent['records']], [8, 7, 6])
        self.assertNotIn(5, [row['slot'] for row in recent['records']])
        self.assertEqual(recent['demand'], STORY)

    def test_preview_open_correct_and_issue_flow(self):
        self.report_story()
        preview = self.invoke('rack-plan-preview', {'scope': 'river-stall'})
        self.assertEqual(preview['priority'], 'cost')
        self.assertEqual((preview['cost'], preview['max_waste']), (18, 1))
        self.assertEqual(preview['segments'], STORY_SEGMENTS)
        self.assertEqual(preview['slots'], STORY_SLOTS)
        opened = self.invoke('open-rack-order', {'scope': 'river-stall', 'at': 200})
        self.assertEqual(opened['order'], 'rack-000001')
        self.assertEqual(opened['segments'], STORY_SEGMENTS)
        self.assertFalse(opened['issued'])
        # A late record corrects slot 6 from 1 to 3 pots.
        self.invoke('report-slot-pots', {'scope': 'river-stall', 'slot': 6, 'pots': 3, 'at': 90})
        kept = self.invoke('read-rack-order', {'order': 'rack-000001'})
        self.assertEqual(kept['demand'], STORY)
        self.assertEqual(kept['segments'], STORY_SEGMENTS)
        self.assertEqual(kept['slots'], STORY_SLOTS)
        revised = self.invoke('rack-plan-preview', {'scope': 'river-stall'})
        self.assertEqual(revised['demand'], [4, 1, 2, 1, 6, 3])
        self.assertEqual((revised['cost'], revised['max_waste']), (20, 1))
        issued = self.invoke('issue-rack-order', {'order': 'rack-000001', 'at': 300})
        self.assertFalse(issued['reused'])
        self.assertEqual(issued['totals'], {'stall': 18, 'neighbor': 3, 'backup': 1})
        by_slot = {row['slot']: row for row in issued['slots']}
        self.assertEqual(by_slot[6], {'slot': 6, 'stall': 2, 'neighbor': 1, 'backup': 1})
        self.assertEqual(by_slot[2]['neighbor'], 1)
        replay = self.invoke('issue-rack-order', {'order': 'rack-000001', 'at': 300})
        self.assertTrue(replay['reused'])
        self.assertEqual(replay['slots'], issued['slots'])
        self.assertEqual(replay['totals'], issued['totals'])
        self.assertTrue(self.invoke('read-rack-order', {'order': 'rack-000001'})['issued'])

    def test_scenario_fixture_plays(self):
        steps = load_steps(FIXTURE_DIRECTORY / 'rack-orders.json')
        self.assertEqual(play(self.app, steps)['passed'], len(steps))

    def test_order_survives_application_restart(self):
        self.report_story()
        self.invoke('open-rack-order', {'scope': 'river-stall', 'at': 200})
        self.app = Application(self.database, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        kept = self.invoke('read-rack-order', {'order': 'rack-000001'})
        self.assertEqual(kept['segments'], STORY_SEGMENTS)
        self.assertEqual(kept['slots'], STORY_SLOTS)

    def test_manager_policy_steers_preview_and_order(self):
        for slot, pots in ((1, 1), (3, 2), (5, 4), (6, 2)):
            self.invoke('report-slot-pots', {'scope': 'hill-stall', 'slot': slot, 'pots': pots, 'at': slot})
        self.invoke('set-rack-policy', {'scope': 'hill-stall', 'priority': 'waste'})
        preview = self.invoke('rack-plan-preview', {'scope': 'hill-stall'})
        self.assertEqual((preview['priority'], preview['cost'], preview['max_waste']), ('waste', 12, 1))
        opened = self.invoke('open-rack-order', {'scope': 'hill-stall', 'at': 10})
        self.assertEqual((opened['priority'], opened['cost'], opened['max_waste']), ('waste', 12, 1))
        self.invoke('set-rack-policy', {'scope': 'hill-stall', 'priority': 'cost'})
        cheaper = self.invoke('rack-plan-preview', {'scope': 'hill-stall'})
        self.assertEqual((cheaper['priority'], cheaper['cost'], cheaper['max_waste']), ('cost', 11, 2))
        kept = self.invoke('read-rack-order', {'order': opened['order']})
        self.assertEqual((kept['priority'], kept['cost']), ('waste', 12))


class PlannerTests(unittest.TestCase):
    def test_story_plan(self):
        for priority in racks.PRIORITIES:
            plan = racks.plan_for(STORY, priority)
            self.assertEqual((plan['cost'], plan['max_waste']), (18, 1))
            self.assertEqual(plan['segments'], STORY_SEGMENTS)
            self.assertEqual(plan['coverage'], [4, 2, 2, 2, 6, 2])
            self.assertEqual(plan['spare'], [0, 1, 0, 1, 0, 1])

    def test_empty_demand_needs_no_segments(self):
        plan = racks.plan_for([0] * 6, 'cost')
        self.assertEqual((plan['segments'], plan['cost'], plan['max_waste']), ([], 0, 0))

    def test_uniform_demand_uses_one_segment(self):
        plan = racks.plan_for([3] * 6, 'cost')
        self.assertEqual(plan['segments'], [{'from': 1, 'to': 6, 'cells': 3}])
        self.assertEqual((plan['cost'], plan['max_waste']), (18, 0))

    def test_priority_selects_different_tradeoff(self):
        demand = [1, 0, 2, 0, 4, 2]
        cost_first = racks.plan_for(demand, 'cost')
        waste_first = racks.plan_for(demand, 'waste')
        self.assertEqual((cost_first['cost'], cost_first['max_waste']), (11, 2))
        self.assertEqual((waste_first['cost'], waste_first['max_waste']), (12, 1))
        self.assertLess(waste_first['max_waste'], cost_first['max_waste'])
        self.assertGreater(waste_first['cost'], cost_first['cost'])

    def test_unknown_priority_rejected(self):
        with self.assertRaises(ValueError):
            racks.plan_for(STORY, 'cheap')

    def test_matches_brute_force(self):
        def reference(demand):
            n = len(demand)
            kinds = [(lo, hi, cells) for lo in range(n) for hi in range(lo, n)
                     for cells in range(1, max(demand) + 1)]
            covers = []
            for lo, hi, cells in kinds:
                row = [0] * n
                for slot in range(lo, hi + 1):
                    row[slot] = cells
                covers.append((tuple(row), cells * (hi - lo + 1)))
            frontier = set()
            for size in range(0, 4):
                for combo in itertools.combinations_with_replacement(range(len(kinds)), size):
                    coverage = [0] * n
                    cost = 0
                    for index in combo:
                        row, price = covers[index]
                        coverage = [have + extra for have, extra in zip(coverage, row)]
                        cost += price
                    if any(coverage[slot] < demand[slot] for slot in range(n)):
                        continue
                    waste = max(coverage[slot] - demand[slot] for slot in range(n))
                    if any(old <= (cost, waste) for old in frontier):
                        continue
                    frontier -= {old for old in frontier if (cost, waste) <= old}
                    frontier.add((cost, waste))
            return frontier

        cases = [list(demand) for demand in itertools.product(range(3), repeat=4)]
        rng = random.Random(20261210)
        cases += [[rng.randint(0, 4) for _ in range(6)] for _ in range(8)]
        cases.append(STORY)
        for demand in cases:
            frontier = reference(demand)
            for priority in racks.PRIORITIES:
                plan = racks.plan_for(demand, priority)
                self.assertLessEqual(len(plan['segments']), 3)
                key = (0, 1) if priority == 'cost' else (1, 0)
                best = min(frontier, key=lambda pair: (pair[key[0]], pair[key[1]]))
                self.assertEqual((plan['cost'], plan['max_waste']), best, (demand, priority))


class ValidationTests(RackSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def status_of(self, action, data):
        try:
            self.invoke(action, data)
        except ServiceError as exc:
            return exc.status
        return None

    def test_report_field_bounds(self):
        self.assertEqual(self.status_of('report-slot-pots', {'scope': 's', 'slot': 0, 'pots': 1, 'at': 1}), 422)
        self.assertEqual(self.status_of('report-slot-pots', {'scope': 's', 'slot': 7, 'pots': 1, 'at': 1}), 422)
        self.assertEqual(self.status_of('report-slot-pots', {'scope': 's', 'slot': 1, 'pots': -1, 'at': 1}), 422)
        self.assertEqual(self.status_of('report-slot-pots', {'scope': 's', 'slot': 1, 'pots': 41, 'at': 1}), 422)
        self.assertEqual(self.status_of('report-slot-pots', {'scope': 's', 'slot': 1, 'pots': 1.5, 'at': 1}), 422)
        self.assertEqual(self.status_of('report-slot-pots', {'scope': 'Bad Scope', 'slot': 1, 'pots': 1, 'at': 1}), 422)

    def test_policy_and_order_validation(self):
        self.assertEqual(self.status_of('set-rack-policy', {'scope': 's', 'priority': 'cheap'}), 422)
        self.assertEqual(self.status_of('read-rack-order', {'order': 'rack-000099'}), 404)
        self.assertEqual(self.status_of('issue-rack-order', {'order': 'rack-000099', 'at': 1}), 404)
        self.assertEqual(self.status_of('recent-slot-reports', {'scope': 's', 'limit': 0}), 422)

    def test_issue_before_open_rejected(self):
        self.report_story()
        self.invoke('open-rack-order', {'scope': 'river-stall', 'at': 200})
        self.assertEqual(self.status_of('issue-rack-order', {'order': 'rack-000001', 'at': 150}), 409)

    def test_report_and_open_replay_with_request_id(self):
        first, replayed = self.invoke_full('report-slot-pots',
                                           {'scope': 's', 'slot': 1, 'pots': 2, 'at': 1}, 'req-1')
        again, replayed_again = self.invoke_full('report-slot-pots',
                                                 {'scope': 's', 'slot': 1, 'pots': 2, 'at': 1}, 'req-1')
        self.assertFalse(replayed)
        self.assertTrue(replayed_again)
        self.assertEqual(first['sequence'], again['sequence'])
        recent = self.invoke('recent-slot-reports', {'scope': 's', 'limit': 10})
        self.assertEqual(len(recent['records']), 1)
        opened, _ = self.invoke_full('open-rack-order', {'scope': 's', 'at': 5}, 'req-2')
        reopened, replayed_open = self.invoke_full('open-rack-order', {'scope': 's', 'at': 5}, 'req-2')
        self.assertTrue(replayed_open)
        self.assertEqual(opened['order'], reopened['order'])

    def test_preview_is_not_cached_by_request_id(self):
        self.report_story()
        first, _ = self.invoke_full('rack-plan-preview', {'scope': 'river-stall'}, 'peek')
        self.invoke('report-slot-pots', {'scope': 'river-stall', 'slot': 6, 'pots': 3, 'at': 90})
        second, replayed = self.invoke_full('rack-plan-preview', {'scope': 'river-stall'}, 'peek')
        self.assertFalse(replayed)
        self.assertNotEqual(first['demand'], second['demand'])
        self.assertEqual(second['demand'], [4, 1, 2, 1, 6, 3])


class ConcurrencyTests(RackSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.report_story()

    def test_concurrent_previews_meet_latency_budget(self):
        self.invoke('rack-plan-preview', {'scope': 'river-stall'})  # warm the plan cache
        latencies = []

        def query(_):
            start = time.perf_counter()
            result = self.invoke('rack-plan-preview', {'scope': 'river-stall'})
            latencies.append(time.perf_counter() - start)
            return result

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(query, range(40)))
        self.assertTrue(all(result['cost'] == 18 and result['segments'] == STORY_SEGMENTS
                            for result in results))
        latencies.sort()
        p95 = latencies[int(0.95 * len(latencies)) - 1]
        self.assertLess(p95, 0.075, f'p95 latency {p95 * 1000:.1f}ms exceeds 75ms')


if __name__ == '__main__':
    unittest.main()
