"""AnthropicMessages request and response mapping, its config and its limits. A stubbed send, no network."""

import json
import tempfile
import unittest
import urllib.error
from email.message import Message as Headers
from typing import Any

from t6.apps.server.llm import LLMService, service_from_env
from t6.integrations.llm import (
    AnthropicMessages,
    ConfigError,
    Image,
    LLMConfig,
    Message,
    OpenAIChat,
    ProviderError,
    RateLimited,
    ToolSpec,
)
from t6.integrations.llm.api import LLMRunInput
from t6.integrations.llm.testing import FakeProvider
from t6.privacy import Project, Registry

SECRET = "test-key"
REQUEST: list[Message] = [
    {"role": "system", "content": "Be brief."},
    {"role": "system", "content": "Return JSON."},
    {"role": "user", "content": "one"},
    {"role": "assistant", "content": "{}"},
    {"role": "user", "content": "two"},
]


def reply(text: str = '{"a": 1}', stop: str = "end_turn", **extra: object) -> bytes:
    return json.dumps({
        "model": "claude-sonnet-5-6", "stop_reason": stop,
        "content": [{"type": "thinking", "thinking": "", "signature": "x"}, {"type": "text", "text": text}],
        "usage": {"input_tokens": 12, "output_tokens": 3}, **extra,
    }).encode()


