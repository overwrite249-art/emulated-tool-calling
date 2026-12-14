# --- generated header: build_single_file.py strips these blocks ---
from __future__ import annotations
from ._prelude import *  # noqa: F401,F403
from .core import *  # noqa: F401,F403
from .protocol import *  # noqa: F401,F403
# --- end generated header ---


# ======================================================================================
# Loop / runaway protection
# ======================================================================================


@dataclass
class LoopState:
    rounds: int = 0                      # assistant turns that contained >=1 tool call
    seq: List[str] = field(default_factory=list)   # fingerprints, in order
    counts: Dict[str, int] = field(default_factory=dict)
    names: Dict[str, str] = field(default_factory=dict)
    last_results: List[str] = field(default_factory=list)
    budget_exhausted: bool = False
    nudges: List[str] = field(default_factory=list)
    oscillating: bool = False
    saturated: List[str] = field(default_factory=list)  # fingerprints at/over the cap


def analyze_history(messages: List[CanonMessage], cfg: Config) -> LoopState:
    """Reconstruct tool-call history from the (stateless) client transcript."""
    st = LoopState()
    for msg in messages:
        if msg.role == "assistant" and msg.tool_calls:
            st.rounds += 1
            for tc in msg.tool_calls:
                fp = tc.fp()
                st.seq.append(fp)
                st.counts[fp] = st.counts.get(fp, 0) + 1
                st.names[fp] = tc.name
        for _tid, _name, content, _err in msg.tool_results:
            st.last_results.append(content or "")

    st.budget_exhausted = st.rounds >= cfg.max_tool_rounds
    st.saturated = [fp for fp, c in st.counts.items() if c >= cfg.max_repeat]
    # Warn one step before the hard block so the model can self-correct cheaply.
    warn_at = max(2, cfg.max_repeat - 1)
    repeated = [fp for fp, c in st.counts.items() if c >= warn_at]

    # A/B/A/B oscillation over the recent window.
    tail = st.seq[-6:]
    if len(tail) >= 4:
        a, b = tail[-4], tail[-3]
        if a != b and tail[-2] == a and tail[-1] == b:
            st.oscillating = True
    if len(tail) >= 3 and tail[-1] == tail[-2] == tail[-3]:
        st.oscillating = True

    for fp in repeated:
        st.nudges.append(
            "You have already called `%s` %d times with identical arguments in this "
            "conversation. The result will not change. Do NOT call it again - use the "
            "result you already have, try a materially different approach, or give your "
            "final answer now." % (st.names.get(fp, "a tool"), st.counts[fp])
        )
    if st.oscillating:
        st.nudges.append(
            "You are alternating between the same tool calls without making progress. "
            "Stop looping: state what you have learned and answer the user directly."
        )
    if not st.budget_exhausted and st.rounds >= max(1, int(cfg.max_tool_rounds * 0.8)):
        st.nudges.append(
            "You have used %d of your %d tool calls. Wrap up quickly and produce a final "
            "answer." % (st.rounds, cfg.max_tool_rounds)
        )
    if len(st.last_results) >= 3 and len(set(st.last_results[-3:])) == 1:
        st.nudges.append(
            "The last three tool results were byte-for-byte identical. Repeating the call "
            "will not help. Change strategy or answer now."
        )
    return st


BUDGET_MESSAGE = (
    "You have reached the maximum number of tool calls for this conversation. "
    "Do not emit any <tool_call> block. Answer the user now, in prose, using only what "
    "you already know. If the task is incomplete, say plainly what is missing."
)


def filter_calls_for_loops(
    calls: List[ToolCall], st: LoopState, cfg: Config
) -> Tuple[List[ToolCall], List[str]]:
    """Drop calls that would continue a loop. Returns (kept, blocked reasons)."""
    kept: List[ToolCall] = []
    blocked: List[str] = []
    seen_this_turn: Dict[str, int] = {}

    for tc in calls:
        fp = tc.fp()
        prior = st.counts.get(fp, 0)
        here = seen_this_turn.get(fp, 0)

        if here >= 1:
            blocked.append(
                "Dropped a duplicate `%s` call emitted twice in the same reply." % tc.name
            )
            continue
        if prior >= cfg.max_repeat:
            blocked.append(
                "Blocked `%s`: identical arguments were already used %d times "
                "(limit %d). Loop protection stopped the repeat."
                % (tc.name, prior, cfg.max_repeat)
            )
            continue
        if len(kept) >= cfg.max_calls_per_turn:
            blocked.append(
                "Dropped extra `%s` call: more than %d tool calls in one reply."
                % (tc.name, cfg.max_calls_per_turn)
            )
            continue

        seen_this_turn[fp] = here + 1
        kept.append(tc)

    return kept, blocked


