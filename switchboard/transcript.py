"""Read an agent's conversation straight from its session transcript (Claude jsonl or Codex rollout).

Cursors are byte offsets of transcript lines, so paging is stable while the file grows.
"""
import base64
import json
import os
import re

BLOCK = 1 << 20
SKIP_USER_PREFIXES = ("<system-reminder", "<command-", "<local-command", "Caveat:", "# AGENTS.md",
                      "<environment_context", "<user_instructions", "<turn_aborted", "[Request interrupted")
TEXT_CAP = 30000


SENDER = re.compile(r"^\[switchboard message \S+ from (?:the owner|agent ([\w.-]+))( \(reply[^)\]]*\))?\]\n", re.M)
VIA_SB = re.compile(r"^\[from ([\w.-]+) via sb\] ")
AIRLOCK_PREFIX = re.compile(r"^(\[CROSS-PROJECT AIRLOCK:[^\n]*\](?:\n\[AIRLOCK:[^\n]*\])?\n)")
FOOTER = "\n\n(Your final answer to this turn is delivered back"


def senders(text):
    """Who wrote a user turn: [(agent id, or None for the owner; is a reply; text)]. A headless turn can bundle
    several messages, each under a "[switchboard message … from …]" header; a terminal gets "[from X via sb] …"."""
    text = text.split(FOOTER, 1)[0]
    if text.startswith("[You are agent '") and "]\n\n" in text:  # Codex turns carry the Switchboard note first
        text = text.split("]\n\n", 1)[1]
    am = AIRLOCK_PREFIX.match(text)
    if am:
        after = text[am.end():]
        m = VIA_SB.match(after)
        if m:
            return [(m.group(1), False, am.group(1) + after[m.end():])]
    m = VIA_SB.match(text)
    if m:
        return [(m.group(1), False, text[m.end():])]
    heads = list(SENDER.finditer(text))
    if not heads:
        return [(None, False, text)]
    out = [(None, False, text[:heads[0].start()].strip())] if text[:heads[0].start()].strip() else []
    for i, h in enumerate(heads):
        body = text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip()
        out.append((h.group(1), bool(h.group(2)), body))
    return out


def _claude_entries(e):
    if e.get("isSidechain") or e.get("isMeta"):
        return []
    t, ts = e.get("type"), e.get("timestamp")
    msg = e.get("message") or {}
    content = msg.get("content")
    out = []
    if t == "user":
        if isinstance(content, str):
            text = content.strip()
            if text.startswith("<task-notification"):
                out.append(("tool", "background task finished"))
            elif text and not text.startswith(SKIP_USER_PREFIXES):
                out.append(("user", text))
        elif isinstance(content, list):
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            text = "\n".join(x for x in texts if x and not x.lstrip().startswith(SKIP_USER_PREFIXES)).strip()
            n_img = sum(1 for c in content if isinstance(c, dict) and c.get("type") == "image")
            if text or n_img:
                out.append(("user", text, n_img))
    elif t == "attachment":
        att = e.get("attachment") or {}
        origin = (att.get("origin") or {}).get("kind")
        if att.get("type") == "queued_command" and not att.get("isMeta") and (
                att.get("humanTurn") or origin == "human" or (origin is None and att.get("commandMode") in (None, "prompt"))):
            prompt = att.get("prompt")
            ts = ts or att.get("timestamp")
            if isinstance(prompt, str):
                text = prompt.strip()
                if text and not text.startswith(SKIP_USER_PREFIXES) and not text.startswith(("<task-notification", "<agent-message")):
                    out.append(("user", text))
            elif isinstance(prompt, list):
                texts = [c.get("text", "") for c in prompt if isinstance(c, dict) and c.get("type") == "text"]
                text = "\n".join(x for x in texts if x and not x.lstrip().startswith(SKIP_USER_PREFIXES)
                                 and not x.lstrip().startswith(("<task-notification", "<agent-message"))).strip()
                n_img = sum(1 for c in prompt if isinstance(c, dict) and c.get("type") == "image")
                if text or n_img:
                    out.append(("user", text, n_img))
    elif t == "assistant":
        if msg.get("model") == "<synthetic>":  # "No response requested." after a stop, rate-limit notices
            return []
        for c in content or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and c.get("text", "").strip():
                out.append(("assistant", c["text"].strip()))
            elif c.get("type") == "tool_use":
                inp = c.get("input") or {}
                brief = inp.get("description") or inp.get("command") or inp.get("file_path") or \
                    inp.get("prompt") or inp.get("pattern") or ""
                out.append(("tool", f"{c.get('name')}: {' '.join(str(brief).split())[:240]}"))
    return [(o[0], o[1], ts, o[2] if len(o) > 2 else 0) for o in out]


