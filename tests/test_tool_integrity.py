"""Tool routing, argument integrity and stream boundaries (no API key or network)."""
import io
import json
import unittest
from unittest.mock import patch

from emutools import engine, wire
from emutools.core import CanonMessage, CanonRequest, Config, ToolDef
from emutools.protocol import StreamToolParser, extract_tool_calls


def tool(name, /, **properties):
    return ToolDef(name, schema={
        "type": "object", "required": list(properties),
        "properties": {k: {"type": v} for k, v in properties.items()},
    })


TOOLS = {
    "Read": tool("Read", file_path="string"),
    "Search": tool("Search", name="string", input="object"),
    "List": tool("List"),
}
READ = {"file_path": "test.txt"}
GOOD = '<tool_call>{"name":"Read","arguments":{"file_path":"test.txt"}}</tool_call>'


def request(**kwargs):
    return CanonRequest(model="test", messages=[CanonMessage("user", "go")],
                        tools=list(TOOLS.values()), **kwargs)


def pairs(calls):
    return [(call.name, call.args) for call in calls]


class Boundaries(unittest.TestCase):
    def check(self, raw, text, expected):
        visible, calls = extract_tool_calls(raw, TOOLS)
        self.assertEqual((visible, pairs(calls)), (text, expected))
        for cut in range(1, len(raw)):
            with self.subTest(cut=cut):
                parser = StreamToolParser(TOOLS)
                pieces = parser.feed(raw[:cut]) + parser.feed(raw[cut:])
                tail, calls = parser.finish()
                self.assertEqual(("".join(pieces + tail).strip(), pairs(calls)), (text, expected))

    def test_tag_selects_tool_even_if_a_parameter_names_another_tool(self):
        args = {"name": "Read", "input": READ}
        self.check('<tool_call name="search">' + json.dumps(args) + '</tool_call>',
                   "", [("Search", args)])

    def test_unambiguous_redundant_envelope_still_works(self):
        self.check('<invoke name="Read">{"arguments":{"file_path":"test.txt"}}</invoke>',
                   "", [("Read", READ)])

    def test_json_field_order_does_not_affect_bare_call_detection(self):
        fn = {"name": "Read", "arguments": json.dumps(READ)}
        for envelope in ({"arguments": READ, "name": "Read"},
                         {"id": "x", "type": "function", "function": fn},
                         {"index": 0, "function": fn}):
            self.check("Ready.\n" + json.dumps(envelope), "Ready.", [("Read", READ)])

    def test_unknown_trailing_envelope_reaches_validation_after_prose(self):
        raw = 'Ready.\n{"name":"NotRegisteredXYZ","arguments":{}}'
        self.check(raw, "Ready.", [("NotRegisteredXYZ", {})])
        example = raw + "\nThis is a data sample."
        self.check(example, example, [])

    def test_nameless_object_needs_a_real_end_of_stream(self):
        raw = "Example:\n" + json.dumps(READ)
        parser = StreamToolParser(TOOLS)
        parser.feed(raw)
        self.assertFalse(parser.calls, "a chunk boundary is not EOF")
        self.assertEqual(pairs(parser.finish()[1]), [("Read", READ)])
        raw += "\nThis object is data."
        self.check(raw, raw, [])

    def test_array_members_and_source_examples_are_not_calls(self):
        call = json.dumps({"name": "Read", "arguments": READ})
        fence = chr(96) * 3
        for raw in ("[\n" + call + "\n]", '{"rows":[\n' + call + "\n]}",
                    fence + "python\n" + call + "\n" + fence):
            self.check(raw, raw, [])

    def test_source_example_next_to_a_call_keeps_both_fences(self):
        fence = chr(96) * 3
        sample = fence + "python\n" + GOOD + "\n" + fence
        self.check(sample + "\n" + GOOD, sample, [("Read", READ)])
        self.check(GOOD + "\n" + sample, sample, [("Read", READ)])

    def test_only_the_last_segment_can_imply_a_tool(self):
        sample = 'Example:\n{"file_path":"example.txt"}'
        self.check(sample + "\n" + GOOD, sample, [("Read", READ)])

    def test_an_earlier_long_code_fence_still_counts(self):
        prefix = "~~~python\n" + "x" * 21000 + "\n"
        parser = StreamToolParser(TOOLS)
        parser.feed(prefix)
        parser.feed(GOOD + "\n")
        parser.feed(json.dumps({"name": "Read", "arguments": READ}) + "\n~~~")
        self.assertFalse(parser.finish()[1])


