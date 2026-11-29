import unittest

from src import validator


class WicketSemanticsTests(unittest.TestCase):
    def count(self, kind):
        counter = getattr(validator, 'count_team_wickets', None)
        self.assertTrue(callable(counter), 'Team wicket counter is not implemented')
        return counter([{'wickets': [{'kind': kind}]}])

    def test_retired_hurt_is_not_team_wicket(self):
        self.assertEqual(self.count('retired hurt'), 0)
        self.assertEqual(self.count('retired not out'), 0)

    def test_retired_out_counts(self):
        self.assertEqual(self.count('retired out'), 1)

    def test_run_out_counts_for_team(self):
        self.assertEqual(self.count('run out'), 1)

    def test_unknown_kind_requires_review(self):
        with self.assertRaises(ValueError):
            self.count('unmapped_kind')


if __name__ == '__main__':
    unittest.main()