def _codex_entries(e):
    p = e.get("payload") or {}
    ts = e.get("timestamp")
    typ = p.get("type")
    if e.get("type") == "event_msg":
        if typ == "user_message":
            text = (p.get("message") or "").strip()
            return [] if not text or text.startswith(SKIP_USER_PREFIXES) else [("user", text, ts)]
        if typ == "agent_message":
            return [("assistant", (p.get("message") or "").strip(), ts)] if p.get("message") else []
        return []
    if e.get("type") != "response_item":
        return []
    if typ == "message" and p.get("role") in ("user", "assistant"):
        parts = [c for c in p.get("content") or [] if isinstance(c, dict)]
        text = "\n".join(c.get("text", "") for c in parts if c.get("text")).strip()
        n_img = sum(1 for c in parts if c.get("type") == "input_image")
        if (not text and not n_img) or (p["role"] == "user" and text.startswith(SKIP_USER_PREFIXES)):
            return []
        return [(p["role"], text, ts, n_img)]
    if typ in ("function_call", "custom_tool_call"):
        args = p.get("arguments") or p.get("input") or ""
        try:
            a = json.loads(args) if isinstance(args, str) and args.startswith("{") else {}
        except ValueError:
            a = {}
        brief = a.get("cmd") or a.get("command") or (args if isinstance(args, str) else "")
        if isinstance(brief, str) and not a:
            import re
            hit = re.search(r'cmd:\s*"((?:[^"\\]|\\.){0,240})', brief)
            brief = hit.group(1).replace("\\n", " ") if hit else brief
        if isinstance(brief, list):
            brief = " ".join(brief)
        return [("tool", f"{p.get('name')}: {' '.join(str(brief).split())[:240]}", ts)]
    return []


def _parse(line, provider):
    if provider == "hermes":
        from . import hermes
        return hermes.entries(line)
    if provider == "antigravity":
        from . import antigravity
        return antigravity.entries(line)
    if provider == "atlas-ingine":
        from . import ingine
        return ingine.entries(line)
    if '"type"' not in line:
        return []
    try:
        e = json.loads(line)
    except ValueError:
        return []
    rows = _codex_entries(e) if provider == "codex" else _claude_entries(e)
    return [tuple(r) + (0,) * (4 - len(r)) for r in rows]


def _dedupe(entries):
    """Codex logs carry some messages twice (event + response item); drop adjacent repeats."""
    out = []
    for ent in entries:
        if out and out[-1]["role"] == ent["role"] and out[-1]["text"] == ent["text"]:
            continue
        out.append(ent)
    return out


def _mk(off, k, role, text, ts, n_img=0):
    return {"id": off * 8 + k, "role": role, "text": text[:TEXT_CAP], "ts": ts, "n_images": n_img}


def read_chat(path, provider, limit=40, before=None, after=None):
    """Entries oldest→newest. `before`/`after` are entry ids from an earlier call."""
    if provider == "hermes" and path:
        from . import hermes
        return hermes.read_chat(path, limit, before, after)
    if provider == "antigravity" and path:
        from . import antigravity
        return antigravity.read_chat(path, limit, before, after)
    if provider == "atlas-ingine" and path:
        from . import ingine
        return ingine.read_chat(path, limit, before, after)
    if not path or not os.path.exists(path):
        return {"entries": [], "before": None, "latest": None}
    size = os.path.getsize(path)
    limit = max(1, min(int(limit), 400))
    if after is not None:
        start = int(after) // 8
        out = []
        with open(path, "rb") as f:
            f.seek(start)
            data = f.read(min(size - start, 32 * BLOCK))
        pos = start
        for raw in data.split(b"\n"):
            line_off, pos = pos, pos + len(raw) + 1
            if pos > start + len(data):  # incomplete trailing line
                break
            for k, (role, text, ts, n_img) in enumerate(_parse(raw.decode(errors="replace"), provider)):
                ent = _mk(line_off, k, role, text, ts, n_img)
                if ent["id"] > int(after):
                    out.append(ent)
        out = _dedupe(out)
        return {"entries": out, "before": None, "latest": out[-1]["id"] if out else int(after)}
    end = size if before is None else int(before) // 8
    collected = []  # oldest -> newest
    buf, buf_start = b"", end
    with open(path, "rb") as f:
        while buf_start > 0 and len(collected) < limit + 1:
            read_from = max(0, buf_start - BLOCK)
            f.seek(read_from)
            buf = f.read(buf_start - read_from) + buf
            buf_start = read_from
            lines = buf.split(b"\n")
            # the first piece may be a partial line unless we reached the file start
            head = lines.pop(0) if buf_start > 0 else None
            off = buf_start + (len(head) + 1 if head is not None else 0)
            found = []
            for raw in lines:
                if raw:
                    for k, (role, text, ts, n_img) in enumerate(_parse(raw.decode(errors="replace"), provider)):
                        ent = _mk(off, k, role, text, ts, n_img)
                        if before is None or ent["id"] < int(before):
                            found.append(ent)
                off += len(raw) + 1
            collected = found + collected
            buf = head if head is not None else b""
            if buf_start == 0:
                break
    entries = _dedupe(collected[-limit - 1:])
    has_more = len(entries) > limit
    entries = entries[-limit:]
    return {"entries": entries, "before": entries[0]["id"] if has_more and entries else None,
            "latest": entries[-1]["id"] if entries else None}


