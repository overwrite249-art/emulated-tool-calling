"""Stream / non-stream parity for bare calls next to tagged calls.

Found by a differential fuzzer (whole reply vs. the same reply fed in random
chunks). Each case below used to come out differently on the two paths, or lost
argument data on both."""
import json
import random
import unittest

from emutools.core import ToolDef
from emutools.protocol import StreamToolParser, extract_tool_calls

BT = chr(96) * 3
DSML = "\uff5c\uff5cDSML\uff5c\uff5c"
TOOLS = {
    "Read": ToolDef("Read", "read", {"type": "object", "properties": {"file_path": {"type": "string"}},
                                     "required": ["file_path"]}),
    "Write": ToolDef("Write", "write", {"type": "object", "properties": {
        "file_path": {"type": "string"}, "content": {"type": "string"}}, "required": ["file_path", "content"]}),
}


def call(name, **args):
    return json.dumps({"name": name, "arguments": args}, ensure_ascii=False)


def whole(text):
    vis, calls = extract_tool_calls(text, TOOLS, salvage=True)
    return " ".join(vis.split()), [(c.name, c.args) for c in calls]


def streamed(text, seed):
    rnd = random.Random(seed)
    p = StreamToolParser(TOOLS, salvage=True)
    out, i = [], 0
    while i < len(text):
        k = rnd.randint(1, 7)
        out += p.feed(text[i:i + k])
        i += k
    tail, calls = p.finish()
    vis = "".join(out + tail)
    return " ".join(vis.split()), [(c.name, c.args) for c in calls]


class BareCallParity(unittest.TestCase):
    def check(self, text, vis, calls):
        self.assertEqual(whole(text), (vis, calls))
        for seed in range(12):
            self.assertEqual(streamed(text, seed), (vis, calls), "seed %d" % seed)

    def test_bare_call_after_tagged_call_runs_on_both_paths(self):
        text = "<tool_call>\n" + call("Read", file_path="a") + "\n</tool_call>\n" + call("Read", file_path="b") + "\n"
        self.check(text, "", [("Read", {"file_path": "a"}), ("Read", {"file_path": "b"})])

    def test_fenced_bare_call_after_tagged_call_leaves_no_fence(self):
        text = ("<tool_call>\n" + call("Read", file_path="a") + "\n</tool_call>\n"
                + BT + "json\n" + call("Read", file_path="b") + "\n" + BT + "\n")
        self.check(text, "", [("Read", {"file_path": "a"}), ("Read", {"file_path": "b"})])

    def test_marker_text_inside_bare_call_after_prose_is_kept(self):
        text = "Here is the file:\n" + call("Write", file_path="x", content="keep " + DSML + " here") + "\n"
        self.check(text, "Here is the file:", [("Write", {"file_path": "x", "content": "keep " + DSML + " here"})])

    def test_result_tag_inside_bare_call_is_data(self):
        text = "Saving.\n" + call("Write", file_path="x", content="<tool_result>ok</tool_result>") + "\n"
        self.check(text, "Saving.", [("Write", {"file_path": "x", "content": "<tool_result>ok</tool_result>"})])

    def test_fence_inside_tagged_argument_does_not_hide_the_next_call(self):
        text = ('<tool_call name="Write"><arg name="file_path">x</arg><arg name="content">' + BT
                + 'py</arg></tool_call><tool_call>' + call("Read", file_path="y") + "</tool_call>")
        self.check(text, "", [("Write", {"file_path": "x", "content": BT + "py"}), ("Read", {"file_path": "y"})])

    def test_dsml_wrapped_call_keeps_its_place_before_a_tagged_call(self):
        text = ("<" + DSML + " tool_calls>" + call("Write", file_path="x", content="1") + "</" + DSML + " tool_calls>"
                + "<tool_call>" + call("Read", file_path="y") + "</tool_call>")
        self.check(text, "", [("Write", {"file_path": "x", "content": "1"}), ("Read", {"file_path": "y"})])


class WrappedCallAfterProse(unittest.TestCase):
    """A plural wrapper ('<｜｜DSML｜｜ tool_calls>', '<tool_calls>') marks a call even
    when the model glues it to the end of a sentence. Both paths used to print the
    JSON as text and never run it, and a '<tool_result>' inside the wrapped call's
    arguments was cut out of the file content before the call was parsed."""

    def check(self, text, vis, calls):
        self.assertEqual(whole(text), (vis, calls))
        for seed in range(12):
            self.assertEqual(streamed(text, seed), (vis, calls), "seed %d" % seed)

    def test_dsml_call_glued_to_prose_runs(self):
        text = "Done!<" + DSML + " tool_calls>" + call("Read", file_path="a") + "</" + DSML + " tool_calls>"
        self.check(text, "Done!", [("Read", {"file_path": "a"})])

    def test_plain_wrapper_glued_to_prose_runs(self):
        text = "Checking.<tool_calls>" + call("Read", file_path="b") + "</tool_calls>"
        self.check(text, "Checking.", [("Read", {"file_path": "b"})])

    def test_result_tag_inside_wrapped_sole_call_is_data(self):
        text = "<" + DSML + " tool_calls>" + call("Write", file_path="x", content="<tool_result>ok</tool_result>") + "</" + DSML + " tool_calls>"
        self.check(text, "", [("Write", {"file_path": "x", "content": "<tool_result>ok</tool_result>"})])

    def test_result_tag_inside_wrapped_call_after_prose_is_data(self):
        text = "Saving it.<" + DSML + " tool_calls>" + call("Write", file_path="x", content="a <tool_result>ok</tool_result> b") + "</" + DSML + " tool_calls>"
        self.check(text, "Saving it.", [("Write", {"file_path": "x", "content": "a <tool_result>ok</tool_result> b"})])

    def test_wrapper_text_inside_arguments_is_untouched(self):
        text = "<tool_call>" + call("Write", file_path="x", content="emit <tool_calls>{\"a\": 1}") + "</tool_call>"
        self.check(text, "", [("Write", {"file_path": "x", "content": "emit <tool_calls>{\"a\": 1}"})])


if __name__ == "__main__":
    unittest.main()