def completion(text):
    return {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}


def chunks(text):
    for piece in text:
        yield {"text": piece}
    yield {"finish": "stop"}


class RejectedMarkup(unittest.TestCase):
    BAD = 'Checking.\n<tool_call>' + json.dumps(
        {"name": "Read", "arguments": '{"file_path":"unfinished'}
    ) + '</tool_call>'

    def test_malformed_arguments_do_not_become_successful_calls_or_prose(self):
        cfg = Config(loop_retry=False)
        for text in (self.BAD, 'Checking.\n<tool_call>{broken}</tool_call>',
                     'Checking.\n{"name":"Read","arguments":null}',
                     'Checking.\n{"name":"Read","arguments":{"file_path":"cut',
                     'Checking.\n{"id":"x","function":{"name":"Read","arguments":"not json"}}',
                     'Checking.\n<tool_call>{"name":"Read","arguments":"not json"}</tool_call>',
                     'Checking.\n<tool_call>{"name":"List","arguments":null}</tool_call>',
                     'Checking.\n<tool_call>{"name":"List","arguments":[]}</tool_call>',
                     'Checking.\n<tool_call>{"name":"Read","arguments":{"file_path":"cut',
                     'Checking.\n<arg name="file_path">test.txt</arg>'):
            with self.subTest(text=text):
                with patch.object(engine, "upstream_complete", return_value=completion(text)):
                    with self.assertRaises(wire.UpstreamError) as caught:
                        engine.run_turn(request(), cfg)
                self.assertEqual(caught.exception.status, 529)
                with patch.object(engine, "upstream_stream", return_value=chunks(text)):
                    emitted = []
                    with self.assertRaises(wire.UpstreamError) as caught:
                        emitted.extend(engine.run_turn_stream(request(stream=True), cfg))
                self.assertEqual(caught.exception.status, 529)
                self.assertFalse([v for k, v in emitted if k == "call"])
                visible = "".join(v for k, v in emitted if k == "text")
                self.assertNotIn("<tool_call>", visible)
                self.assertNotIn('"arguments"', visible)

    def test_repair_attempt_returns_only_the_corrected_call(self):
        cfg = Config(loop_retry=True)
        with patch.object(engine, "upstream_complete",
                          side_effect=[completion(self.BAD), completion(GOOD)]) as upstream:
            self.assertEqual(pairs(engine.run_turn(request(), cfg).calls), [("Read", READ)])
            self.assertEqual(upstream.call_count, 2)
        with patch.object(engine, "upstream_stream",
                          side_effect=[chunks(self.BAD), chunks(GOOD)]) as upstream:
            events = list(engine.run_turn_stream(request(stream=True), cfg))
            self.assertEqual(pairs(v for k, v in events if k == "call"), [("Read", READ)])
            self.assertEqual(upstream.call_count, 2)

    def test_forced_choice_does_not_start_success_stream_with_invalid_preamble(self):
        cfg = Config(loop_retry=False)
        for choice in ("required", "Read"):
            req = request(stream=True, tool_choice=choice)
            for stream in (engine.anthropic_stream_bytes(req, cfg), engine.openai_stream_bytes(req, cfg, False)):
                with patch.object(engine, "upstream_stream", return_value=chunks("Working on it.")):
                    with self.assertRaises(wire.UpstreamError) as caught:
                        next(stream)
                    self.assertEqual(caught.exception.status, 502)


def native(index, name, arguments):
    return {"index": index, "type": "function", "function": {"name": name, "arguments": arguments}}


