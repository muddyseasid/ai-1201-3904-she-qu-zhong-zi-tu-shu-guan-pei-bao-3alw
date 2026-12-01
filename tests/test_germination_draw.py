from dataclasses import replace

from seedround.growing_calendar.growing_calendar_rules import check, draw_plan, settings
from seedround.growing_calendar.service import assess
from seedround.model import Candidate, Request
from tests.fixture import Base, QUERY, REGISTRY


def lot_with(germination=None, **attributes):
    row = REGISTRY['records'][0]
    attrs = dict(row['attributes'])
    attrs.update(attributes)
    if germination is not None:
        attrs['germination'] = germination
    return dict(row, attributes=attrs)


class TestGerminationDraw(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.rule = settings({})
        self.base = Request.parse(QUERY)
        # sampler_stock=18, max_drawdown=.45 -> allowed quota 8 packs.
        self.row = lot_with({'tested': 100, 'sprouted': 50, 'target': 0.45})

    def ask(self, qty):
        return replace(self.base, facets=self.base.facets | {'qty': str(qty)})

    def inventory(self, row=None, qty=4, rule=None):
        verdict = check(row or self.row, self.ask(qty), rule or self.rule, None)
        self.assertFalse(verdict.denial, verdict.denial)
        return verdict.details['inventory']

    def test_low_germination_batch_is_topped_up_to_enough_seedlings(self):
        # Smoothed rate (50+1)/(100+2) = 0.5; 4 seedlings need ceil(4/0.5) = 8 packs.
        receipt = self.inventory()
        self.assertEqual(receipt['requested_packs'], 4)
        self.assertEqual(receipt['issued_packs'], 8)
        self.assertEqual(receipt['compensation_packs'], 4)
        self.assertEqual(receipt['germination_rate'], 0.5)

    def test_compensation_packs_count_against_group_quota(self):
        # 5 seedlings need 10 packs but the shared library only allows 8.
        verdict = check(self.row, self.ask(5), self.rule, None)
        self.assertEqual(verdict.denial, 'GARDEN_GROUP_SHARE_LIMIT')

    def test_pack_ceiling_rejects_the_whole_basket(self):
        # 8 packs are within quota but exceed the per-loan piece ceiling.
        verdict = check(self.row, self.ask(4), settings({'max_packs': 6}), None)
        self.assertEqual(verdict.denial, 'LOAN_PACK_LIMIT')

    def test_missing_report_keeps_requested_packs_without_default_rate(self):
        receipt = self.inventory(row=lot_with())
        self.assertEqual(receipt['issued_packs'], 4)
        self.assertEqual(receipt['compensation_packs'], 0)
        self.assertNotIn('germination_rate', receipt)
        self.assertEqual(receipt['germination'], 'unreported')

    def test_missing_report_never_borrows_a_high_default_quota(self):
        plan, problem = draw_plan(lot_with()['attributes'], 4, self.rule)
        self.assertEqual(problem, '')
        self.assertIsNone(plan['rate'])
        self.assertEqual(plan['packs'], 4)

    def test_below_target_batch_is_refused(self):
        bad = lot_with({'tested': 100, 'sprouted': 40, 'target': 0.65})
        verdict = check(bad, self.ask(4), self.rule, None)
        self.assertEqual(verdict.denial, 'GERMINATION_TEST_BELOW_LIMIT')

    def test_reported_request_within_quota_passes_service_layer(self):
        candidate = Candidate('first', self.row, 1)
        accepted, filtered = assess(self.desk.catalog.read(), self.ask(4), [candidate], None)
        self.assertEqual(filtered, {})
        evidence = next(line for line in accepted[0].evidence if line['type'] == 'operator_check')
        self.assertEqual(evidence['inventory']['issued_packs'], 8)

    def test_quota_breach_excludes_candidate_with_reason(self):
        candidate = Candidate('first', self.row, 1)
        accepted, filtered = assess(self.desk.catalog.read(), self.ask(5), [candidate], None)
        self.assertEqual(accepted, [])
        self.assertEqual(filtered, {'GARDEN_GROUP_SHARE_LIMIT': 1})


class TestBasketGenerationExpiry(Base):
    def _germination_row(self):
        row = REGISTRY['records'][0]
        return dict(row, revision=2,
                    attributes=row['attributes'] | {'germination': {'tested': 100, 'sprouted': 50, 'target': 0.45}})

    def _request(self, run_id):
        return QUERY | {'request_id': run_id, 'facets': QUERY['facets'] | {'qty': '4'}}

    @staticmethod
    def _operator_check(item):
        return next(line for line in item['evidence'] if line['type'] == 'operator_check')

    def test_rule_change_invalidates_replay_and_recomputes_under_new_epoch(self):
        self.publish()
        request = self._request('germ-shift')
        first = self.desk.find(request)
        # No germination report in epoch 1: only the requested packs are drawn.
        inventory = self._operator_check(first['items'][0])['inventory']
        self.assertEqual(inventory['compensation_packs'], 0)
        self.assertEqual(first['epoch'], 1)

        # Replaying inside the same activation returns the stored basket.
        self.assertEqual(self.desk.find(request), first)

        # A new edition changes the germination rules (reported lot + tighter ceiling).
        update = {'expected_epoch': 1, 'records': [self._germination_row()],
                  'policy': REGISTRY['policy'] | {'operation': {'max_packs': 6}}}
        published = self.desk.catalog.promote(update)
        self.assertEqual(published['epoch'], 2)

        # The same request id must not reuse the stale basket under the new epoch.
        renewed = self.desk.find(request)
        self.assertEqual(renewed['epoch'], 2)
        self.assertNotEqual(renewed, first)
        # 8 packs are needed for enough seedlings but the new piece ceiling is 6:
        # the low-germination basket is refused instead of over-drawing.
        self.assertEqual(renewed['filtered'].get('LOAN_PACK_LIMIT'), 1)
        self.assertNotIn('first', [item['key'] for item in renewed['items']])

    def test_old_basket_remains_recallable_but_is_not_the_next_shift_basis(self):
        from seedround.loan_manifest.contracts import RunKey
        from seedround.model import Missing
        self.publish()
        request = self._request('germ-memory')
        decided = self.desk.find(request)
        key = RunKey.build(Request.parse(request), self.desk.catalog.read())
        stored = self.desk.receipts.recall_decision(key.epoch, key.request_id)
        self.assertEqual(stored['response']['epoch'], decided['epoch'])

        self.desk.catalog.promote({'expected_epoch': 1, 'records': [self._germination_row()]})
        # The historical receipt is preserved for audit but keyed to the dead epoch.
        with self.assertRaises(Missing):
            self.desk.receipts.recall_decision(self.desk.catalog.read().epoch, key.request_id)
        fresh = self.desk.find(request)
        self.assertEqual(fresh['epoch'], 2)
        inventory = self._operator_check(fresh['items'][0])['inventory']
        self.assertEqual(inventory['issued_packs'], 8)
