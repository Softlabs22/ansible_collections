from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from ansible_collections.softlabs.cloudflare.plugins.module_utils.zone_lookup import resolve_zone_id


def zone(name, account_id, zone_id, status):
    return SimpleNamespace(
        name=name, account=SimpleNamespace(id=account_id), id=zone_id, status=status
    )


class ZoneLookupTest(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.active_zone = zone("example.com", "source-account", "source-zone", "active")
        self.pending_zone = zone("example.com", "target-account", "target-zone", "pending")

    def test_selects_pending_zone_regardless_of_response_order(self):
        orders = ([self.active_zone, self.pending_zone], [self.pending_zone, self.active_zone])
        for order in orders:
            with self.subTest(order=[candidate.status for candidate in order]):
                self.client.zones.list.reset_mock(return_value=True)
                self.client.zones.list.return_value = iter(order)
                self.assertEqual(
                    resolve_zone_id(self.client, "example.com", "target-account"), "target-zone"
                )
                self.client.zones.list.assert_called_once_with(
                    name="example.com", account={"id": "target-account"}, match="all"
                )

    def test_rejects_nonmatching_name_or_account(self):
        wrong_name = zone("other.example.com", "target-account", "another-zone", "active")
        self.client.zones.list.return_value = iter([self.active_zone, wrong_name])
        with self.assertRaisesRegex(ValueError, "does not exist in account 'target-account'"):
            resolve_zone_id(self.client, "example.com", "target-account")

    def test_rejects_multiple_matches_in_requested_account(self):
        duplicate = zone("example.com", "target-account", "other-zone", "active")
        self.client.zones.list.return_value = iter([self.pending_zone, duplicate])
        with self.assertRaisesRegex(ValueError, "Multiple zones named"):
            resolve_zone_id(self.client, "example.com", "target-account")

    def test_name_only_lookup_requires_a_unique_match(self):
        self.client.zones.list.return_value = iter([self.active_zone, self.pending_zone])
        with self.assertRaisesRegex(ValueError, "Multiple zones named.*zone_account_id"):
            resolve_zone_id(self.client, "example.com")

    def test_name_only_lookup_rejects_missing_zone(self):
        self.client.zones.list.return_value = iter([self.active_zone])
        with self.assertRaisesRegex(ValueError, "does not exist"):
            resolve_zone_id(self.client, "missing.example.com")

    def test_name_only_lookup_supports_a_single_match(self):
        self.client.zones.list.return_value = iter([self.active_zone])
        self.assertEqual(resolve_zone_id(self.client, "example.com"), "source-zone")
        self.client.zones.list.assert_called_once_with(name="example.com")

    def test_empty_account_fails_before_lookup(self):
        with self.assertRaisesRegex(ValueError, "zone_account_id must not be empty"):
            resolve_zone_id(self.client, "example.com", " ")
        self.client.zones.list.assert_not_called()