def frame(calls, finish=None, key="delta"):
    return {"choices": [{key: {"tool_calls": calls}, "finish_reason": finish}]}


def stream_native(*frames):
    data = "".join("data: " + json.dumps(f) + "\n\n" for f in frames) + "data: [DONE]\n\n"
    with patch.object(wire, "_request_with_retries", return_value=io.BytesIO(data.encode())):
        yield from wire.upstream_stream(Config(), {})


class NativeFallback(unittest.TestCase):
    def test_interleaved_fragments_restore_arguments_by_index(self):
        args = {"file_path": "Привіт 🐈 </tool_call>.txt"}
        raw = json.dumps(args)
        events = list(stream_native(
            frame([native(1, "Li", "{"), native(0, "Re", raw[:12])]),
            frame([native(0, "ad", raw[12:]), native(1, "st", "}")], "tool_calls"),
        ))
        text = "".join(e.get("text", "") for e in events)
        self.assertEqual(pairs(extract_tool_calls(text, TOOLS)[1]), [("Read", args), ("List", {})])

    def test_complete_messages_accept_objects_and_encoded_objects(self):
        for args in (READ, json.dumps(READ)):
            msg = frame([native(0, "Read", args)], "tool_calls", "message")
            text = wire.extract_completion_text(msg)[0]
            self.assertEqual(pairs(extract_tool_calls(text, TOOLS)[1]), [("Read", READ)])
            self.assertEqual(list(stream_native(msg)), [{"text": text}, {"finish": "tool_calls"}])

    def test_invalid_batch_releases_no_partial_call(self):
        for args in ('{"file_path":"cut', "{", "[]", "null", "", None, [], False, '{"x":NaN}'):
            with self.subTest(args=args):
                calls = [native(0, "Read", READ), native(1, "List", args)]
                with self.assertRaises(wire.UpstreamError) as caught:
                    wire.extract_completion_text(frame(calls, "tool_calls", "message"))
                self.assertEqual(caught.exception.status, 502)
                with self.assertRaises(wire.UpstreamError) as caught:
                    next(stream_native(frame(calls, "tool_calls")))
                self.assertEqual(caught.exception.status, 502)

    def test_eof_and_length_limit_never_flush_pending_calls(self):
        for finish in (None, "length", "content_filter"):
            with self.subTest(finish=finish), self.assertRaises(wire.UpstreamError):
                next(stream_native(frame([native(0, "List", "{}")], finish)))

    def test_index_is_not_silently_reassigned(self):
        for index in (-1, "bad", True):
            with self.subTest(index=index), self.assertRaises(wire.UpstreamError):
                next(stream_native(frame([native(index, "List", "{}")], "tool_calls")))


