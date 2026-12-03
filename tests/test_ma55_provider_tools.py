"""用真实 SDK 的请求格式验证只读 MA55 工具；模型和行情服务均不联网。"""
import json
import unittest
from unittest.mock import patch

import google.generativeai as genai
from google.generativeai import client as genai_client
import anthropic
import httpx

from services import ai
from services import ma55_review as review


TOOL = "get_ma55_reference"


class Ma55ProviderToolTests(unittest.TestCase):
    def test_scoped_agent_gemini_and_claude_roundtrip_only_archived_evidence(self):
        item = dict(name="样本", code="600000.SH", group="near", as_of="2026-12-02 15:00:00")
        args = {"ts_code":item["code"]}
        def gem_reply(part):
            return genai.protos.GenerateContentResponse(candidates=[
                {"content":{"role":"model", "parts":[part]}, "finish_reason":"STOP"}])
        with (patch.object(genai, "configure"), patch.object(genai_client, "get_default_generative_client") as client,
              patch.object(ai, "execute_tool") as live):
            send = client.return_value.generate_content
            send.side_effect = [gem_reply({"function_call":{"name":review.TOOL, "args":args}}), gem_reply({"text":"复核完成"})]
            self.assertEqual(review.analyze(item, "gemini"), "复核完成")
            first, last = (c.args[0] for c in send.call_args_list)
            [declaration] = first.tools[0].function_declarations
            self.assertEqual(declaration.name, review.TOOL)
            response = last.contents[-1].parts[0].function_response
            self.assertEqual(json.loads(response.response["result"])["summary"]["as_of"], item["as_of"])
            live.assert_not_called()

        requests = []
        def respond(req):
            requests.append(json.loads(req.content))
            call = len(requests) == 1
            return httpx.Response(200, json={
                "id":"msg_1", "type":"message", "role":"assistant", "model":"test",
                "stop_reason":"tool_use" if call else "end_turn", "usage":{"input_tokens":5, "output_tokens":5},
                "content":([{"type":"tool_use", "id":"u1", "name":review.TOOL, "input":args}]
                           if call else [{"type":"text", "text":"复核完成"}])})
        with anthropic.Anthropic(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(respond))) as local:
            with patch.object(anthropic, "Anthropic", return_value=local), patch.object(ai, "execute_tool") as live:
                self.assertEqual(review.analyze(item, "claude"), "复核完成")
                self.assertEqual([t["name"] for t in requests[0]["tools"]], [review.TOOL])
                result = requests[1]["messages"][-1]["content"][0]
                self.assertEqual(result["type"], "tool_result")
                self.assertEqual(json.loads(result["content"])["summary"]["code"], item["code"])
                live.assert_not_called()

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