# ======================================================================================
# Upstream (OpenAI-compatible) client
# ======================================================================================


class UpstreamError(Exception):
    def __init__(self, message: str, status: int = 502, body: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.body = body


_RETRY_STATUS = (408, 409, 425, 429, 500, 502, 503, 504, 529)


def _upstream_url(cfg: Config) -> str:
    base = cfg.upstream_base.rstrip("/")
    path = cfg.upstream_path
    if not path.startswith("/"):
        path = "/" + path
    if base.endswith("/v1") and path.startswith("/v1/"):
        path = path[3:]
    return base + path


def _do_request(cfg: Config, payload: Dict[str, Any], stream: bool):
    body = utf8(json.dumps(payload, ensure_ascii=False))
    req = urllib.request.Request(_upstream_url(cfg), data=body, method="POST")
    req.add_header("content-type", "application/json")
    req.add_header("accept", "text/event-stream" if stream else "application/json")
    req.add_header("user-agent", "emutools/%s" % __version__)
    if cfg.upstream_key:
        req.add_header("authorization", "Bearer " + cfg.upstream_key)
    return _OPENER.open(req, timeout=cfg.timeout)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow upstream redirects: a 30x would re-POST the bearer key elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _request_with_retries(cfg: Config, payload: Dict[str, Any], stream: bool):
    last: Optional[Exception] = None
    attempts = max(1, cfg.connect_retries)
    for attempt in range(attempts):
        try:
            return _do_request(cfg, payload, stream)
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:  # noqa: BLE001
                pass
            text = raw.decode("utf-8", "replace")
            if exc.code in _RETRY_STATUS and attempt < attempts - 1:
                delay = min(8.0, (2 ** attempt) * 0.7) + random.random() * 0.4
                log_warn(
                    "upstream %s (attempt %d/%d), retrying in %.1fs"
                    % (exc.code, attempt + 1, attempts, delay)
                )
                time.sleep(delay)
                last = UpstreamError("upstream %s" % exc.code, exc.code, text)
                continue
            if 300 <= exc.code < 400:
                raise UpstreamError(
                    "upstream redirected (HTTP %s) to %s; redirects are not followed, point the "
                    "upstream base URL at the final address" % (exc.code, exc.headers.get("location", "?")),
                    502,
                )
            raise UpstreamError(
                "upstream returned HTTP %s" % exc.code, exc.code, truncate_middle(text, 2000)
            )
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            last = exc
            if attempt < attempts - 1:
                delay = min(8.0, (2 ** attempt) * 0.7) + random.random() * 0.4
                log_warn(
                    "upstream connection error %r (attempt %d/%d), retrying in %.1fs"
                    % (exc, attempt + 1, attempts, delay)
                )
                time.sleep(delay)
                continue
            raise UpstreamError("cannot reach upstream: %s" % exc, 502)
    raise UpstreamError("cannot reach upstream: %s" % last, 502)


def upstream_complete(cfg: Config, payload: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(payload)
    payload["stream"] = False
    resp = _request_with_retries(cfg, payload, stream=False)
    try:
        raw = resp.read(_MAX_UPSTREAM_BYTES + 1)
        if len(raw) > _MAX_UPSTREAM_BYTES:
            raise UpstreamError("upstream response exceeds %d bytes" % _MAX_UPSTREAM_BYTES, 502)
    except (OSError, http.client.HTTPException) as exc:
        raise UpstreamError("upstream response interrupted: %s" % exc, 502) from exc
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        raise UpstreamError(
            "upstream returned non-JSON body", 502, truncate_middle(raw.decode("utf-8", "replace"), 1000)
        )
    if not isinstance(data, dict):
        raise UpstreamError("upstream returned unexpected JSON", 502)
    if "error" in data and "choices" not in data:
        err = data.get("error")
        msg = err.get("message") if isinstance(err, dict) else safe_str(err)
        raise UpstreamError("upstream error: %s" % msg, 502, canon_json(err))
    return data


_MAX_UPSTREAM_BYTES = 64 * 1024 * 1024
_NEWLINE_RE = re.compile(r"\r\n|\r(?=.)|\n", re.DOTALL)


def iter_sse(resp) -> Iterator[Dict[str, Any]]:
    """Decode UTF-8 incrementally and dispatch complete SSE events, not lines.

    HTTPResponse.read(n) waits for n bytes; read1(n) returns currently available
    bytes, so a short first token is not held until a kilobyte or EOF arrives.
    """
    decoder = codecs.getincrementaldecoder("utf-8-sig")("strict")
    read = getattr(resp, "read1", None) or resp.read
    buf = ""
    scan = 0  # buf[:scan] is known to hold no line break
    fields: List[str] = []
    event_size = 0
    eof = False
    while not eof:
        raw = read(4096)
        eof = not raw
        try:
            buf += decoder.decode(raw, final=eof)
        except UnicodeError as exc:
            raise UpstreamError("upstream SSE is not valid UTF-8", 502) from exc
        if len(buf) > _MAX_UPSTREAM_BYTES or event_size > _MAX_UPSTREAM_BYTES:
            raise UpstreamError("upstream SSE event exceeds %d bytes" % _MAX_UPSTREAM_BYTES, 502)
        while True:
            # Hold a trailing CR until the next read: it may be half of CRLF.
            newline = _NEWLINE_RE.search(buf, scan)
            if newline:
                line, buf = buf[:newline.start()], buf[newline.end():]
                scan = 0
            elif not eof:
                scan = max(0, len(buf) - 1)
                break
            elif eof and buf:
                line, buf = buf.rstrip("\r"), ""
            elif eof and fields:
                line = ""  # accept a final event lacking its blank terminator
            else:
                break
            if line == "":
                if not fields:
                    continue
                data = "\n".join(fields)
                fields = []
                event_size = 0
                if data.strip() == "[DONE]":
                    return
                if not data.strip():
                    continue
                try:
                    obj = json.loads(data)
                except ValueError as exc:
                    raise UpstreamError("upstream sent invalid JSON in an SSE event", 502) from exc
                if not isinstance(obj, dict):
                    raise UpstreamError("upstream SSE payload must be an object", 502)
                yield obj
            elif not line.startswith(":"):
                name, _, value = line.partition(":")
                if name == "data":
                    fields.append(value[1:] if value.startswith(" ") else value)
                    event_size += len(fields[-1])


def _render_native_calls(functions: Iterable[Dict[str, Any]], finish: str) -> str:
    """Validate a complete native batch before releasing any call to the client."""
    parts = []
    for fn in functions:
        if finish not in ("stop", "tool_calls", "function_call"):
            raise UpstreamError("upstream did not complete its tool calls", 502)
        name, args = fn.get("name"), fn.get("arguments")
        if not isinstance(name, str) or not name.strip():
            raise UpstreamError("upstream returned a tool call without a name", 502)
        try:
            # This is structured protocol data, not prose. Never repair truncation
            # or turn malformed arguments into an executable no-argument call.
            if isinstance(args, str):
                args = json.loads(args)
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
            body = json.dumps({"name": name, "arguments": args}, allow_nan=False)
        except (ValueError, TypeError, RecursionError) as exc:
            raise UpstreamError("upstream returned invalid native tool arguments", 502) from exc
        parts.append("\n" + CALL_OPEN + "\n" + body + "\n" + CALL_CLOSE)
    return "".join(parts)


def _native_functions(calls: Any) -> Iterator[Dict[str, Any]]:
    if calls is None:
        return
    if not isinstance(calls, list):
        raise UpstreamError("upstream tool_calls must be an array", 502)
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
            raise UpstreamError("upstream returned an invalid tool call", 502)
        yield call["function"]


def upstream_stream(cfg: Config, payload: Dict[str, Any]) -> Iterator[Dict[str, Any]]:
    """Yield {'text':..} / {'reasoning':..} / {'usage':..} / {'finish':..} events."""
    payload = dict(payload)
    payload["stream"] = True
    payload["stream_options"] = {"include_usage": True}
    resp = _request_with_retries(cfg, payload, stream=True)
    saw_finish = False
    last_usage: Optional[Dict[str, Any]] = None
    native: Dict[int, Dict[str, str]] = {}

    def _collect(calls: Any, complete: bool = False) -> None:
        if calls is None:
            return
        if not isinstance(calls, list):
            raise UpstreamError("upstream tool_calls must be an array", 502)
        for pos, call in enumerate(calls):
            if not isinstance(call, dict):
                raise UpstreamError("upstream returned an invalid tool call", 502)
            idx = call.get("index", pos if complete or len(calls) == 1 else None)
            if isinstance(idx, str) and re.fullmatch(r"[0-9]{1,9}", idx):
                idx = int(idx)
            if type(idx) is not int or idx < 0:
                raise UpstreamError("upstream returned an invalid tool call index", 502)
            slot = native.setdefault(idx, {"name": "", "arguments": ""})
            fn = call.get("function", {})
            if not isinstance(fn, dict):
                raise UpstreamError("upstream returned an invalid tool call", 502)
            for key in ("name", "arguments"):
                piece = fn.get(key)
                if piece is None:
                    continue
                if key == "arguments" and isinstance(piece, dict):
                    piece = json.dumps(piece)
                if not isinstance(piece, str):
                    raise UpstreamError("upstream returned invalid tool call data", 502)
                slot[key] += piece

    held = {"text": "", "reasoning": ""}

    def _piece(kind: str, chunk: str) -> Iterator[Dict[str, Any]]:
        # Re-pair UTF-16 surrogates split across chunks (JSON "\\ud83d" + "\\ude00").
        chunk = held[kind] + chunk
        held[kind] = ""
        if chunk and "\ud800" <= chunk[-1] <= "\udbff":
            held[kind], chunk = chunk[-1], chunk[:-1]
        if chunk:
            chunk = chunk.encode("utf-16", "surrogatepass").decode("utf-16", "replace") if any(
                "\ud800" <= c <= "\udfff" for c in chunk) else chunk
            yield {kind: chunk}

    def _release() -> Iterator[Dict[str, Any]]:
        for kind in ("reasoning", "text"):
            if held[kind]:
                held[kind] = ""
                yield {kind: "\ufffd"}

    try:
        for obj in iter_sse(resp):
            if not isinstance(obj, dict):
                continue
            if obj.get("error"):
                err = obj["error"]
                msg = err.get("message") if isinstance(err, dict) else safe_str(err)
                raise UpstreamError("upstream stream error: %s" % msg, 502)
            usage = obj.get("usage")
            if isinstance(usage, dict):
                # Some upstreams send running totals on every chunk; keep the last.
                last_usage = usage
            choices = obj.get("choices")
            if not isinstance(choices, list) or not choices:
                continue
            ch = choices[0]
            if not isinstance(ch, dict):
                continue
            delta = ch.get("delta")
            if isinstance(delta, dict):
                rc = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(rc, str) and rc:
                    yield from _piece("reasoning", rc)
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield from _piece("text", content)
                elif isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            yield from _piece("text", part["text"])
                _collect(delta.get("tool_calls"))
            msgobj = ch.get("message")
            if isinstance(msgobj, dict):
                if isinstance(msgobj.get("content"), str):
                    yield from _piece("text", msgobj["content"])
                _collect(msgobj.get("tool_calls"), complete=True)
            fr = ch.get("finish_reason")
            if fr:
                yield from _release()
                if native:
                    yield {"text": _render_native_calls((native[i] for i in sorted(native)), fr)}
                    native.clear()
                saw_finish = True
                yield {"finish": fr}
        yield from _release()
        if not saw_finish or native:
            raise UpstreamError("upstream stream ended before finish_reason", 502)
        if last_usage is not None:
            yield {"usage": last_usage}
    except (OSError, http.client.HTTPException) as exc:
        raise UpstreamError("upstream stream interrupted: %s" % exc, 502) from exc
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001
            pass


def extract_completion_text(data: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any]]:
    """Return (content, finish_reason, usage) from a non-streaming completion."""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise UpstreamError("upstream response has no choices", 502)
    ch = choices[0] if isinstance(choices[0], dict) else {}
    msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(
            p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    if not isinstance(content, str):
        content = ""
    # Some upstreams still return native tool_calls; fold them into our text form.
    finish = safe_str(ch.get("finish_reason")) or "stop"
    content += _render_native_calls(_native_functions(msg.get("tool_calls")), finish)
    return content, finish, usage


# ======================================================================================
# Protocol -> canonical request
# ======================================================================================


def _blocks_to_text(content: Any) -> str:
    """Flatten Anthropic/OpenAI content blocks into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return safe_str(content)
    out: List[str] = []
    for block in content:
        if isinstance(block, str):
            out.append(block)
            continue
        if not isinstance(block, dict):
            out.append(safe_str(block))
            continue
        btype = block.get("type")
        if btype == "text" or (btype is None and "text" in block):
            out.append(safe_str(block.get("text")))
        elif btype == "image" or btype == "image_url":
            out.append("[image omitted: this model is text-only]")
        elif btype == "document":
            out.append("[document omitted: this model is text-only]")
        elif btype == "thinking" or btype == "redacted_thinking":
            continue
        elif btype == "tool_result":
            out.append(_blocks_to_text(block.get("content")))
        elif btype == "input_audio" or btype == "audio":
            out.append("[audio omitted: this model is text-only]")
        elif "text" in block:
            out.append(safe_str(block.get("text")))
    return "\n".join(p for p in out if p)


def anthropic_to_canon(body: Dict[str, Any], cfg: Config) -> CanonRequest:
    messages: List[CanonMessage] = []
    id_to_name: Dict[str, str] = {}

    raw_msgs = body.get("messages")
    if not isinstance(raw_msgs, list):
        raw_msgs = []

    for raw in raw_msgs:
        if not isinstance(raw, dict):
            continue
        role = raw.get("role") or "user"
        content = raw.get("content")
        blocks = content if isinstance(content, list) else ([content] if content is not None else [])

        text_parts: List[str] = []
        calls: List[ToolCall] = []
        results: List[Tuple[str, str, str, bool]] = []

        for block in blocks:
            if isinstance(block, str):
                text_parts.append(block)
                continue
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                tid = safe_str(block.get("id")) or new_tool_use_id()
                nm = safe_str(block.get("name"))
                inp = block.get("input")
                if not isinstance(inp, dict):
                    parsed, _ = loads_tolerant(safe_str(inp))
                    inp = parsed if isinstance(parsed, dict) else {}
                id_to_name[tid] = nm
                calls.append(ToolCall(name=nm, args=inp, id=tid))
            elif btype == "tool_result":
                tid = safe_str(block.get("tool_use_id"))
                results.append(
                    (
                        tid,
                        id_to_name.get(tid, "tool"),
                        _blocks_to_text(block.get("content")),
                        bool(block.get("is_error")),
                    )
                )
            else:
                piece = _blocks_to_text([block])
                if piece:
                    text_parts.append(piece)

        messages.append(
            CanonMessage(
                role="assistant" if role == "assistant" else "user",
                text="\n".join(text_parts).strip(),
                tool_calls=calls,
                tool_results=results,
            )
        )

    tools: List[ToolDef] = []
    for raw in body.get("tools") or []:
        if not isinstance(raw, dict):
            continue
        nm = safe_str(raw.get("name"))
        if not nm:
            continue
        schema = raw.get("input_schema")
        if not isinstance(schema, dict):
            schema = raw.get("parameters") if isinstance(raw.get("parameters"), dict) else {}
        tools.append(ToolDef(name=nm, description=safe_str(raw.get("description")), schema=schema))

    choice = "auto"
    tc = body.get("tool_choice")
    if isinstance(tc, dict):
        ttype = tc.get("type")
        if ttype == "any":
            choice = "required"
        elif ttype == "none":
            choice = "none"
        elif ttype == "tool":
            choice = safe_str(tc.get("name")) or "required"
    elif isinstance(tc, str):
        choice = {"any": "required", "required": "required", "none": "none"}.get(tc, "auto")

    stops = body.get("stop_sequences")
    if not isinstance(stops, list):
        stops = []

    return CanonRequest(
        model=safe_str(body.get("model")),
        messages=messages,
        system=_blocks_to_text(body.get("system")),
        tools=tools,
        tool_choice=choice,
        max_tokens=int(body.get("max_tokens") or 4096),
        temperature=body.get("temperature"),
        top_p=body.get("top_p"),
        stop=[s for s in stops if isinstance(s, str)],
        stream=bool(body.get("stream")),
        parallel_tool_calls=(not tc["disable_parallel_tool_use"]
                             if isinstance(tc, dict) and "disable_parallel_tool_use" in tc else None),
        protocol="anthropic",
    )


def openai_to_canon(body: Dict[str, Any], cfg: Config) -> CanonRequest:
    messages: List[CanonMessage] = []
    system_parts: List[str] = []
    id_to_name: Dict[str, str] = {}

    raw_msgs = body.get("messages")
    if not isinstance(raw_msgs, list):
        raw_msgs = []

    for raw in raw_msgs:
        if not isinstance(raw, dict):
            continue
        role = raw.get("role") or "user"
        if role in ("system", "developer"):
            system_parts.append(_blocks_to_text(raw.get("content")))
            continue
        if role == "tool" or role == "function":
            tid = safe_str(raw.get("tool_call_id")) or safe_str(raw.get("name"))
            messages.append(
                CanonMessage(
                    role="user",
                    tool_results=[
                        (
                            tid,
                            id_to_name.get(tid, safe_str(raw.get("name")) or "tool"),
                            _blocks_to_text(raw.get("content")),
                            False,
                        )
                    ],
                )
            )
            continue

        calls: List[ToolCall] = []
        native_calls = list(raw.get("tool_calls") or [])
        if isinstance(raw.get("function_call"), dict):
            # Legacy OpenAI function calling; id = name so role:"function" results pair up.
            native_calls.append(
                {"id": safe_str(raw["function_call"].get("name")), "function": raw["function_call"]}
            )
        for nc in native_calls:
            if not isinstance(nc, dict):
                continue
            fn = nc.get("function") if isinstance(nc.get("function"), dict) else {}
            nm = safe_str(fn.get("name"))
            args_raw = fn.get("arguments")
            parsed, _ = loads_tolerant(args_raw if isinstance(args_raw, str) else canon_json(args_raw))
            tid = safe_str(nc.get("id")) or new_openai_call_id()
            id_to_name[tid] = nm
            calls.append(ToolCall(name=nm, args=parsed if isinstance(parsed, dict) else {}, id=tid))

        messages.append(
            CanonMessage(
                role="assistant" if role == "assistant" else "user",
                text=_blocks_to_text(raw.get("content")).strip(),
                tool_calls=calls,
            )
        )

    tools: List[ToolDef] = []
    for raw in body.get("tools") or []:
        if not isinstance(raw, dict):
            continue
        fn = raw.get("function") if isinstance(raw.get("function"), dict) else raw
        nm = safe_str(fn.get("name"))
        if not nm:
            continue
        schema = fn.get("parameters")
        if not isinstance(schema, dict):
            schema = fn.get("input_schema") if isinstance(fn.get("input_schema"), dict) else {}
        tools.append(ToolDef(name=nm, description=safe_str(fn.get("description")), schema=schema))

    # legacy `functions`
    for raw in body.get("functions") or []:
        if isinstance(raw, dict) and safe_str(raw.get("name")):
            tools.append(
                ToolDef(
                    name=safe_str(raw.get("name")),
                    description=safe_str(raw.get("description")),
                    schema=raw.get("parameters") if isinstance(raw.get("parameters"), dict) else {},
                )
            )

    choice = "auto"
    tc = body.get("tool_choice")
    if tc is None and "function_call" in body:
        fc = body["function_call"]
        tc = {"type": "function", "function": fc} if isinstance(fc, dict) else fc
    if isinstance(tc, str):
        choice = {"any": "required", "required": "required", "none": "none"}.get(tc, "auto")
    elif isinstance(tc, dict):
        if tc.get("type") == "function":
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            choice = safe_str(fn.get("name")) or "required"
        elif tc.get("type") == "none":
            choice = "none"
        elif tc.get("type") in ("any", "required"):
            choice = "required"

    stops = body.get("stop")
    if isinstance(stops, str):
        stops = [stops]
    if not isinstance(stops, list):
        stops = []

    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens") or 4096

    return CanonRequest(
        model=safe_str(body.get("model")),
        messages=messages,
        system="\n\n".join(p for p in system_parts if p),
        tools=tools,
        tool_choice=choice,
        max_tokens=int(max_tokens),
        temperature=body.get("temperature"),
        top_p=body.get("top_p"),
        stop=[s for s in stops if isinstance(s, str)],
        stream=bool(body.get("stream")),
        parallel_tool_calls=body.get("parallel_tool_calls"),
        protocol="openai",
    )


# ======================================================================================
# Canonical request -> upstream payload
# ======================================================================================


def build_upstream_messages(req: CanonRequest, cfg: Config, extra_system: List[str]) -> List[Dict[str, str]]:
    system_chunks: List[str] = []
    if req.system.strip():
        system_chunks.append(req.system.strip())

    tools_active = bool(req.tools) and req.tool_choice != "none"
    if tools_active:
        system_chunks.append(build_tool_prompt(req.tools, cfg.parallel and req.parallel_tool_calls is not False))
        if req.tool_choice == "required":
            system_chunks.append(
                "For this turn you MUST call a tool. Emit exactly one <tool_call> block and "
                "no prose."
            )
        elif req.tool_choice not in ("auto", "none"):
            system_chunks.append(
                "For this turn you MUST call the tool `%s`. Emit exactly one <tool_call> "
                "block for it and no prose." % req.tool_choice
            )
    elif req.tools and req.tool_choice == "none":
        system_chunks.append(
            "Tools are disabled for this turn. Answer directly and do not emit any "
            "<tool_call> block."
        )

    for note in extra_system:
        if note:
            system_chunks.append(note)

    out: List[Dict[str, str]] = []
    if system_chunks:
        out.append({"role": "system", "content": "\n\n".join(system_chunks)})

    for msg in req.messages:
        if msg.role == "assistant":
            parts: List[str] = []
            if msg.text:
                parts.append(msg.text)
            for tc in msg.tool_calls:
                parts.append(render_tool_call_text(tc))
            body = "\n\n".join(p for p in parts if p).strip()
            out.append({"role": "assistant", "content": body or "(no output)"})
        else:
            parts = []
            for _tid, name, content, is_err in msg.tool_results:
                parts.append(
                    render_tool_result_text(name, content, is_err, cfg.max_result_chars)
                )
            if msg.text:
                parts.append(msg.text)
            body = "\n\n".join(p for p in parts if p).strip()
            out.append({"role": "user", "content": body or "(empty message)"})

    if cfg.merge_roles:
        merged: List[Dict[str, str]] = []
        for m in out:
            if merged and merged[-1]["role"] == m["role"] and m["role"] != "system":
                merged[-1]["content"] += "\n\n" + m["content"]
            else:
                merged.append(dict(m))
        out = merged

    if not any(m["role"] in ("user", "assistant") for m in out):
        out.append({"role": "user", "content": "(empty message)"})

    return out


def build_upstream_payload(
    req: CanonRequest, cfg: Config, extra_system: List[str], allow_tools: bool
) -> Dict[str, Any]:
    effective = req
    if not allow_tools:
        if req.tools and req.tool_choice == "none":
            extra_system = list(extra_system) + ["Tools are disabled for this turn. Answer directly without tool calls."]
        effective = CanonRequest(
            model=req.model,
            messages=req.messages,
            system=req.system,
            tools=[],
            tool_choice="none",
            max_tokens=req.max_tokens,
            temperature=req.temperature,
            top_p=req.top_p,
            stop=req.stop,
            stream=req.stream,
            protocol=req.protocol,
        )

    payload: Dict[str, Any] = {
        "model": cfg.resolve_model(req.model),
        "messages": build_upstream_messages(effective, cfg, extra_system),
        "max_tokens": max(1, min(int(req.max_tokens or 4096), 32768)),
    }
    if req.temperature is not None:
        try:
            payload["temperature"] = float(req.temperature)
        except (TypeError, ValueError):
            pass
    if req.top_p is not None:
        try:
            payload["top_p"] = float(req.top_p)
        except (TypeError, ValueError):
            pass

    stops: List[str] = []
    if allow_tools and req.tools and req.tool_choice != "none" and cfg.use_stop and not cfg.parallel:
        # Ours goes first so the [:4] cap below can never drop it.
        stops.append(CALL_CLOSE)
    stops.extend(req.stop)
    # Upstreams cap stop sequences; keep it small and unique.
    deduped: List[str] = []
    for s in stops:
        if s and s not in deduped:
            deduped.append(s)
    if deduped:
        payload["stop"] = deduped[:4]
    return payload


# --- generated header: build_single_file.py strips these blocks ---
__all__ = [
    "LoopState",
    "analyze_history",
    "BUDGET_MESSAGE",
    "filter_calls_for_loops",
    "UpstreamError",
    "_RETRY_STATUS",
    "_upstream_url",
    "_do_request",
    "_request_with_retries",
    "upstream_complete",
    "iter_sse",
    "upstream_stream",
    "extract_completion_text",
    "_blocks_to_text",
    "anthropic_to_canon",
    "openai_to_canon",
    "build_upstream_messages",
    "build_upstream_payload",
]
# --- end generated header ---
