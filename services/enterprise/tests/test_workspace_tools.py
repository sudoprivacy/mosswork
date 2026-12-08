from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from django.test import SimpleTestCase
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from moss_harness.config import ModelConfig, ProviderConfig
from moss_harness.llm.factory import ChatModelFactory

from enterprise.harness import _run_graph


class WorkspaceToolsTest(SimpleTestCase):
    async def test_skill_file_workflow_and_connector_handoff(self):
        seen = {}
        advertised = set()

        class Model(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                for tool in tools:
                    advertised.add(
                        tool["function"]["name"] if isinstance(tool, dict) else tool.name
                    )
                return self

            def _generate(self, messages, *args, **kwargs):
                for message in messages:
                    if isinstance(message, ToolMessage):
                        seen[message.tool_call_id] = message
                return super()._generate(messages, *args, **kwargs)

        def call(name, **args):
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name}])

        model = Model(
            responses=[
                call("ls", path="/skills"),
                call("read_file", file_path="/skills/demo/SKILL.md"),
                call("write_file", file_path="/report.txt", content="draft"),
                call(
                    "edit_file", file_path="/report.txt", old_string="draft", new_string="verified"
                ),
                call("glob", pattern="*.txt"),
                call("grep", pattern="verified", path="/"),
                AIMessage(content="done"),
            ]
        )
        provider = ProviderConfig(
            id="p", base_url="http://localhost", api_key="test", models=[ModelConfig(id="m")]
        )
        session = str(uuid4())
        manifest = {
            "model": "p/m",
            "prompt": "Use workspace tools.",
            "capabilities": [
                {
                    "id": "demo",
                    "kind": "skill",
                    "name": "Checklist",
                    "instruction": "Review the report.",
                }
            ],
        }
        payload = dict(
            manifest=manifest,
            agent_id="1",
            mode="live",
            user_id=1,
            session_id=session,
            run_id=str(uuid4()),
            tool_result=None,
            question="Review",
            history=[],
        )
        bridge = Mock()
        with (
            TemporaryDirectory() as temp,
            self.settings(ENTERPRISE_WORKSPACE_ROOT=temp),
            patch.object(ChatModelFactory, "get_chat_model", return_value=model),
        ):
            result = await _run_graph(bridge, payload, provider)
            self.assertEqual(result["answer"], "done")
            bridge.assert_not_called()
            self.assertEqual(
                (Path(temp) / "1" / "live" / "1" / session / "report.txt").read_text(), "verified"
            )
            for name in ("ls", "read_file", "write_file", "edit_file", "glob", "grep"):
                self.assertIn(name, advertised)
                self.assertEqual(seen[name].status, "success", seen[name].content)
            self.assertIn("Review the report", str(seen["read_file"].content))
            self.assertIn("report.txt", str(seen["grep"].content))
            self.assertNotIn("execute", advertised)
            model.responses = [call("read_file", file_path="/report.txt"), call("cap_example")]
            model.i = 0
            manifest["capabilities"].append({"kind": "tool", "id": "example"})
            bridge.return_value = {
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "cap_example",
                            "description": "Example connector",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ]
            }
            result = await _run_graph(bridge, {**payload, "run_id": str(uuid4())}, provider)
            self.assertIn("verified", str(seen["read_file"].content))
            self.assertEqual(result["call"], {"capability_id": "example", "arguments": {}})
            bridge.assert_called_once()