def _codex_last_reply(path):
    """Newest completed user-facing Codex reply: ignores mid-turn commentary and open unfinished turns."""
    if not path or not os.path.exists(path):
        return "", None
    saw_complete = False
    parts, ts = [], None
    for line in _reverse_lines(path, 4 << 20):
        if '"type"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t = e.get("type")
        p = e.get("payload") if isinstance(e.get("payload"), dict) else {}
        pt = p.get("type")
        ets = e.get("timestamp")
        if t == "event_msg":
            if pt == "task_complete":
                msg = (p.get("last_agent_message") or "").strip()
                if msg:
                    return msg[:TEXT_CAP], ets
                saw_complete = True
                continue
            if pt == "task_started":
                if parts:
                    break
                return "", None
            if pt == "agent_message":
                if p.get("phase") == "commentary":
                    continue
                msg = (p.get("message") or "").strip()
                if msg:
                    if ts is None:
                        ts = ets
                    if not parts or parts[-1] != msg:
                        parts.append(msg)
                continue
            if pt == "user_message":
                if parts:
                    break
                return "", None
        elif t == "response_item":
            if pt == "message" and p.get("role") == "assistant":
                phase = p.get("phase")
                if phase == "commentary":
                    continue
                content = [c for c in p.get("content") or [] if isinstance(c, dict)]
                text = "\n".join(c.get("text", "") for c in content if c.get("text")).strip()
                if not text:
                    continue
                if phase == "final_answer":
                    return text[:TEXT_CAP], ets
                if ts is None:
                    ts = ets
                if not parts or parts[-1] != text:
                    parts.append(text)
            elif pt == "message" and p.get("role") == "user":
                content = [c for c in p.get("content") or [] if isinstance(c, dict)]
                text = "\n".join(c.get("text", "") for c in content if c.get("text")).strip()
                if text and not text.startswith(SKIP_USER_PREFIXES):
                    if parts:
                        break
                    if not saw_complete:
                        return "", None
            elif pt in ("function_call", "custom_tool_call"):
                if parts:
                    break
                if not saw_complete:
                    return "", None
    if not parts:
        return "", None
    return "\n\n".join(reversed(parts))[:TEXT_CAP], ts


def last_reply(path, provider):
    """(text, ts) of the newest user-facing assistant reply from the transcript tail (joining split trailing text blocks)."""
    if provider == "antigravity" and path:
        from . import antigravity
        return antigravity.last_reply(path)
    if provider == "atlas-ingine" and path:
        from . import ingine
        return ingine.last_reply(path)
    if provider == "codex" and path:
        return _codex_last_reply(path)
    r = read_chat(path, provider, limit=40)
    parts, ts = [], None
    for ent in reversed(r["entries"]):
        if ent["role"] == "assistant":
            if ts is None:
                ts = ent["ts"]
            if ent["text"]:
                parts.append(ent["text"])
        elif parts:
            break
    if not parts:
        return "", None
    return "\n\n".join(reversed(parts))[:TEXT_CAP], ts


def _reverse_lines(path, max_bytes=256 << 20):
    """Complete lines newest first (bounded). A Hermes session yields one JSON line per message."""
    if path.startswith("hermes:"):
        from . import hermes
        yield from hermes.lines_newest_first(path)
        return
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos = f.tell()
        stop = max(0, pos - max_bytes)
        tail = b""
        while pos > stop:
            step = min(BLOCK, pos - stop)
            pos -= step
            f.seek(pos)
            chunk = f.read(step) + tail
            lines = chunk.split(b"\n")
            tail = lines.pop(0) if pos > 0 else b""
            for raw in reversed(lines):
                if raw:
                    yield raw.decode(errors="replace")
            if pos == 0 and tail:
                yield tail.decode(errors="replace")


CLAUDE_WINDOW = 1_000_000  # recent Claude models in Claude Code; an approximation for other models


LIMIT_ERRORS = ("usage_limit_reached", "model_requires_usage_credits")


