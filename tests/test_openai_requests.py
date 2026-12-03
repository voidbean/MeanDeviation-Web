"""通过本地 HTTP 替身检查实际发出的 OpenAI 请求，不使用线上凭据。"""
import json
import unittest
from itertools import product
from unittest.mock import patch

import httpx
from openai import BadRequestError, OpenAI

from services import ai
from services import ma55_review as review


CHAT_REPLY = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "完成"}}]}
CALL = {"type": "function_call", "id": "fc_1", "call_id": "call_1",
        "name": "get_moneyflow", "arguments": '{"code":"600000"}'}
REASONING = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"}
TEXT = {"type": "message", "role": "assistant", "content": [
    {"type": "output_text", "text": "分析完成", "annotations": []}]}
RESPONSES_TOOL_MODELS = (
    "gpt-6.1-sol", "gpt-6.2", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.2-astra-2026-12-01",
)


class OpenAIRequestTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.replies = []

        def respond(request):
            self.requests.append((request.url.path, json.loads(request.content)))
            status, body = self.replies.pop(0)
            return httpx.Response(status, json=body)

        client = OpenAI(api_key="test", base_url="https://test.invalid/v1",
                        http_client=httpx.Client(transport=httpx.MockTransport(respond)))
        self.addCleanup(client.close)
        for p in (patch.object(ai, "_make_openai_client", return_value=client),
                  patch.multiple(ai._cfg, AI_PROVIDER="openai", OPENAI_MODEL="gpt-6.1-sol",
                                 OPENAI_MAX_TOKENS=321)):
            p.start()
            self.addCleanup(p.stop)

    def test_simple_chat_uses_completion_limit_for_responses_tool_models(self):
        for model in RESPONSES_TOOL_MODELS:
            with self.subTest(model=model), patch.object(ai._cfg, "OPENAI_MODEL", model):
                self.requests.clear()
                self.replies.append((200, CHAT_REPLY))
                self.assertEqual(ai.call_ai_model("规则", "分析"), "完成")
                [(path, body)] = self.requests
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual(body["model"], model)
                self.assertEqual(body["max_completion_tokens"], 321)
                self.assertNotIn("max_tokens", body)

    def test_responses_tool_roundtrip_sync_and_streaming(self):
        messages = [{"role": "assistant", "content": "上轮结论"}, {"role": "user", "content": "再分析"}]
        for model, stream in product(RESPONSES_TOOL_MODELS, (False, True)):
            with (self.subTest(model=model, stream=stream), patch.object(ai._cfg, "OPENAI_MODEL", model),
                  patch.object(ai, "execute_tool", return_value="行情数据") as tool):
                self.requests.clear()
                self.replies[:] = [(200, {"status": "completed", "output": output})
                                   for output in ([REASONING, CALL], [TEXT])]
                if stream:
                    events = list(ai.call_ai_model_streaming("规则", messages))
                    self.assertEqual(events[-1], ("done", "分析完成"))
                    self.assertEqual("".join(t for k, t in events if k == "token"), "分析完成")
                else:
                    self.assertEqual(ai.call_ai_model_with_tools("规则", "再分析"), "分析完成")
                tool.assert_called_once_with("get_moneyflow", {"code": "600000"})
                self.assertEqual([path for path, _ in self.requests], ["/v1/responses"] * 2)
                first, second = (body for _, body in self.requests)
                if stream:
                    self.assertEqual(first["input"], messages)
                for body in (first, second):
                    self.assertEqual(body["model"], model)
                    self.assertEqual(body["max_output_tokens"], 321)
                    self.assertFalse(body["store"])
                    self.assertIn("reasoning.encrypted_content", body["include"])
                    self.assertEqual(body["instructions"], "规则")
                    self.assertIn("get_moneyflow", [tool["name"] for tool in body["tools"]])
                self.assertEqual(second["input"], first["input"] + [REASONING, CALL, {
                    "type": "function_call_output", "call_id": "call_1", "output": "行情数据"}])

    def test_incomplete_sol_response_does_not_execute_partial_call(self):
        self.replies.append((200, {"status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
                                   "output": [CALL]}))
        with patch.object(ai, "execute_tool") as tool, self.assertRaisesRegex(RuntimeError, "max_output_tokens"):
            ai.call_ai_model_with_tools("规则", "分析")
        tool.assert_not_called()

    def test_dated_agent_tool_roundtrip_on_both_openai_apis(self):
        code = "600000.SH"
        args = json.dumps({"ts_code":code})
        for model in ("gpt-6.2-astra", "legacy"):
            with self.subTest(model=model), patch.object(ai._cfg, "OPENAI_MODEL", model), patch.object(ai, "execute_tool") as live:
                self.requests.clear()
                if model == "legacy":
                    call = {"id":"call_1", "type":"function", "function":{"name": review.TOOL, "arguments":args}}
                    self.replies.extend([(200, {"choices":[{"finish_reason":"tool_calls", "message":{
                        "role":"assistant", "tool_calls":[call]}}]}), (200, CHAT_REPLY)])
                else:
                    call = dict(CALL, name=review.TOOL, arguments=args)
                    self.replies.extend((200, {"status":"completed", "output":v}) for v in ([REASONING, call], [TEXT]))
                item = dict(code=code, name="沪股", group="near", as_of="2026-12-02 15:00:00")
                self.assertIn("完成", review.analyze(item, "openai"))
                first, last = (body for _, body in self.requests)
                [tool] = first["tools"]
                self.assertEqual(tool.get("function", tool)["name"], review.TOOL)
                output = last["messages"][-1]["content"] if model=="legacy" else last["input"][-1]["output"]
                self.assertEqual(json.loads(output)["summary"]["as_of"], item["as_of"])
                live.assert_not_called()

    def test_legacy_tools_keep_chat_and_old_limit(self):
        for model in ("legacy", "gpt-6.2-astra-custom"):
            with self.subTest(model=model), patch.object(ai._cfg, "OPENAI_MODEL", model):
                self.requests.clear()
                self.replies.append((200, CHAT_REPLY))
                self.assertEqual(ai.call_ai_model_with_tools("规则", "分析"), "完成")
                [(path, body)] = self.requests
                self.assertEqual(path, "/v1/chat/completions")
                self.assertEqual(body["max_tokens"], 321)
                self.assertNotIn("max_completion_tokens", body)
                self.assertIn("function", body["tools"][0])

    def test_gateway_alias_retries_only_for_rejected_limit(self):
        with patch.object(ai._cfg, "OPENAI_MODEL", "alias"):
            for param in ("max_tokens", "tools"):
                with self.subTest(param=param):
                    self.requests.clear()
                    self.replies.append((400, {"error": {"param": param, "code": "unsupported_parameter",
                                                         "message": "unsupported"}}))
                    if param == "tools":
                        with self.assertRaises(BadRequestError):
                            ai.call_ai_model_with_tools("规则", "分析")
                        self.assertEqual(len(self.requests), 1)
                    else:
                        self.replies.append((200, CHAT_REPLY))
                        self.assertEqual(ai.call_ai_model_with_tools("规则", "分析"), "完成")
                        (_, first), (_, second) = self.requests
                        self.assertEqual(first.pop("max_tokens"), second.pop("max_completion_tokens"))
                        self.assertEqual(first, second)