class CompleteAttempts(unittest.TestCase):
    BAD = '<tool_call>{"name":"Unknown","arguments":{}}</tool_call>'
    CORRECTED = GOOD.replace("test.txt", "corrected.txt")

    def test_disconnect_cannot_release_an_earlier_call(self):
        def disconnect(*_):
            yield {"text": GOOD}
            raise wire.UpstreamError("interrupted", 502)

        with patch.object(engine, "upstream_stream", side_effect=disconnect):
            with self.assertRaisesRegex(wire.UpstreamError, "interrupted"):
                next(engine.run_turn_stream(request(stream=True), Config()))

    def test_valid_and_unknown_calls_are_retried_as_one_attempt(self):
        cfg = Config(loop_retry=True, parallel=True)
        for first in (GOOD + self.BAD, self.BAD + GOOD):
            with patch.object(engine, "upstream_complete",
                              side_effect=[completion(first), completion(self.CORRECTED)]):
                expected = pairs(engine.run_turn(request(), cfg).calls)
            self.assertEqual(expected, [("Read", {"file_path": "corrected.txt"})])
            for events in (chunks(first), iter([{"text": first}, {"finish": "stop"}])):
                with patch.object(engine, "upstream_stream",
                                  side_effect=[events, chunks(self.CORRECTED)]) as upstream:
                    result = list(engine.run_turn_stream(request(stream=True), cfg))
                    self.assertEqual(pairs(v for k, v in result if k == "call"), expected)
                    self.assertEqual(upstream.call_count, 2)

    def test_ordinary_text_still_streams_before_finish(self):
        def stream(*_):
            yield {"text": "hello"}
            raise AssertionError("read ahead before returning plain text")

        with patch.object(engine, "upstream_stream", side_effect=stream):
            events = engine.run_turn_stream(request(stream=True), Config())
            self.assertEqual(next(events), ("text", "hello"))
            events.close()

    def test_a_corrected_preamble_is_not_cut_at_a_shared_prefix(self):
        with patch.object(engine, "upstream_stream",
                          side_effect=[chunks("Reading A.\n" + self.BAD), chunks("Reading B.\n" + GOOD)]):
            result = list(engine.run_turn_stream(request(stream=True), Config(loop_retry=True)))
        self.assertIn("Reading B.", "".join(v for k, v in result if k == "text"))

    def test_whitespace_only_stream_errors_before_first_byte(self):
        with patch.object(engine, "upstream_stream", return_value=chunks("  \n  ")):
            with self.assertRaises(wire.UpstreamError) as caught:
                next(engine.openai_stream_bytes(request(stream=True), Config(loop_retry=False), False))
        self.assertEqual(caught.exception.status, 529)

    def test_mixed_native_and_emulated_calls_are_deduplicated(self):
        cfg = Config(loop_retry=False, parallel=True)
        native_calls = [native(0, "Read", READ), native(1, "List", "{}")]
        msg = frame(native_calls, "tool_calls", "message")
        msg["choices"][0]["message"]["content"] = "Reading.\n" + GOOD
        with patch.object(engine, "upstream_complete", return_value=msg):
            result = engine.run_turn(request(), cfg)
        self.assertEqual(result.text, "Reading.")
        self.assertEqual(pairs(result.calls), [("Read", READ), ("List", {})])
        text = {"choices": [{"delta": {"content": "Reading.\n" + GOOD}}]}
        frames = stream_native(text, frame(native_calls, "tool_calls"))
        with patch.object(engine, "upstream_stream", return_value=frames):
            events = list(engine.run_turn_stream(request(stream=True), cfg))
        self.assertEqual(pairs(v for k, v in events if k == "call"), pairs(result.calls))
        self.assertEqual("".join(v for k, v in events if k == "text").strip(), result.text)

    def test_union_strings_and_pattern_properties_keep_the_original_values(self):
        schema = {"properties": {"id": {"type": ["string", "integer"]},
                                 "mode": {"type": ["boolean", "string"]},
                                 "token": {"type": ["string", "null"]}},
                  "patternProperties": {"^x-": {"type": "string"}}, "additionalProperties": False}
        args = {"id": "001", "mode": "true", "token": "null", "x-note": "keep"}
        tools = {"Inspect": ToolDef("Inspect", schema=schema)}
        raw = '<tool_call name="Inspect">' + json.dumps(args) + '</tool_call>'
        self.assertEqual(pairs(extract_tool_calls(raw, tools)[1]), [("Inspect", args)])

    def test_ambiguous_alias_cannot_choose_a_tool_by_registration_order(self):
        req = request()
        req.tools = [tool("get-data"), tool("get.data")]
        raw = '<tool_call>{"name":"getdata","arguments":{}}</tool_call>'
        with patch.object(engine, "upstream_complete", return_value=completion(raw)):
            with self.assertRaises(wire.UpstreamError):
                engine.run_turn(req, Config(loop_retry=False))

    def test_openai_any_means_a_tool_is_required(self):
        body = {"tool_choice": "any", "tools": [{"type": "function", "function": {"name": "List"}}]}
        self.assertEqual(wire.openai_to_canon(body, Config()).tool_choice, "required")


if __name__ == "__main__":
    unittest.main()