def limit_hit(path):
    """The CLI's usage-limit notice ("You've hit your weekly limit", "out of usage credits") when it is the last
    thing in a Claude transcript, i.e. the agent stopped on it: {uuid, ts, text, kind}. None otherwise."""
    if not path:
        return None
    try:
        for line in _reverse_lines(path, 4 << 20):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") not in ("user", "assistant") or e.get("isMeta"):
                continue
            msg = e.get("message") or {}
            if e["type"] == "user":
                return None  # someone spoke after it
            if msg.get("model") != "<synthetic>":
                return None
            if e.get("apiError") in LIMIT_ERRORS:
                text = " ".join(c.get("text", "") for c in msg.get("content") or [] if isinstance(c, dict)).strip()
                info = ((e.get("apiErrorParams") or {}).get("rate_limit_info") or {})
                return {"uuid": e.get("uuid") or e.get("timestamp"), "ts": e.get("timestamp"), "text": text,
                        "kind": info.get("rateLimitType") or e["apiError"]}
            # other synthetic notes ("No response requested.") sit on top of it; keep looking
    except OSError:
        return None
    return None


CLAUDE_WINDOW = 1_000_000  # Claude Code 2.1 runs Fable/Opus 5.x with a 1M window here; approximate for others



def usage_stats(path, provider, since_epoch):
    """{'context_tokens', 'context_window', 'tokens_24h', 'last_turn'} from a transcript.

    tokens_24h counts input + cache writes + output (cache reads excluded: cheap and re-counted every call)."""
    from .store import epoch
    out = {"context_tokens": None, "context_window": None, "tokens_24h": 0, "last_turn": None}
    if provider == "hermes" and path:
        from . import hermes
        return hermes.usage_stats(path, since_epoch)
    if provider == "antigravity" and path:
        from . import antigravity
        return antigravity.usage_stats(path, since_epoch)
    if provider == "atlas-ingine" and path:
        from . import ingine
        return ingine.usage_stats(path, since_epoch)
    if not path or not os.path.exists(path):
        return out
    seen = set()
    for line in _reverse_lines(path):
        if provider != "codex":
            if '"usage"' not in line or '"assistant"' not in line:
                if '"timestamp"' in line and '"type":"user"' in line:
                    try:
                        if epoch(json.loads(line).get("timestamp")) < since_epoch and out["context_tokens"] is not None:
                            break
                    except ValueError:
                        pass
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("type") != "assistant" or e.get("isSidechain"):
                continue
            msg = e.get("message") or {}
            u = msg.get("usage") or {}
            mid = msg.get("id") or e.get("uuid")
            if mid in seen:
                continue
            seen.add(mid)
            ctx = (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + \
                (u.get("cache_read_input_tokens") or 0)
            if not ctx:  # synthetic messages (rate-limit notices) carry no usage
                continue
            if out["context_tokens"] is None:
                out["context_tokens"] = ctx + (u.get("output_tokens") or 0)
                out["context_window"] = CLAUDE_WINDOW
                out["last_turn"] = {"input_tokens": ctx, "output_tokens": u.get("output_tokens") or 0,
                                    "cache_read": u.get("cache_read_input_tokens") or 0, "cost_usd": None,
                                    "at": e.get("timestamp")}
            if epoch(e.get("timestamp")) < since_epoch:
                break
            out["tokens_24h"] += (u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0) + \
                (u.get("output_tokens") or 0)
        else:
            if '"token_count"' not in line:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            info = (e.get("payload") or {}).get("info") or {}
            last = info.get("last_token_usage") or {}
            if out["context_tokens"] is None and last:
                out["context_tokens"] = last.get("input_tokens", 0) + last.get("output_tokens", 0)
                out["context_window"] = info.get("model_context_window")
                out["last_turn"] = {"input_tokens": last.get("input_tokens", 0),
                                    "output_tokens": last.get("output_tokens", 0),
                                    "cache_read": last.get("cached_input_tokens", 0), "cost_usd": None,
                                    "at": e.get("timestamp")}
            if epoch(e.get("timestamp")) < since_epoch:
                break
            if last:
                out["tokens_24h"] += max(0, last.get("input_tokens", 0) - last.get("cached_input_tokens", 0)) + \
                    last.get("output_tokens", 0)
    return out


def image_at(path, provider, entry_id, n):
    """(bytes, media_type) of the n-th image in the transcript line behind a chat entry id."""
    off = int(entry_id) // 8
    with open(path, "rb") as f:
        f.seek(off)
        line = f.readline(64 << 20)
    e = json.loads(line)
    if provider != "codex":
        blocks = [c for c in ((e.get("message") or {}).get("content") or []) if isinstance(c, dict)
                  and c.get("type") == "image"]
        src = blocks[int(n)].get("source") or {}
        return base64.b64decode(src.get("data", "")), src.get("media_type", "image/png")
    blocks = [c for c in ((e.get("payload") or {}).get("content") or []) if isinstance(c, dict)
              and c.get("type") == "input_image"]
    url = blocks[int(n)].get("image_url", "")
    head, _, data = url.partition(",")
    media = head[5:].split(";")[0] if head.startswith("data:") else "image/png"
    return base64.b64decode(data), media
