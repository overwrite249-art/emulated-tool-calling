#!/usr/bin/env python3
"""Differential fuzzer: whole-reply parse vs. the same reply streamed in random chunks.

    python3 scripts/parity_fuzz.py [seed] [iterations]

Prints the first mismatches (calls or visible text differ) and a count."""
import sys, random, json
sys.path.insert(0, __import__('os').path.dirname(__import__('os').path.dirname(__import__('os').path.abspath(__file__))))
from emutools.core import ToolDef
from emutools.protocol import extract_tool_calls, StreamToolParser
BT = chr(96)
TOOLS = {
 'Read': ToolDef('Read', 'read', {'type':'object','properties':{'file_path':{'type':'string'}},'required':['file_path']}),
 'Write': ToolDef('Write', 'write', {'type':'object','properties':{'file_path':{'type':'string'},'content':{'type':'string'}},'required':['file_path','content']}),
 'Bash': ToolDef('Bash', 'bash', {'type':'object','properties':{'command':{'type':'string'},'timeout':{'type':'number'}},'required':['command']}),
}
def call(name, args, style):
    j = json.dumps({'name': name, 'arguments': args}, ensure_ascii=False)
    if style == 0: return '<tool_call>\n' + j + '\n</tool_call>'
    if style == 1: return '\n' + j + '\n'
    if style == 2: return '<tool_call>' + j
    if style == 3: return '<\uff5c\uff5cDSML\uff5c\uff5c tool_calls>' + j + '</\uff5c\uff5cDSML\uff5c\uff5c tool_calls>'
    if style == 4: return '<tool_call name="%s">' % name + ''.join('<arg name="%s">%s</arg>' % (k, v) for k, v in args.items()) + '</tool_call>'
    if style == 5: return '\n' + BT*3 + 'json\n' + j + '\n' + BT*3 + '\n'
    return j
PROSE = ["Sure, let me check.", "Now I'll fix that.", "Here is the file:", "Done!", "Привет 🌸", "use <b>bold</b>", "a < b and c > d", BT + "code" + BT + " here", "{not json}", "|tool|", "\uff5c"]
WEIRD = ["</tool_call>", "<arg name=\"x\">", "\uff5c\uff5cDSML\uff5c\uff5c", "C:\\Users\\x", "{\"a\": 1}", "<tool_result>ok</tool_result>", "\n\n", BT*3]

def gen(rnd):
    parts = []
    n = rnd.randint(1, 4)
    for _ in range(n):
        r = rnd.random()
        if r < 0.45: parts.append(rnd.choice(PROSE) + rnd.choice(["", " ", "\n"]))
        else:
            nm = rnd.choice(list(TOOLS))
            if nm == 'Read': args = {'file_path': '/tmp/' + rnd.choice(['a.txt', 'b c.py', 'ü.md'])}
            elif nm == 'Bash': args = {'command': rnd.choice(['ls -la', 'echo "</tool_call>"', 'grep -n "{" x', "printf '%s' \uff5c"])}
            else: args = {'file_path': '/tmp/x.py', 'content': rnd.choice(WEIRD) + rnd.choice(PROSE) + rnd.choice(WEIRD)}
            parts.append(call(nm, args, rnd.choice([0, 0, 0, 1, 2, 3, 4, 5])))
    return ''.join(parts)

def stream(text, rnd):
    p = StreamToolParser(TOOLS, salvage=True)
    out = []
    i = 0
    while i < len(text):
        k = rnd.randint(1, 7)
        out += p.feed(text[i:i + k]); i += k
    o2, calls = p.finish()
    out += o2
    return ''.join(out), calls

def key(calls): return [(c.name, json.dumps(c.args, sort_keys=True, ensure_ascii=False)) for c in calls]
def norm(s): return ' '.join(s.split())

rnd = random.Random(int(sys.argv[1]) if len(sys.argv) > 1 else 1)
bad = 0; N = int(sys.argv[2]) if len(sys.argv) > 2 else 3000
for it in range(N):
    t = gen(rnd)
    v1, c1 = extract_tool_calls(t, TOOLS, salvage=True)
    try:
        v2, c2 = stream(t, random.Random(it))
    except Exception as e:
        print("STREAM EXC", repr(e), repr(t)); bad += 1; continue
    if key(c1) != key(c2) or norm(v1) != norm(v2):
        bad += 1
        if bad <= 10:
            print("=== MISMATCH", it); print("TEXT:", repr(t)); print(" whole:", key(c1), repr(norm(v1))); print(" strm :", key(c2), repr(norm(v2)))
print("mismatches", bad, "of", N)
