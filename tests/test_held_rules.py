"""Held-match parser rules (H1): fixtures, reconciliation and narrow conditioning."""
import json
import unittest
from pathlib import Path

from src import held_rules, validator
from src.builder import PARSER_VERSION, References, build_match
from helpers import ball, details

REPO_ROOT = Path(__file__).parents[1]
FIXTURE_DIR = Path(__file__).parent / 'fixtures' / 'held'
VENUE_MAP = json.loads((REPO_ROOT / 'data' / 'venue_to_country.json').read_text())

GROUP_A = [
    '426723', '1172508', '1185185', '1201685', '1273734', '1321258',
    '1321284', '1321292', '1328471', '1343776', '1344785', '1381365',
    '1459387', '1462916', '1482827', '1503450', '1527281', '1534054',
    '1534056', '1535418', '1546377', '1554537',
]
GROUP_C = ['375457', '1494256', '566927', '64843', '64926']
TARGETS = GROUP_A + GROUP_C


def load_fixture(mid):
    return json.loads((FIXTURE_DIR / f'{mid}.json').read_text())


def build_fixture(mid):
    data = load_fixture(mid)
    commentary = {int(k): v for k, v in data['commentary'].items()}
    return build_match(
        mid=mid,
        raw_details=data['details'],
        commentary_chunks_by_inn=commentary,
        references=References(venue_map=VENUE_MAP),
    )


def innings_deliveries(match, index=0):
    return [d for over in match['innings'][index]['overs'] for d in over['deliveries']]


def wickets_at(match, index, marker):
    return [w for d in innings_deliveries(match, index)
            if d['actual_delivery'] == marker for w in d['wickets']]


def assert_scorecard_reconciles(test, result, mid):
    test.assertTrue(result.ok, f'{mid}: {result.error}')
    test.assertEqual(result.assessment.errors, [], mid)
    match = result.match
    for index, inn in enumerate(match['innings']):
        deliveries = innings_deliveries(match, index)
        if not deliveries:
            continue
        source = inn['source_scorecard']
        runs = (sum(d['runs']['total'] for d in deliveries)
                + inn.get('innings_penalty_runs', 0))
        legal = sum(1 for d in deliveries if d['is_legal'])
        wickets = validator.count_team_wickets(deliveries)
        test.assertEqual(runs, source['runs'], f'{mid} innings {index + 1} runs')
        test.assertEqual(wickets, source['wickets'], f'{mid} innings {index + 1} wickets')
        if source['balls'] is not None:
            if legal != source['balls']:
                # The app tolerates a small legal-ball gap when runs match.
                test.assertEqual(runs, source['runs'], mid)
                test.assertLessEqual(abs(legal - source['balls']), 2,
                                     f'{mid} innings {index + 1} legal balls')
        for field in ('wides', 'noballs', 'byes', 'legbyes'):
            derived = sum(d['extras'].get(field, 0) for d in deliveries)
            test.assertEqual(derived, source.get(field), f'{mid} innings {index + 1} {field}')
        seen = set()
        for delivery in deliveries:
            for wicket in delivery['wickets']:
                test.assertNotIn(wicket['kind'], ('unknown', 'not out'), mid)
                if wicket['kind'] not in validator.NON_DISMISSAL_KINDS:
                    test.assertNotIn(wicket['player_out_id'], seen,
                                     f'{mid} innings {index + 1} duplicate dismissal actor')
                    seen.add(wicket['player_out_id'])


class HeldFixtureProvenanceTests(unittest.TestCase):
    def test_every_target_has_a_fixture_with_provenance(self):
        for mid in TARGETS:
            data = load_fixture(mid)
            self.assertEqual(data['source_match_id'], mid)
            provenance = data['provenance']
            self.assertEqual(provenance['release'], 'lake-raw')
            self.assertTrue(provenance['archive'].startswith('raw_shard_'))
            self.assertEqual(len(provenance['catalog_raw_sha256']), 64)
            members = provenance['members']
            self.assertTrue(any(m['member'] == f'{mid}/scorecard.json.gz' for m in members))
            for member in members:
                self.assertEqual(len(member['sha256']), 64)