class Recorder:
    def __init__(self, response: bytes = b"", error: BaseException | None = None) -> None:
        self.response, self.error = response, error
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    def __call__(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> bytes:
        self.requests.append((url, headers, json.loads(body)))
        if self.error is not None:
            raise self.error
        return self.response


def provider(send: Recorder, **options: Any) -> AnthropicMessages:
    return AnthropicMessages(base_url="https://api.anthropic.example/v1/", api_key=SECRET, model="claude-sonnet-5-6", send=send, **options)


class AnthropicMessagesTests(unittest.TestCase):
    def test_sends_system_apart_and_no_field_the_model_refuses(self) -> None:
        send = Recorder(reply())
        provider(send, effort="low").complete(REQUEST, timeout=5, zdr=True)
        url, headers, body = send.requests[0]
        self.assertEqual(url, "https://api.anthropic.example/v1/messages")
        self.assertEqual((headers["x-api-key"], headers["anthropic-version"]), (SECRET, "2023-06-01"))
        self.assertNotIn("Authorization", headers)
        self.assertEqual(body, {
            "model": "claude-sonnet-5-6", "max_tokens": 16_000, "system": "Be brief.\n\nReturn JSON.",
            "messages": [{"role": "user", "content": "one"}, {"role": "assistant", "content": "{}"}, {"role": "user", "content": "two"}],
            "output_config": {"effort": "low"},
        })

    def test_leaves_out_effort_and_system_when_there_are_none(self) -> None:
        send = Recorder(reply())
        provider(send).complete([{"role": "user", "content": "x"}], timeout=5)
        self.assertEqual(set(send.requests[0][2]), {"model", "max_tokens", "messages"})

    def test_reads_the_text_the_model_and_the_tokens(self) -> None:
        done = provider(Recorder(reply())).complete(REQUEST, timeout=5)
        self.assertEqual((done.content, done.model, done.tokens.prompt, done.tokens.completion), ('{"a": 1}', "claude-sonnet-5-6", 12, 3))

    def test_a_reply_that_did_not_end_normally_is_an_error(self) -> None:
        for stop, said in (("refusal", "refusal"), ("max_tokens", "max_tokens"), ("pause_turn", "other")):
            with self.subTest(stop), self.assertRaisesRegex(ProviderError, said):
                provider(Recorder(reply(stop=stop))).complete(REQUEST, timeout=5)

    def test_unreadable_replies_are_errors(self) -> None:
        for raw in (b"no json", b"[]", b"{}", b'{"stop_reason": "end_turn", "content": [{"type": "text"}]}', b'{"stop_reason": "end_turn", "content": null}'):
            with self.subTest(raw), self.assertRaises(ProviderError):
                provider(Recorder(raw)).complete(REQUEST, timeout=5)

    def test_http_errors_keep_the_wait_and_never_the_body(self) -> None:
        headers = Headers()
        headers["Retry-After"] = "7"
        with self.assertRaises(RateLimited) as limited:
            provider(Recorder(error=urllib.error.HTTPError("u", 429, "slow", headers, None))).complete(REQUEST, timeout=5)
        self.assertEqual(limited.exception.retry_after, 7)
        with self.assertRaises(ProviderError) as failed:
            provider(Recorder(error=urllib.error.HTTPError("u", 400, "Jane Doe", Headers(), None))).complete(REQUEST, timeout=5)
        self.assertEqual(str(failed.exception), "HTTP 400")

    def test_images_and_tools_are_refused_before_sending(self) -> None:
        send = Recorder(reply())
        with self.assertRaisesRegex(ProviderError, "image"):
            provider(send).complete([{"role": "user", "content": "x", "image": Image(b"1")}], timeout=5)
        with self.assertRaisesRegex(ProviderError, "tools"):
            provider(send).complete(REQUEST, timeout=5, tools=[ToolSpec("t", "d")])
        with self.assertRaisesRegex(ProviderError, "tools"):
            provider(send).complete([{"role": "tool", "content": "x", "tool_call_id": "1"}], timeout=5)
        self.assertEqual(send.requests, [])


def config(**entry: Any) -> dict[str, Any]:
    return {"default": "claude", "providers": {"claude": {
        "api": "anthropic", "base_url": "https://api.anthropic.example/v1", "model": "claude-sonnet-5-6",
        "retention": "unknown", "api_key_env": "CLAUDE_KEY", **entry}}}


class AnthropicConfigTests(unittest.TestCase):
    def test_api_picks_the_transport_and_openai_stays_the_default(self) -> None:
        env = {"CLAUDE_KEY": SECRET}
        send = Recorder(reply())
        built = LLMConfig.from_mapping(config(effort="medium")).provider_for("", env=env, send=send)
        self.assertIsInstance(built, AnthropicMessages)
        built.complete(REQUEST, timeout=5)
        self.assertEqual(send.requests[0][2]["output_config"], {"effort": "medium"})
        plain = config()
        del plain["providers"]["claude"]["api"]
        self.assertIsInstance(LLMConfig.from_mapping(plain).provider_for("", env=env), OpenAIChat)

    def test_wrong_values_stop_the_start(self) -> None:
        wrong: tuple[dict[str, Any], ...] = ({"api": "claude"}, {"effort": "huge"}, {"effort": None}, {"api": "openai", "effort": "low"}, {"json_mode": False},
                                             {"reasoning": False}, {"supports_images": True}, {"only_tasks": []}, {"only_tasks": "brief"}, {"only_tasks": [""]},
                                             {"hide_projects": "yes"})
        for entry in wrong:
            with self.subTest(entry), self.assertRaises(ConfigError):
                LLMConfig.from_mapping(config(**entry))


class OnlyTasksTests(unittest.TestCase):
    """A provider without zero retention serves only the tasks named for it, however a call reaches it."""

    def run_task(self, service: LLMService, task: str, meta: dict[str, Any] | None = None, **options: Any) -> Any:
        return service._run(LLMRunInput(task_name=task, prompt_template="Do {input}", input_text="x", masking_preset="names",
                                        output_schema={"type": "object"}, temperature_zero=True, **options), meta)

    def test_only_the_named_task_reaches_the_provider(self) -> None:
        claude = FakeProvider(model="claude-sonnet-5-6", retention="unknown").reply("{}")
        main = FakeProvider(model="main-model")
        service = LLMService({"main": main, "claude": claude}, "main", Registry(), min_retention_by_provider={"claude": "unknown"},
                             tasks={"other": "claude"}, only_tasks={"claude": ["brief"]})
        for task, hint in (("leaves", "claude-sonnet-5-6"), ("other", None)):
            refused = self.run_task(service, task, model_hint=hint)
            self.assertEqual((refused.outcome, refused.rule), ("refused", "policy"))
        self.assertEqual(claude.calls, [])
        # A caller that asks for zero retention is still refused: the provider does not promise it.
        self.assertEqual(self.run_task(service, "brief", model_hint="claude-sonnet-5-6", require_zdr=True).rule, "policy")
        meta: dict[str, Any] = {}
        done = self.run_task(service, "brief", meta, model_hint="claude-sonnet-5-6")
        self.assertEqual((done.outcome, done.result.provider, done.result.zdr), ("done", "claude", False))
        self.assertEqual(meta["temperature"], "provider_default")

    def test_the_limit_is_read_from_the_file(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
            json.dump({"llm": config(only_tasks=["brief"]), "privacy_registry": {}, "provider_min_retention": {"claude": "unknown"}}, file)
            file.flush()
            service = service_from_env({"T6_LLM_CONFIG": file.name, "CLAUDE_KEY": SECRET})
        assert service is not None
        self.assertEqual(self.run_task(service, "leaves").rule, "policy")
        self.assertEqual(service.only_tasks, {"claude": frozenset({"brief"})})


class HideProjectsTests(unittest.TestCase):
    """A provider with ``hide_projects`` never sees a Project name, also not one the call allows."""

    registry = Registry(projects=[Project("The Velmora Day", code="VMD"), Project("Home"), Project("Quillon Nights")])
    text = "The Velmora Day (VMD): Velmora trailer delivered, same editor as Home and Quillon Nights"

    def ask(self, hide: tuple[str, ...], reply_text: str) -> tuple[Any, str, dict[str, Any]]:
        fake = FakeProvider().reply(json.dumps({"text": reply_text}))
        service = LLMService({"claude": fake}, "claude", self.registry, hide_projects=hide)
        meta: dict[str, Any] = {}
        done = service._run(LLMRunInput(task_name="brief", prompt_template="Do {input}", input_text=self.text, masking_preset="strict",
                                        restore="per_field", output_schema={"type": "object"}, allow_projects=["The Velmora Day", "VMD"]), meta)
        return done, json.dumps([call.messages for call in fake.calls]), meta

    def test_the_allowed_project_its_words_and_ordinary_names_are_hidden_and_restored(self) -> None:
        done, sent, meta = self.ask(("claude",), "[project 3] trailer delivered for [project 1]")
        for name in ("Velmora", "VMD", "Home", "Quillon"):
            self.assertNotIn(name, sent)
        self.assertEqual(done.result.output, {"text": "Velmora trailer delivered for The Velmora Day"})
        self.assertIs(meta["hide_projects"], True)

    def test_without_it_the_allowed_project_stays_readable(self) -> None:
        _, sent, meta = self.ask((), "ok")
        self.assertIn("The Velmora Day (VMD): Velmora trailer", sent)
        self.assertNotIn("Quillon", sent)
        self.assertNotIn("hide_projects", meta)

    def test_an_unregistered_project_is_refused_before_anything_is_sent(self) -> None:
        fake = FakeProvider()
        service = LLMService({"claude": fake}, "claude", Registry(), hide_projects=["claude"])
        refused = service._run(LLMRunInput(task_name="brief", prompt_template="Do {input}", input_text=self.text, masking_preset="strict",
                                           output_schema={"type": "object"}, allow_projects=["The Velmora Day"]))
        self.assertEqual((refused.outcome, fake.calls), ("refused", []))

    def test_it_is_read_from_the_file(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
            json.dump({"llm": config(hide_projects=True), "privacy_registry": {}, "provider_min_retention": {"claude": "unknown"}}, file)
            file.flush()
            service = service_from_env({"T6_LLM_CONFIG": file.name, "CLAUDE_KEY": SECRET})
        assert service is not None
        self.assertEqual(service.hide_projects, frozenset({"claude"}))


if __name__ == "__main__":
    unittest.main()
