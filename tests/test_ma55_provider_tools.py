"""用真实 SDK 的请求格式验证只读 MA55 工具；模型和行情服务均不联网。"""
import unittest
from unittest.mock import patch

import google.generativeai as genai
from google.generativeai import client as genai_client

from services import ai


TOOL = "get_ma55_reference"


class Ma55ProviderToolTests(unittest.TestCase):
    def test_all_providers_declare_a_required_stock_code(self):
        [claude] = [t for t in ai._build_claude_tools() if t["name"] == TOOL]
        [openai] = [t["function"] for t in ai._build_openai_tools() if t["function"]["name"] == TOOL]
        for schema in (claude["input_schema"], openai["parameters"]):
            self.assertEqual(schema["required"], ["ts_code"])
            self.assertEqual(schema["properties"]["ts_code"]["type"], "string")
        [gemini] = [t for t in ai._build_gemini_tools().function_declarations if t.name == TOOL]
        self.assertEqual(list(gemini.parameters.required), ["ts_code"])
        self.assertEqual(gemini.parameters.properties["ts_code"].type_, genai.protos.Type.STRING)

    def test_gemini_sync_and_stream_send_the_readonly_result_back(self):
        args = {"ts_code": "600000.SH"}
        result = '{"ma55_closed":null}'

        def reply(part):
            return genai.protos.GenerateContentResponse(candidates=[
                {"content": {"role": "model", "parts": [part]}, "finish_reason": "STOP"}
            ])

        for streaming in (False, True):
            with self.subTest(streaming=streaming), patch.object(ai._cfg, "AI_PROVIDER", "gemini"), \
                    patch.object(genai, "configure"), patch.object(genai_client, "get_default_generative_client") as client, \
                    patch.object(ai, "execute_tool", return_value=result) as execute:
                send = client.return_value.generate_content
                send.side_effect = [reply({"function_call": {"name": TOOL, "args": args}}), reply({"text": "没有参考"})]
                if streaming:
                    events = list(ai.call_ai_model_streaming("规则", [{"role": "user", "content": "观察"}]))
                    self.assertEqual(events[-1], ("done", "没有参考"))
                else:
                    self.assertEqual(ai.call_ai_model_with_tools("规则", "观察"), "没有参考")
                execute.assert_called_once_with(TOOL, args)
                self.assertEqual(send.call_count, 2)
                response = send.call_args.args[0].contents[-1].parts[0].function_response
                self.assertEqual(response.name, TOOL)
                self.assertEqual(response.response["result"], result)