class HeldAllTargetsTests(unittest.TestCase):
    def test_all_27_targets_reconcile_with_their_scorecards(self):
        for mid in TARGETS:
            with self.subTest(mid=mid):
                result = build_fixture(mid)
                assert_scorecard_reconciles(self, result, mid)
                self.assertEqual(result.match['meta']['parser_version'], PARSER_VERSION)


class GroupAWicketTests(unittest.TestCase):
    def test_code_12_not_out_wicket_events_are_ignored(self):
        for mid, marker in (('1482827', '16.5'), ('1503450', '19.2'), ('1527281', '19.5')):
            with self.subTest(mid=mid):
                result = build_fixture(mid)
                self.assertEqual(wickets_at(result.match, 0, marker), [])
                assert_scorecard_reconciles(self, result, mid)

    def test_duplicate_or_misplaced_out_player_resolves_by_fall_of_wicket(self):
        cases = [
            ('1172508', 0, '16.3', 'Tucker', 'bowled'),
            ('1172508', 0, '16.4', 'Simi Singh', 'run out'),
            ('1201685', 0, '14.1', 'Chandramohan', 'caught'),
            ('1201685', 0, '14.2', 'Dutta', 'run out'),
            ('1328471', 0, '19.1', 'Haider', 'caught'),
            ('1328471', 0, '19.2', 'Mathias', 'run out'),
            ('1546377', 0, '13.1', 'Rahimgul Naseri', 'run out'),
            ('1546377', 0, '19.2', 'Mangal', 'caught'),
        ]
        for mid, index, marker, name, kind in cases:
            with self.subTest(mid=mid, marker=marker):
                result = build_fixture(mid)
                events = wickets_at(result.match, index, marker)
                self.assertTrue(any(name in (w['player_out_name'] or '') and w['kind'] == kind
                                    for w in events), events)
                assert_scorecard_reconciles(self, result, mid)

    def test_two_dismissals_on_one_delivery_are_both_emitted(self):
        cases = [
            ('1459387', 0, '13.6', ('Danladi', 'run out'), ('Selim Salau', 'retired out')),
            ('1534056', 1, '17.2', ('Senn', 'stumped'), ('Mazumder', 'retired out')),
            ('1535418', 0, '2.2', ('Alusine Turay', 'bowled'), ('Eric Turay', 'run out')),
            ('1554537', 0, '18.1', ('Imran Anwar', 'caught'), ('Junaid Aziz', 'retired out')),
        ]
        for mid, index, marker, first, second in cases:
            with self.subTest(mid=mid):
                result = build_fixture(mid)
                events = wickets_at(result.match, index, marker)
                self.assertEqual(len(events), 2, events)
                for name, kind in (first, second):
                    self.assertTrue(any(name in (w['player_out_name'] or '') and w['kind'] == kind
                                        for w in events), events)
                assert_scorecard_reconciles(self, result, mid)

    def test_ball_present_without_wicket_flag_gets_card_dismissal(self):
        cases = [
            ('1185185', 0, '19.2', 'Arachchige', 'bowled'),
            ('1321258', 0, '6.2', 'Sadun', 'caught'),
            ('1321284', 0, '14.6', 'Jackson', 'retired out'),
            ('1321292', 0, '19.6', 'Mangal', 'run out'),
            ('1343776', 0, '16.5', 'Atangana', 'bowled'),
            ('1344785', 1, '4.3', 'Ahmer', 'bowled'),
            ('1381365', 1, '18.6', 'Coetzee', 'retired out'),
            ('1534054', 1, '18.3', 'Panguluri', 'retired out'),
        ]
        for mid, index, marker, name, kind in cases:
            with self.subTest(mid=mid):
                result = build_fixture(mid)
                events = wickets_at(result.match, index, marker)
                self.assertTrue(any(name in (w['player_out_name'] or '') and w['kind'] == kind
                                    for w in events), events)
                assert_scorecard_reconciles(self, result, mid)

    def test_code_11_retired_out_for_card_not_out_is_non_dismissal(self):
        result = build_fixture('1273734')
        events = wickets_at(result.match, 0, '12.3')
        self.assertEqual(len(events), 1)
        self.assertIn('Pollard', events[0]['player_out_name'])
        self.assertEqual(events[0]['kind'], 'retired not out')
        self.assertEqual(validator.count_team_wickets(innings_deliveries(result.match, 0)), 7)
        self.assertTrue(any(n.get('rule_id') == 'explicit_retired_not_out'
                            and n.get('source_value') == 11
                            and n.get('normalized_value') == 'retired not out'
                            for n in result.match['meta']['normalization_notes']))
        assert_scorecard_reconciles(self, result, '1273734')

    def test_null_dismissal_type_uses_card_out_batter(self):
        result = build_fixture('426723')
        events = wickets_at(result.match, 1, '18.3')
        self.assertEqual(len(events), 1)
        self.assertIn('Southee', events[0]['player_out_name'])
        self.assertEqual(events[0]['kind'], 'caught')
        assert_scorecard_reconciles(self, result, '426723')

    def test_card_run_out_1462916_attaches_to_legal_13_1_delivery(self):
        result = build_fixture('1462916')
        inn = result.match['innings'][0]
        deliveries = innings_deliveries(result.match, 0)
        at_13_1 = [d for d in deliveries if d['actual_delivery'] == '13.1']
        self.assertEqual(len(at_13_1), 2)
        with_wicket = [d for d in at_13_1 if d['wickets']]
        self.assertEqual(len(with_wicket), 1)
        delivery = with_wicket[0]
        self.assertTrue(delivery['is_legal'])
        self.assertEqual(delivery['source_unique_marker'], '13.02')
        self.assertIn('Pierre', delivery['wickets'][0]['player_out_name'])
        self.assertEqual(delivery['wickets'][0]['kind'], 'run out')
        self.assertEqual(validator.count_team_wickets(deliveries), 10)
        self.assertEqual(inn['source_scorecard']['balls'], 117)
        self.assertEqual(sum(1 for d in deliveries if d['is_legal']), 116)
        assert_scorecard_reconciles(self, result, '1462916')


