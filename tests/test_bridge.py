import asyncio
import re
import unittest
from pathlib import Path

from bridge import BrowserBridge, READ_ONLY
from market import Pause


class BridgeTest(unittest.IsolatedAsyncioTestCase):
    def test_extension_whitelist_covers_server_read_only(self):
        source = (Path(__file__).resolve().parent.parent / "extension" / "connect.js").read_text(encoding="utf-8")
        match = re.search(r"const allowed = new Set\(\[(.*?)\]\)", source, re.S)
        allowed = set(re.findall(r'"([^"]+)"', match.group(1)))
        self.assertTrue(set(READ_ONLY) <= allowed,
                        f"extension whitelist misses: {sorted(set(READ_ONLY) - allowed)}")

    async def test_read_only_endpoints(self):
        bridge = BrowserBridge()
        with self.assertRaises(Pause):
            await bridge.call("order/instance/create/payg", {}, "1")
        self.assertTrue(bridge.jobs.empty())

    async def test_query_and_disconnect(self):
        bridge = BrowserBridge()
        read = asyncio.create_task(bridge.call("machine/gpu_type", None, None))
        job = await bridge.jobs.get()
        self.assertEqual(job["endpoint"], "machine/gpu_type")
        bridge.pending[job["id"]].set_result({"code": "Success", "data": []})
        self.assertEqual((await read)["data"], [])
        read = asyncio.create_task(bridge.call("instance/snapshot?instance_uuid=source", None, "1"))
        job = await bridge.jobs.get()
        self.assertEqual(job["endpoint"], "instance/snapshot?instance_uuid=source")
        bridge.pending[job["id"]].set_result({"code": "Success", "data": {}})
        self.assertEqual((await read)["data"], {})
        read = asyncio.create_task(bridge.call("image/all", {}, "1"))
        await bridge.jobs.get()
        bridge.disconnect()
        with self.assertRaises(Pause):
            await read
        self.assertFalse(bridge.pending)
