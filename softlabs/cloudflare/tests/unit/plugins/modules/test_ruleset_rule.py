"""Exercise the Cloudflare 4.x SDK without a live account."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import httpx
from ansible.module_utils import basic
from cloudflare import Cloudflare

from ansible_collections.softlabs.cloudflare.plugins.modules import cloudflare_ruleset_rule as module


class RulesetRuleTest(unittest.TestCase):
    def setUp(self):
        self.params = {
            "zone_name": "example.com",
            "zone_account_id": "target-account",
            "ruleset_name": "entrypoint",
            "phase": "http_request_late_transform",
            "ref": "origin_auth_header",
            "action": "rewrite",
            "expression": "true",
            "action_parameters": {"headers": {"X-Origin-Auth": {"operation": "set", "value": "test"}}},
        }
        self.rules = []
        self.writes = []
        self.read_status = 404
        self.return_rules = True
        client = httpx.Client(transport=httpx.MockTransport(self.respond))
        self.cf = Cloudflare(api_token="test", base_url="https://example.test/client/v4", http_client=client, max_retries=0)
        self.addCleanup(client.close)

    def respond(self, request):
        if request.url.path == "/client/v4/zones":
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["name"], "example.com")
            self.assertEqual(request.url.params["account.id"], "target-account")
            self.assertEqual(request.url.params["match"], "all")
            if "page" in request.url.params:
                return httpx.Response(200, json={"success": True, "result": []})
            zones = [
                {"id": "old", "account": {"id": "source-account"}, "name": "example.com", "status": "active"},
                {"id": "new", "account": {"id": "target-account"}, "name": "example.com", "status": "pending"},
            ]
            return httpx.Response(200, json={"success": True, "result": zones})
        self.assertEqual(request.url.path, "/client/v4/zones/new/rulesets/phases/http_request_late_transform/entrypoint")
        if request.method == "GET":
            if self.read_status != 200:
                return httpx.Response(self.read_status, json={"success": False, "errors": []})
        else:
            self.writes.append(request.method)
            self.assertEqual(request.method, "PUT")
            self.rules = [dict(rule, id="rule-id") for rule in json.loads(request.content)["rules"]]
            self.read_status = 200
        response = {"id": "ruleset-id", "rules": self.rules if self.return_rules else []}
        return httpx.Response(200, json={"success": True, "result": response})

    def run_rule(self, check=False, expected_exit=0):
        data = {"ANSIBLE_MODULE_ARGS": dict(self.params, _ansible_check_mode=check)}
        output = io.StringIO()
        with patch.object(basic, "_ANSIBLE_ARGS", json.dumps(data).encode()), \
                patch.object(module, "Cloudflare", return_value=self.cf), \
                redirect_stdout(output), self.assertRaises(SystemExit) as done:
            module.run_module()
        self.assertEqual(done.exception.code, expected_exit, output.getvalue())
        return json.loads(output.getvalue())

    def test_check_create_and_repeat_in_pending_zone(self):
        preview = self.run_rule(check=True)
        self.assertEqual(preview["zone_id"], "new")
        self.assertEqual(self.writes, [])
        self.assertTrue(self.run_rule()["changed"])
        self.assertFalse(self.run_rule()["changed"])
        self.assertEqual(self.writes, ["PUT"])
        self.assertEqual([rule["ref"] for rule in self.rules], ["origin_auth_header"])
        self.assertEqual(self.rules[0]["action_parameters"], self.params["action_parameters"])

    def test_write_must_return_the_expected_ref(self):
        self.return_rules = False
        result = self.run_rule(expected_exit=1)
        self.assertTrue(result["changed"])
        self.assertIn("origin_auth_header", result["msg"])

    def test_account_level_rule_skips_zone_lookup(self):
        del self.params["zone_name"]
        del self.params["zone_account_id"]
        self.params["account_id"] = "other-account"
        with patch.object(self.cf.rulesets.phases, "get", return_value=None) as get:
            result = self.run_rule(check=True)
        get.assert_called_once_with(ruleset_phase=self.params["phase"], account_id="other-account", zone_id=None)
        self.assertNotIn("zone_id", result)

    def test_failed_read_must_not_replace_an_entrypoint(self):
        self.read_status = 403
        result = self.run_rule(expected_exit=1)
        self.assertIn("403", result["msg"])
        self.assertEqual(self.writes, [])