class GroupCRunsBallsTests(unittest.TestCase):
    def test_final_delivery_overshoot_is_corrected(self):
        for mid, marker, expected_runs, expected_total, striker_name in (
            ('375457', '17.4', 1, 68, 'Tharanga'),
            ('64843', '25.3', 2, 144, 'Collingwood'),
        ):
            with self.subTest(mid=mid):
                result = build_fixture(mid)
                deliveries = innings_deliveries(result.match, 1)
                final = deliveries[-1]
                self.assertEqual(final['actual_delivery'], marker)
                self.assertEqual(final['runs'], {'batter': expected_runs, 'extras': 0,
                                                  'total': expected_runs})
                self.assertIsNone(final['boundary'])
                self.assertEqual(sum(d['runs']['total'] for d in deliveries), expected_total)
                self.assertTrue(any(n.get('rule_id') == 'final_delivery_overshoot'
                                    for n in result.match['meta']['normalization_notes']))
                card = load_fixture(mid)['details']['content']['innings'][1]
                striker = next(b for b in card['inningBatsmen']
                               if striker_name in (b['player'].get('longName') or b['player'].get('name') or ''))
                self.assertEqual(striker['runs'], 26 if mid == '375457' else 34)
                assert_scorecard_reconciles(self, result, mid)

    def test_trailing_post_innings_deliveries_are_dropped(self):
        result = build_fixture('566927')
        deliveries = innings_deliveries(result.match, 0)
        self.assertEqual([d['actual_delivery'] for d in deliveries], ['0.1', '0.2'])
        self.assertEqual(sum(d['runs']['total'] for d in deliveries), 2)
        self.assertEqual(sum(1 for d in deliveries if d['is_legal']), 2)
        self.assertEqual(validator.count_team_wickets(deliveries), 1)
        self.assertEqual(len(result.match['innings'][0]['overs']), 1)
        assert_scorecard_reconciles(self, result, '566927')

        result = build_fixture('1494256')
        deliveries = innings_deliveries(result.match, 0)
        self.assertEqual(len(deliveries), 25)
        self.assertEqual(deliveries[-1]['actual_delivery'], '3.6')
        self.assertFalse(any(d['actual_delivery'] == '4.1' for d in deliveries))
        self.assertEqual(sum(d['runs']['total'] for d in deliveries), 37)
        self.assertEqual(sum(1 for d in deliveries if d['is_legal']), 24)
        self.assertEqual(validator.count_team_wickets(deliveries), 0)
        self.assertEqual(len(result.match['innings'][0]['overs']), 4)
        self.assertTrue(any(n.get('rule_id') == 'trailing_post_innings_delivery'
                            for n in result.match['meta']['normalization_notes']))
        assert_scorecard_reconciles(self, result, '1494256')

    def test_single_phantom_no_ball_is_dropped(self):
        result = build_fixture('64926')
        inn = result.match['innings'][1]
        deliveries = innings_deliveries(result.match, 1)
        self.assertEqual(sum(d['runs']['total'] for d in deliveries), 183)
        self.assertEqual(sum(1 for d in deliveries if d['is_legal']), 248)
        self.assertEqual(sum(d['extras'].get('noballs', 0) for d in deliveries), 0)
        corrected = [d for d in deliveries if d['source_unique_marker'] == '23.05']
        self.assertEqual(len(corrected), 1)
        self.assertTrue(corrected[0]['is_legal'])
        self.assertEqual(corrected[0]['runs'], {'batter': 1, 'extras': 0, 'total': 1})
        self.assertEqual(corrected[0]['extras'], {})
        card = load_fixture('64926')['details']['content']['innings'][1]
        kallis = next(b for b in card['inningBowlers']
                      if 'Kallis' in (b['player'].get('name') or ''))
        pid = f"espn_{kallis['player']['objectId']}"
        balls = sum(1 for d in deliveries if d['bowler_id'] == pid and d['is_legal'])
        conceded = sum(d['runs']['batter'] + d['extras'].get('wides', 0)
                       + d['extras'].get('noballs', 0)
                       for d in deliveries if d['bowler_id'] == pid)
        self.assertEqual((balls, conceded), (36, 36))
        self.assertEqual(kallis['balls'], 36)
        self.assertEqual(kallis['conceded'], 36)
        self.assertTrue(any(n.get('rule_id') == 'single_phantom_no_ball'
                            for n in result.match['meta']['normalization_notes']))
        assert_scorecard_reconciles(self, result, '64926')


