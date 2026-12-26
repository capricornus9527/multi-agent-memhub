"""模拟两端存在同名第三方服务，按实际生成的参数启动本项目 stdio。"""
import asyncio
import json
from pathlib import Path
import tomllib

from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from memhub import platforms
from memhub.config import runtime
from memhub.migration_files import inspect_files
from tests.common import HubCase, ROOT, environment
from tests.test_mcp import expected_tools


class BrandPlatformTests(HubCase):
    def test_new_custom_default_and_explicit_legacy_key_survive_reload(self):
        card = platforms.save_platform(dict(id="demo", name="自定义"), root=self.root)
        self.assertEqual(card["server_name"], "capricornus_memobridge")
        self.assertIn("忆桥 MemoBridge 协作规则", card["rules_template"])
        platforms.save_platform(dict(id="codex", server_name="memhub"), root=self.root)
        platforms.save_platform(dict(id="demo", server_name="my-alias"), root=self.root)
        cards = {card["id"]: card for card in platforms.list_platforms(self.root)}
        self.assertEqual(list(tomllib.loads(cards["codex"]["previews"]["mcp_toml"])["mcp_servers"]),
                         ["memhub"])
        self.assertEqual(list(json.loads(cards["demo"]["previews"]["mcp_json"])["mcpServers"]),
                         ["my-alias"])

    def test_coexisting_third_party_entries_survive_both_real_stdio_launches(self):
        marker = self.hub.record("global", "fact", "两端共用标记", "隔离验证")
        paths = runtime(self.root)
        files = [Path(p) for p in platforms.generate_configs(paths)["files"]]
        third_party = {"command": "third-party", "env": {"KEEP": "untouched"}}
        original = {}
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            for file in files:
                host = paths.install_root / "integrations" / file.name
                text = file.read_text("utf-8")
                if file.suffix == ".toml":
                    text += '[mcp_servers.memhub]\ncommand="third-party"\n[mcp_servers.memhub.env]\nKEEP="untouched"\n'
                    servers = tomllib.loads(text)["mcp_servers"]
                else:
                    config = json.loads(text)
                    config["mcpServers"]["memhub"] = third_party
                    text = json.dumps(config)
                    servers = json.loads(text)["mcpServers"]
                original[host] = text.encode()
                host.write_bytes(original[host])
                self.assertEqual(servers["memhub"], third_party)
                runner.run(self._recall(servers["capricornus_memobridge"], marker["mid"], file.stem))
        report = inspect_files(paths.install_root, generated_for=paths)
        self.assertCountEqual(report["blocking_snippets"], ["integrations/codex.toml", "integrations/antigravity.json"])
        self.assertTrue(all(s["action"] == "merge" and "server_rename" not in s for s in report["snippets"]))
        self.assertEqual({path: path.read_bytes() for path in original}, original)

    async def _recall(self, server, mid, agent):
        params = StdioServerParameters(**server, cwd=ROOT, env=environment(self.root))
        async with Client(params, mode="auto", read_timeout_seconds=15) as client:
            self.assertCountEqual([tool.name for tool in (await client.list_tools()).tools], expected_tools(agent))
            result = await client.call_tool("memory_recall", {"scope": "global", "query": "两端共用标记"})
            self.assertFalse(result.is_error, result)
            self.assertEqual(json.loads(result.content[0].text)["items"][0]["mid"], mid)
