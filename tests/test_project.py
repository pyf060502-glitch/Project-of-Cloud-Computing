import json
import unittest

from rental.adapters.demo import DOCS, load_demo
from rental.agents import Role


class ProjectTests(unittest.TestCase):
    def test_demo_v1(self):
        listings, leases, booking = load_demo()
        self.assertEqual(booking["provider_mode"], "simulated")
        self.assertEqual((len(listings), len(leases), len(booking["slots"])), (8, 8, 3))

    def test_roles_match_tool_protocol(self):
        path = DOCS / "12-智能体接口与协作协议/05-通信协议/tools.schema.json"
        schema = json.loads(path.read_text(encoding="utf-8"))
        roles = schema["$defs"]["Call"]["properties"]["role"]["enum"]
        self.assertCountEqual([role.value for role in Role], roles)