class HeldRuleNegativeTests(unittest.TestCase):
    def test_not_out_dismissal_kind_is_not_a_team_wicket(self):
        self.assertEqual(validator.count_team_wickets(
            [{'wickets': [{'kind': 'not out'}]}]), 0)

    def test_reconcile_leaves_matching_wicket_innings_alone(self):
        deliveries = [{
            'actual_delivery': '0.1', 'source_actual_delivery': '0.1',
            'is_legal': True, 'bowler_id': 'espn_1012',
            'wickets': [{'player_out_id': 'espn_1001', 'kind': 'caught'}],
        }]
        inn = {
            'wickets': 1,
            'inningBatsmen': [{
                'player': {'id': 1, 'objectId': 1001, 'name': 'Player 1'},
                'isOut': True, 'dismissalType': 1, 'fowOvers': 0.1,
            }],
        }
        before = json.dumps(deliveries, sort_keys=True)
        changed = held_rules.reconcile_scorecard_wickets(
            deliveries, inn, 1, {1: 'espn_1001'}, {1: {'name': 'Player 1'}},
            {'espn_1001': {}, 'espn_1012': {}}, {}, {1: 'caught'}, None,
        )
        self.assertFalse(changed)
        self.assertEqual(json.dumps(deliveries, sort_keys=True), before)

    def test_drop_trailing_ignores_mid_innings_extra_ball_and_trailing_wide(self):
        def raw(overs, runs, wicket=False, wide=0):
            return {'id': int(overs * 10), 'oversActual': overs, 'totalRuns': runs,
                    'batsmanRuns': runs, 'wides': wide, 'noballs': 0,
                    'totalInningRuns': runs, 'isWicket': wicket}
        # Mid-innings seven-ball-over shape: the third ball is a card wicket.
        balls = [raw(0.1, 1), raw(0.2, 1), raw(0.3, 0, wicket=True), raw(0.4, 0)]
        inn = {'balls': 2, 'runs': 2,
               'inningBatsmen': [{'isOut': True, 'fowOvers': 0.3}]}
        self.assertEqual(len(held_rules.drop_trailing_deliveries(balls, inn)), 4)
        # A trailing wide after the card legal-ball count is not a phantom ball.
        balls = [raw(0.1, 1), raw(0.2, 1), raw(0.2, 1, wide=1)]
        self.assertEqual(len(held_rules.drop_trailing_deliveries(balls, {'balls': 2, 'runs': 2})), 3)
        # A plain trailing delivery is dropped when the Nth legal total matches.
        balls = [raw(0.1, 1), raw(0.2, 1), raw(0.3, 3), raw(0.4, 0)]
        for index, ball in enumerate(balls):
            ball['totalInningRuns'] = [1, 2, 5, 5][index]
        kept = held_rules.drop_trailing_deliveries(balls, {'balls': 2, 'runs': 2})
        self.assertEqual([b['oversActual'] for b in kept], [0.1, 0.2])

    def test_single_phantom_no_ball_requires_full_scorecard_reconciliation(self):
        def raw(over, total, bat, nb=0):
            return {'id': int(over * 100), 'oversActual': over, 'bowlerPlayerId': 1,
                    'totalRuns': total, 'batsmanRuns': bat, 'noballs': nb,
                    'wides': 0, 'byes': 0, 'legbyes': 0, 'penalties': 0}
        balls = [raw(0.1, 1, 1), raw(0.2, 2, 1, nb=1)]
        inn = {'runs': 2, 'balls': 2, 'noballs': 0, 'extras': {'noballs': 0},
               'inningBowlers': [{'player': {'id': 1}, 'balls': 2, 'conceded': 2, 'noballs': 0}]}
        result = held_rules.normalize_single_phantom_no_ball(balls, inn)
        self.assertEqual(result[1]['noballs'], 0)
        self.assertEqual(result[1]['totalRuns'], 1)
        # A card no-ball or a bowler conceded mismatch keeps the source ball.
        bad = dict(inn, noballs=1)
        self.assertIs(held_rules.normalize_single_phantom_no_ball(balls, bad)[1], balls[1])
        bad_bowler = dict(inn, inningBowlers=[{'player': {'id': 1}, 'balls': 2,
                                               'conceded': 3, 'noballs': 0}])
        self.assertIs(held_rules.normalize_single_phantom_no_ball(balls, bad_bowler)[1], balls[1])

    def test_final_delivery_overshoot_requires_matching_striker_reduction(self):
        previous = {'is_legal': True, 'boundary': None, 'extras': {'byes': 42},
                    'runs': {'batter': 25, 'extras': 42, 'total': 67},
                    'batter_id': 'espn_1001', 'total_inning_runs': 67}
        delivery = {'is_legal': True, 'boundary': 'four', 'extras': {},
                    'runs': {'batter': 4, 'extras': 0, 'total': 4},
                    'batter_id': 'espn_1001', 'total_inning_runs': 71}
        inn = {'runs': 68, 'balls': 2,
               'inningBatsmen': [{'player': {'objectId': 1001}, 'runs': 27}]}
        self.assertFalse(held_rules.final_delivery_overshoot([previous, delivery], inn))
        self.assertEqual(delivery['runs']['total'], 4)
        # Striker figure confirms the three-run reduction only at 26.
        inn['inningBatsmen'][0]['runs'] = 26
        self.assertTrue(held_rules.final_delivery_overshoot([previous, delivery], inn))
        self.assertEqual(delivery['runs']['total'], 1)
        self.assertEqual(delivery['runs']['batter'], 1)
        self.assertIsNone(delivery['boundary'])

    def test_reconcile_refuses_striker_dismissal_on_another_batters_delivery(self):
        deliveries = [{
            'actual_delivery': '18.3', 'source_actual_delivery': '18.3',
            'is_legal': True, 'batter_id': 'espn_2002', 'bowler_id': 'espn_1012',
            'wickets': [],
        }]
        inn = {
            'wickets': 1,
            'inningBatsmen': [{
                'player': {'id': 1, 'objectId': 1001, 'name': 'Player 1'},
                'isOut': True, 'dismissalType': 2, 'fowOvers': 18.3,
            }],
        }
        changed = held_rules.reconcile_scorecard_wickets(
            deliveries, inn, 1, {1: 'espn_1001'}, {1: {'name': 'Player 1'}},
            {'espn_1001': {}, 'espn_2002': {}, 'espn_1012': {}}, {},
            {1: 'caught', 2: 'bowled'}, None,
        )
        self.assertFalse(changed)
        self.assertEqual(deliveries[0]['wickets'], [])
        # A non-striker dismissal (run out) is still allowed on the ball.
        inn['inningBatsmen'][0]['dismissalType'] = 4
        changed = held_rules.reconcile_scorecard_wickets(
            deliveries, inn, 1, {1: 'espn_1001'}, {1: {'name': 'Player 1'}},
            {'espn_1001': {}, 'espn_2002': {}, 'espn_1012': {}}, {},
            {1: 'caught', 4: 'run out'}, None,
        )
        self.assertTrue(changed)
        self.assertEqual(deliveries[0]['wickets'][0]['kind'], 'run out')

    def test_ignore_keeps_not_out_striker_when_card_outs_another_batter_at_marker(self):
        card_not_out = {(1, 7)}
        self.assertTrue(held_rules.ignore_commentary_wicket(card_not_out, 1, 7, 12))
        self.assertFalse(held_rules.ignore_commentary_wicket(
            card_not_out, 1, 7, 12, delivery_batter_id=7,
            card_out_ids_at_marker={8},
        ))
        self.assertTrue(held_rules.ignore_commentary_wicket(
            card_not_out, 1, 7, 12, delivery_batter_id=9,
            card_out_ids_at_marker={8},
        ))

    def test_code_12_card_not_out_and_code_11_retirement_classification(self):
        entry = {'isOut': False, 'dismissalType': 12, 'dismissalText': {'short': 'not out'}}
        self.assertTrue(held_rules.card_marks_not_out(entry))
        self.assertTrue(held_rules.ignore_commentary_wicket({(1, 7)}, 1, 7, 12))
        self.assertTrue(held_rules.ignore_commentary_wicket({(1, 7)}, 1, 7, None))
        self.assertFalse(held_rules.ignore_commentary_wicket({(1, 7)}, 1, 7, 11))
        self.assertFalse(held_rules.ignore_commentary_wicket({(1, 7)}, 1, 7, 13))


if __name__ == '__main__':
    unittest.main()
