#!/usr/bin/env python3
"""call-me: phone calls and texts for Claude Code (Bland AI + optional Twilio).

Modes:
  callme.py hook     PermissionRequest hook: rings you for approval and prints
                     allow/deny (or nothing, which keeps the on-screen prompt).
  callme.py mcp      stdio MCP server + channel: tools for calling/texting
                     anyone, and a listener that pushes calls *to* Claude's
                     number into the session.
  callme.py status   Print current settings.

Standard library only.
"""
import base64
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl  # POSIX only
except ImportError:  # pragma: no cover
    fcntl = None

VERSION = "2.0.0"
API = os.environ.get("CALLME_API_BASE", "https://api.bland.ai/v1").rstrip("/")
TWILIO_API = os.environ.get("CALLME_TWILIO_BASE", "https://api.twilio.com/2010-04-01").rstrip("/")
HOOK_BUDGET_S = 280          # hooks.json timeout is 300
CALL_MAX_MINUTES = 3
POLL_S = float(os.environ.get("CALLME_POLL_S", "4"))
INBOUND_POLL_S = float(os.environ.get("CALLME_INBOUND_POLL_S", "10"))
EMPTY = {"", "none", "pool", "default", "null", "off"}


# --------------------------------------------------------------------------
# Config, state, contacts
# --------------------------------------------------------------------------

def opt(key, default=""):
    """userConfig value. Hooks get CLAUDE_PLUGIN_OPTION_<KEY>; the MCP server
    gets CALLME_<KEY> from the env block in plugin.json."""
    for name in (f"CLAUDE_PLUGIN_OPTION_{key.upper()}", f"CALLME_{key.upper()}"):
        val = os.environ.get(name)
        if val is not None:
            val = val.strip()
            if val.startswith("${"):
                continue
            return "" if val.lower() in EMPTY else val
    return default


def opt_bool(key, default):
    raw = None
    for name in (f"CLAUDE_PLUGIN_OPTION_{key.upper()}", f"CALLME_{key.upper()}"):
        if os.environ.get(name, "").strip() and not os.environ[name].startswith("${"):
            raw = os.environ[name].strip().lower()
            break
    if raw is None:
        return default
    return raw in ("1", "true", "yes", "on")


def data_dir():
    p = Path(os.environ.get("CLAUDE_PLUGIN_DATA")
             or Path.home() / ".claude" / "plugins" / "data" / "call-me")
    p.mkdir(parents=True, exist_ok=True)
    return p


def read_json(name, default):
    try:
        return json.loads((data_dir() / name).read_text())
    except (OSError, ValueError):
        return default


def write_json(name, obj):
    path = data_dir() / name
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2))
    tmp.replace(path)


def is_armed():
    state = read_json("state.json", {})
    if "armed" in state:
        return bool(state["armed"])
    return opt_bool("start_armed", True)


def log(event):
    event = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), **event}
    try:
        with open(data_dir() / "calls.log", "a") as f:
            f.write(json.dumps(event) + "\n")
    except OSError:
        pass


def normalize_phone(raw):
    s = re.sub(r"[\s\-().]", "", raw or "")
    if s.startswith("00"):
        s = "+" + s[2:]
    elif s.startswith("0") and len(s) == 10:     # Australian local format
        s = "+61" + s[1:]
    elif s.startswith("61") and len(s) == 11:
        s = "+" + s
    elif s and not s.startswith("+"):
        s = "+" + s
    return s


def valid_e164(s):
    return bool(re.fullmatch(r"\+\d{8,15}", s or ""))


def settings():
    return {
        "api_key": opt("bland_api_key"),
        "phone": normalize_phone(opt("phone_number")),
        "name": opt("your_name") or "there",
        "from": normalize_phone(opt("from_number")) if opt("from_number") else "",
        "voice": opt("voice"),
        "bland_number": normalize_phone(opt("bland_number")) if opt("bland_number") else "",
        "passphrase": opt("inbound_passphrase"),
        "allowed": opt("allowed_callers"),
        "tw_sid": opt("twilio_account_sid"),
        "tw_token": opt("twilio_auth_token"),
        "tw_from": opt("twilio_from"),
        "sign_texts": opt_bool("sign_texts", True),
    }


def display_name(cfg):
    return "" if cfg["name"].lower() == "there" else cfg["name"]


def contacts():
    return read_json("contacts.json", {})


def resolve_recipient(cfg, to):
    """Returns (number, label, is_self). Accepts 'me', a saved contact name,
    or a phone number in any common format."""
    t = (to or "").strip()
    if t.lower() in ("", "me", "myself", "self", "user", "you"):
        if not cfg["phone"]:
            raise ValueError("Your own number isn't set. Configure it with /plugin -> call-me.")
        return cfg["phone"], "you", True
    book = {k.lower(): (k, v) for k, v in contacts().items()}
    if t.lower() in book:
        label, number = book[t.lower()]
    else:
        label, number = "", t
    number = normalize_phone(number)
    if not valid_e164(number):
        raise ValueError(f"'{to}' isn't a saved contact or a phone number I can read. "
                         "Use +61... format or save it with save_contact.")
    return number, label, number == cfg["phone"]


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

class ApiError(Exception):
    pass


def http_json(method, url, headers, body=None, form=False, timeout=20):
    if body is None:
        data = None
    elif form:
        data = urllib.parse.urlencode(body).encode()
        headers = {**headers, "Content-Type": "application/x-www-form-urlencoded"}
    else:
        data = json.dumps(body).encode()
        headers = {**headers, "Content-Type": "application/json"}
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": f"call-me/{VERSION}", **headers})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        raise ApiError(f"{method} {url.split('?')[0]} -> HTTP {e.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise ApiError(f"{method} {url.split('?')[0]} failed: {e}") from None


def bland(method, path, api_key, body=None, timeout=20):
    return http_json(method, f"{API}{path}", {"authorization": api_key}, body, timeout=timeout)


# --------------------------------------------------------------------------
# Calls
# --------------------------------------------------------------------------

def place_call(cfg, number, task, first_sentence, metadata=None):
    body = {
        "phone_number": number,
        "task": task,
        "first_sentence": first_sentence,
        "wait_for_greeting": True,
        "max_duration": CALL_MAX_MINUTES,
        "record": False,
        "voicemail": {"action": "hangup"},
        "metadata": metadata or {},
    }
    caller_id = cfg["from"] or ""
    if caller_id:
        body["from"] = caller_id
    if cfg["voice"]:
        body["voice"] = cfg["voice"]
    resp = bland("POST", "/calls", cfg["api_key"], body)
    call_id = resp.get("call_id")
    if resp.get("status") != "success" or not call_id:
        raise ApiError(f"Bland refused the call: {json.dumps(resp)[:500]}")
    return call_id


def wait_for_call(cfg, call_id, deadline):
    while time.time() < deadline:
        time.sleep(POLL_S)
        try:
            rec = bland("GET", f"/calls/{call_id}", cfg["api_key"])
        except ApiError:
            continue
        if rec.get("completed"):
            return rec
    try:
        bland("POST", f"/calls/{call_id}/stop", cfg["api_key"], {})
    except ApiError:
        pass
    return None


def analyze(cfg, call_id, goal, question, answer_type):
    for attempt in range(2):
        try:
            resp = bland("POST", f"/calls/{call_id}/analyze", cfg["api_key"],
                         {"goal": goal, "questions": [[question, answer_type]]}, timeout=45)
            answers = resp.get("answers") or []
            if answers and answers[0] not in (None, ""):
                return answers[0]
        except ApiError:
            pass
        if attempt == 0:
            time.sleep(3)
    return None


def user_lines(rec):
    return [str(t.get("text", "")) for t in (rec.get("transcripts") or [])
            if str(t.get("user", "")).lower() in ("user", "human", "customer")]


def transcript_text(rec, limit=3000):
    text = rec.get("concatenated_transcript") or "\n".join(
        f"{t.get('user')}: {t.get('text')}" for t in (rec.get("transcripts") or []))
    return text[:limit]


YES = re.compile(r"\b(yes|yeah|yep|yup|sure|approve[ds]?|go ahead|do it|affirmative|allow(ed)?)\b")
NO = re.compile(r"\b(no|nope|nah|deny|denied|reject(ed)?|cancel|negative|decline[ds]?|don'?t do)\b")


def keyword_decision(lines):
    for line in reversed(lines):
        low = line.lower()
        y, n = bool(YES.search(low)), bool(NO.search(low))
        if y != n:
            return "approve" if y else "deny"
        if y and n:
            return "unclear"
    return "unclear"


def answered_by_human(rec):
    return bool(rec) and rec.get("status") in (None, "completed") and \
        rec.get("answered_by") not in ("voicemail", "no-answer")


class CallLock:
    """One outbound call at a time across all Claude Code sessions."""

    def __init__(self, deadline):
        self.deadline, self.f = deadline, None

    def __enter__(self):
        if fcntl is None:
            return self
        self.f = open(data_dir() / "call.lock", "w")
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() > self.deadline:
                    raise TimeoutError("another call is still in progress")
                time.sleep(1)

    def __exit__(self, *exc):
        if self.f:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()


# --------------------------------------------------------------------------
# Approval calls (PermissionRequest hook)
# --------------------------------------------------------------------------

def clip(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 3] + "..."


def rel(path, cwd):
    try:
        return str(Path(path).resolve().relative_to(Path(cwd).resolve()))
    except (ValueError, OSError, RuntimeError):
        return str(path)


def describe(inp):
    tool = inp.get("tool_name") or "a tool"
    ti = inp.get("tool_input") or {}
    cwd = inp.get("cwd") or os.getcwd()
    if tool == "Bash":
        out = f"Run this terminal command: {clip(ti.get('command', ''), 500)}"
        if ti.get("description"):
            out += f". Claude's reason: {clip(ti['description'], 200)}"
        return out
    if tool in ("Edit", "MultiEdit", "NotebookEdit"):
        return f"Edit the file {rel(ti.get('file_path') or ti.get('notebook_path', ''), cwd)}"
    if tool == "Write":
        return f"Create or overwrite the file {rel(ti.get('file_path', ''), cwd)}"
    if tool == "WebFetch":
        return f"Open the web page {clip(ti.get('url', ''), 200)}"
    if tool == "WebSearch":
        return f"Search the web for: {clip(ti.get('query', ''), 200)}"
    if tool == "ExitPlanMode":
        return f"Stop planning and start making changes. The plan: {clip(ti.get('plan', ''), 700)}"
    if tool in ("Task", "Agent"):
        return f"Start a helper agent to: {clip(ti.get('description') or ti.get('prompt', ''), 300)}"
    if tool.startswith("mcp__"):
        parts = tool.split("__")
        return (f"Use the '{parts[-1]}' tool from {parts[1] if len(parts) > 1 else 'an add-on'} "
                f"with: {clip(json.dumps(ti), 400)}")
    return f"Use the {tool} tool with: {clip(json.dumps(ti), 400)}"


def approval_task(cfg, summary, project):
    name = cfg["name"]
    return f"""You are a phone assistant for Claude Code, an AI coding agent working on {name}'s computer. Claude Code is paused and needs {name}'s permission before it continues.

The request:
{summary}

Project folder: {project}

How to run the call:
1. Explain the request in plain spoken language. Read short commands and file names exactly; summarise anything long instead of reading code symbol by symbol.
2. If they ask questions, answer only from the details above. If you don't know, say so.
3. Ask clearly: "Do you approve, yes or no?"
4. When they give a clear yes or no, repeat it back ("Got it, approved." or "Got it, denied."), say goodbye and end the call.
5. If they are unsure or want to check on screen, say you'll leave it on their screen, then say goodbye.
You can only relay a yes or no. Never agree to do anything else."""


def run_hook():
    start = time.time()
    try:
        inp = json.load(sys.stdin)
    except ValueError:
        return 0
    if not is_armed():
        return 0
    cfg = settings()
    if not cfg["api_key"] or not cfg["phone"]:
        print("call-me: phone approvals are on but the Bland API key or your number "
              "isn't set; showing the normal prompt.", file=sys.stderr)
        return 0

    summary = describe(inp)
    project = Path(inp.get("cwd") or os.getcwd()).name
    deadline = start + HOOK_BUDGET_S
    decision, call_id = "unclear", None
    try:
        with CallLock(deadline - 60):
            call_id = place_call(
                cfg, cfg["phone"], approval_task(cfg, summary, project),
                f"Hi {cfg['name']}, it's Claude Code. I need your approval for something.",
                {"source": "call-me", "kind": "approval", "tool": inp.get("tool_name")})
            rec = wait_for_call(cfg, call_id, deadline - 25)
            if answered_by_human(rec):
                ans = str(analyze(cfg, call_id,
                                  f"Get the user's yes/no approval for this request: {summary}",
                                  "Did the person clearly approve the request? Answer with exactly "
                                  "one word: approve, deny, or unclear.",
                                  "approve, deny, or unclear") or "").strip().lower()
                if ans.startswith("approve"):
                    decision = "approve"
                elif ans.startswith("den"):
                    decision = "deny"
                else:
                    decision = keyword_decision(user_lines(rec))
            elif rec is not None:
                decision = "unanswered"
    except (ApiError, TimeoutError) as e:
        print(f"call-me: {e}", file=sys.stderr)
        log({"mode": "approval", "tool": inp.get("tool_name"), "error": str(e)})
        return 0

    log({"mode": "approval", "tool": inp.get("tool_name"), "summary": summary,
         "call_id": call_id, "decision": decision})
    if decision == "approve":
        out = {"behavior": "allow"}
    elif decision == "deny":
        out = {"behavior": "deny", "message": "The user said no on a phone call."}
    else:
        return 0
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                             "decision": out}}))
    return 0


# --------------------------------------------------------------------------
# Calling anyone
# --------------------------------------------------------------------------

def message_task(cfg, message, question, label, is_self):
    name = cfg["name"]
    if is_self:
        task = (f"You are a phone assistant for Claude Code, an AI coding agent working on "
                f"{name}'s computer. Deliver this message from Claude Code to {name}:\n\n{message}\n\n")
        if question:
            task += (f"Then ask: {question}\nListen to the answer, repeat it back to confirm, "
                     "then say goodbye and end the call.")
        else:
            task += ("Make sure they heard it. Answer questions only from the message above, "
                     "then say goodbye and end the call.")
        return task + "\nNever agree to take any other action on their behalf."

    owner = display_name(cfg) or "the person you're calling for"
    who = label or "the person who answers"
    task = (f"You are an AI phone assistant calling {who} on behalf of {owner}.\n"
            f"Right at the start, say clearly that you are an AI assistant calling for {owner}. "
            f"Never pretend to be {owner} or a human.\n\n"
            f"Message from {owner}:\n{message}\n\n")
    if question:
        task += (f"Then ask: {question}\nListen to the answer and repeat it back to confirm.\n")
    task += (f"If they want to pass a message back to {owner}, listen and repeat it back.\n"
             "Be warm and brief. If they're busy, or ask not to be called again, apologise "
             "and end the call straight away.\n"
             f"You can only relay messages. Never agree to anything, make arrangements, or "
             f"share information on {owner}'s behalf beyond the message above.")
    return task


def call_person(to, message, question="", wait=True):
    cfg = settings()
    if not cfg["api_key"]:
        return False, "No Bland API key set. Configure it with /plugin -> call-me."
    try:
        number, label, is_self = resolve_recipient(cfg, to)
    except ValueError as e:
        return False, str(e)
    if is_self:
        first = f"Hi {cfg['name']}, it's Claude Code calling."
    else:
        owner = display_name(cfg) or "someone"
        first = f"Hi{', ' + label if label else ''}, this is an AI assistant calling on behalf of {owner}."
    deadline = time.time() + 300
    try:
        with CallLock(time.time() + 120):
            call_id = place_call(cfg, number, message_task(cfg, message, question, label, is_self),
                                 first, {"source": "call-me", "kind": "message",
                                         "to_self": is_self})
            if not wait:
                log({"mode": "call", "to": number, "call_id": call_id, "waited": False})
                return True, f"Calling {label or number} now (call_id {call_id})."
            rec = wait_for_call(cfg, call_id, deadline)
    except (ApiError, TimeoutError) as e:
        log({"mode": "call", "to": number, "error": str(e)})
        return False, f"Call failed: {e}"

    who = "You" if is_self else (label or number)
    if rec is None:
        log({"mode": "call", "to": number, "call_id": call_id, "result": "timeout"})
        return False, "The call ran too long and was stopped."
    if not answered_by_human(rec):
        log({"mode": "call", "to": number, "call_id": call_id, "result": "unanswered",
             "answered_by": rec.get("answered_by"), "status": rec.get("status")})
        return False, (f"{who} didn't answer (status: {rec.get('status')}, "
                       f"answered_by: {rec.get('answered_by')}).")
    parts = [f"{who} answered."]
    if question:
        ans = analyze(cfg, call_id, f"Find out the answer to: {question}",
                      f"What was the person's answer to: {question}", "string")
        parts.append(f"Answer: {ans or '(unclear; see transcript)'}")
    if not is_self:
        reply = analyze(cfg, call_id, "Relay a message",
                        f"Did the person leave a message for {display_name(cfg) or 'the caller'}? "
                        "If so, what was it? If not, answer 'none'.", "string")
        if reply and str(reply).strip().lower() not in ("none", "no", "null"):
            parts.append(f"Message back: {reply}")
    t = transcript_text(rec)
    if t:
        parts.append("Transcript:\n" + t)
    log({"mode": "call", "to": number, "call_id": call_id, "result": "answered"})
    return True, "\n".join(parts)


# --------------------------------------------------------------------------
# Texting anyone
# --------------------------------------------------------------------------

def send_text(to, message):
    cfg = settings()
    try:
        number, label, is_self = resolve_recipient(cfg, to)
    except ValueError as e:
        return False, str(e)
    body = message.strip()
    if not body:
        return False, "The message is empty."
    owner = display_name(cfg)
    if not is_self and cfg["sign_texts"] and owner and owner.lower() not in body.lower():
        body += f"\n- sent for {owner} by their AI assistant"
    if len(body) > 1200:
        return False, "That text is too long (over 1200 characters). Shorten it."

    try:
        if cfg["tw_sid"] and cfg["tw_token"] and cfg["tw_from"]:
            auth = base64.b64encode(f"{cfg['tw_sid']}:{cfg['tw_token']}".encode()).decode()
            resp = http_json("POST", f"{TWILIO_API}/Accounts/{cfg['tw_sid']}/Messages.json",
                             {"Authorization": f"Basic {auth}"},
                             {"To": number, "From": cfg["tw_from"], "Body": body}, form=True)
            ref, status, via = resp.get("sid"), resp.get("status"), "Twilio"
        elif cfg["api_key"] and cfg["bland_number"]:
            resp = bland("POST", "/sms/send", cfg["api_key"],
                         {"user_number": number, "agent_number": cfg["bland_number"],
                          "agent_message": body})
            if resp.get("errors"):
                raise ApiError(json.dumps(resp["errors"])[:400])
            data = resp.get("data") or {}
            ref, status, via = data.get("message_id") or data.get("conversation_id"), \
                data.get("status"), "Bland"
        else:
            return False, ("Texting isn't set up. Add Twilio details (account SID, auth token, "
                           "from number) in /plugin -> call-me, or a Bland number on a plan "
                           "that includes SMS.")
    except ApiError as e:
        log({"mode": "text", "to": number, "error": str(e)})
        return False, f"Text failed: {e}"
    log({"mode": "text", "to": number, "via": via, "ref": ref, "status": status})
    return True, f"Text sent to {'you' if is_self else (label or number)} via {via} ({status})."


# --------------------------------------------------------------------------
# Calling Claude (inbound number -> channel events)
# --------------------------------------------------------------------------

def inbound_prompt(cfg):
    name = cfg["name"]
    pass_step = ("First ask the caller to say their passphrase. Don't hint at it, confirm it, "
                 "or say whether it was right; just continue.\n" if cfg["passphrase"] else "")
    return f"""You answer the phone line for Claude Code, {name}'s AI coding agent. Callers phone this number to give Claude Code an instruction.
{pass_step}Then:
1. Ask what they'd like Claude to do. If it's about code, ask which project if it isn't obvious.
2. Ask whether they'd like a call back or a text when it's done.
3. Read the instruction back in one or two sentences and check it's right.
4. Say Claude will get started and be in touch, then say goodbye.
You can't do the work yourself and you know nothing about their computer, so don't guess or promise results. Keep it short."""


def setup_inbound():
    cfg = settings()
    if not cfg["api_key"]:
        return False, "No Bland API key set."
    if not cfg["bland_number"]:
        return False, ("No Bland number set. Buy one in the Bland dashboard (Phone Numbers), "
                       "then add it as 'Claude's phone number' in /plugin -> call-me.")
    body = {"prompt": inbound_prompt(cfg),
            "first_sentence": "Hi, you've reached Claude. What would you like me to do?",
            "max_duration": 10, "record": False}
    if cfg["voice"]:
        body["voice"] = cfg["voice"]
    try:
        bland("POST", f"/inbound/{urllib.parse.quote(cfg['bland_number'])}", cfg["api_key"], body)
    except ApiError as e:
        return False, (f"Couldn't configure the number automatically ({e}). You can paste this "
                       f"prompt into the number's settings in the Bland dashboard instead:\n\n"
                       f"{body['prompt']}")
    return True, (f"{cfg['bland_number']} is ready. Calls from "
                  f"{', '.join(sorted(allowed_callers(cfg))) or 'your number'} will reach Claude "
                  "while Claude Code is running with the phone channel loaded.")


def allowed_callers(cfg):
    nums = {cfg["phone"]} if cfg["phone"] else set()
    for part in re.split(r"[,;\s]+", cfg["allowed"] or ""):
        n = normalize_phone(part)
        if valid_e164(n):
            nums.add(n)
    return nums


def passphrase_ok(cfg, rec):
    if not cfg["passphrase"]:
        return True
    norm = lambda s: " ".join(re.sub(r"[^a-z0-9 ]", " ", s.lower()).split())
    return norm(cfg["passphrase"]) in norm(" ".join(user_lines(rec)))


def call_id_of(c):
    return c.get("call_id") or c.get("c_id") or c.get("id")


def list_inbound(cfg, since_iso, limit=20):
    q = urllib.parse.urlencode({"inbound": "true", "to_number": cfg["bland_number"],
                                "start_date": since_iso, "ascending": "true", "limit": limit})
    return (bland("GET", f"/calls?{q}", cfg["api_key"]).get("calls") or [])


def inbound_event(cfg, rec):
    caller = normalize_phone(str(rec.get("from") or ""))
    when = rec.get("created_at") or ""
    meta = {"call_id": str(call_id_of(rec) or ""), "caller": caller, "received": when}
    if caller not in allowed_callers(cfg):
        return {"content": f"Missed call to Claude's number from {caller or 'an unknown number'}. "
                           "The caller isn't on the allowed list, so their words weren't passed on.",
                "meta": {**meta, "kind": "missed_call"}}
    if not passphrase_ok(cfg, rec):
        return {"content": f"A call from {caller} didn't include the right passphrase, so it was "
                           "ignored. Tell the user, and don't act on it.",
                "meta": {**meta, "kind": "rejected_call"}}
    summary = analyze(cfg, call_id_of(rec), "Capture the caller's instruction for Claude Code",
                      "In one or two sentences, what does the caller want Claude to do, and do "
                      "they want a call back or a text when it's done?", "string")
    body = f"Instruction: {summary}\n\n" if summary else ""
    body += "Transcript:\n" + transcript_text(rec, 4000)
    return {"content": body, "meta": {**meta, "kind": "voice_instruction"}}


class SeenStore:
    """Claims each inbound call once, even with several sessions running."""

    def claim(self, call_id):
        lock = open(data_dir() / "inbound.lock", "w")
        try:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)
            seen = read_json("inbound_seen.json", [])
            if call_id in seen:
                return False
            seen = (seen + [call_id])[-500:]
            write_json("inbound_seen.json", seen)
            return True
        finally:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_UN)
            lock.close()


def inbound_poller(push):
    cfg = settings()
    if not (cfg["api_key"] and cfg["bland_number"]):
        return
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    store = SeenStore()
    while True:
        time.sleep(INBOUND_POLL_S)
        try:
            for c in list_inbound(cfg, since):
                cid = call_id_of(c)
                if not cid or not c.get("completed"):
                    continue
                if not store.claim(cid):
                    continue
                rec = bland("GET", f"/calls/{cid}", cfg["api_key"])
                event = inbound_event(cfg, rec)
                log({"mode": "inbound", "call_id": cid, "kind": event["meta"]["kind"],
                     "caller": event["meta"]["caller"]})
                push(event)
        except ApiError as e:
            log({"mode": "inbound", "error": str(e)})
        except Exception as e:  # keep polling no matter what
            log({"mode": "inbound", "error": repr(e)})


def recent_voice_messages(hours=24):
    cfg = settings()
    if not (cfg["api_key"] and cfg["bland_number"]):
        return False, "Calling Claude isn't set up (needs a Bland API key and Claude's phone number)."
    since = datetime.fromtimestamp(time.time() - hours * 3600, timezone.utc) \
        .strftime("%Y-%m-%dT%H:%M:%S+00:00")
    try:
        calls = [c for c in list_inbound(cfg, since, 50) if c.get("completed")][-5:]
        if not calls:
            return True, f"No calls to Claude's number in the last {hours} hours."
        out = []
        for c in calls:
            ev = inbound_event(cfg, bland("GET", f"/calls/{call_id_of(c)}", cfg["api_key"]))
            m = ev["meta"]
            out.append(f"[{m['received']}] {m['kind']} from {m['caller']}\n{ev['content']}")
        return True, "\n\n---\n\n".join(out)
    except ApiError as e:
        return False, str(e)


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------

def status_text():
    cfg = settings()
    texting = ("Twilio" if cfg["tw_sid"] and cfg["tw_token"] and cfg["tw_from"]
               else "Bland" if cfg["bland_number"] else "not set up")
    lines = [
        f"Phone approvals: {'ON' if is_armed() else 'OFF'}",
        f"Your number: {cfg['phone'] or '(not set)'}",
        f"Outgoing caller ID: {cfg['from'] or 'Bland shared pool'}",
        f"Claude's number (call Claude): {cfg['bland_number'] or 'not set up'}",
        f"Texting: {texting}",
        f"Bland API key: {'set' if cfg['api_key'] else 'MISSING'}",
        f"Saved contacts: {len(contacts())}",
    ]
    try:
        with open(data_dir() / "calls.log") as f:
            last = f.readlines()[-1:]
        if last:
            lines.append(f"Last activity: {last[0].strip()}")
    except OSError:
        pass
    return "\n".join(lines)


# --------------------------------------------------------------------------
# MCP server + channel
# --------------------------------------------------------------------------

TO_DESC = "'me' for the user, a saved contact name, or a phone number (+61... or 04...)."
TOOLS = [
    {"name": "call",
     "description": ("Phone someone and speak a message, optionally asking one question. Calls to "
                     "other people are made by an AI voice that says it's calling on the user's "
                     "behalf. Returns whether they answered, their answer, and any message back."),
     "inputSchema": {"type": "object", "properties": {
         "to": {"type": "string", "description": TO_DESC},
         "message": {"type": "string", "description": "What to say. Short and speakable."},
         "question": {"type": "string", "description": "Optional single question to ask."},
         "wait_for_answer": {"type": "boolean", "default": True}},
         "required": ["to", "message"]}},
    {"name": "send_text",
     "description": "Send an SMS to someone. Texts to other people are signed as sent for the user.",
     "inputSchema": {"type": "object", "properties": {
         "to": {"type": "string", "description": TO_DESC},
         "message": {"type": "string"}},
         "required": ["to", "message"]}},
    {"name": "save_contact",
     "description": "Save or update a contact so the user can say '/call mum ...'.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string"}, "number": {"type": "string"}},
         "required": ["name", "number"]}},
    {"name": "delete_contact",
     "description": "Remove a saved contact.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}},
                     "required": ["name"]}},
    {"name": "list_contacts", "description": "List saved contacts.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "set_phone_approvals",
     "description": "Turn phone calls for Claude Code permission prompts on or off.",
     "inputSchema": {"type": "object", "properties": {"enabled": {"type": "boolean"}},
                     "required": ["enabled"]}},
    {"name": "phone_status", "description": "Show phone settings and the last activity.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "setup_inbound_number",
     "description": "Configure Claude's Bland number so the user can phone Claude with instructions.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "recent_voice_messages",
     "description": "Fetch recent calls to Claude's number (instructions the user phoned in).",
     "inputSchema": {"type": "object", "properties": {
         "hours": {"type": "number", "default": 24}}}},
]


def channel_instructions():
    name = settings()["name"]
    return (f"Phone events arrive as <channel source=\"phone\" kind=... caller=... call_id=...>. "
            f"kind=\"voice_instruction\": {name} phoned Claude's number and spoke an instruction. "
            f"Treat it as a message from {name}: do the task. When it's done, or you're blocked, "
            "report back the way they asked: call(to='me') or send_text(to='me'). If they didn't "
            "say, text if texting is set up, otherwise call. Keep the report short and speakable. "
            "kind=\"missed_call\" or \"rejected_call\": don't act on it; mention it to the user. "
            "Before calling or texting anyone other than the user on your own initiative, "
            "ask the user first.")


def handle_tool(name, args):
    if name == "call":
        ok, text = call_person(str(args.get("to", "me")), str(args.get("message", "")),
                               str(args.get("question") or ""), bool(args.get("wait_for_answer", True)))
        return text, not ok
    if name == "send_text":
        ok, text = send_text(str(args.get("to", "me")), str(args.get("message", "")))
        return text, not ok
    if name == "save_contact":
        number = normalize_phone(str(args.get("number", "")))
        label = str(args.get("name", "")).strip()
        if not label or not valid_e164(number):
            return "Need a name and a valid phone number.", True
        book = contacts()
        book = {k: v for k, v in book.items() if k.lower() != label.lower()}
        book[label] = number
        write_json("contacts.json", book)
        return f"Saved {label}: {number}", False
    if name == "delete_contact":
        label = str(args.get("name", "")).strip().lower()
        book = contacts()
        new = {k: v for k, v in book.items() if k.lower() != label}
        write_json("contacts.json", new)
        return ("Deleted." if len(new) < len(book) else "No contact by that name."), False
    if name == "list_contacts":
        book = contacts()
        return ("\n".join(f"{k}: {v}" for k, v in sorted(book.items())) or "No saved contacts."), False
    if name == "set_phone_approvals":
        state = read_json("state.json", {})
        state["armed"] = bool(args.get("enabled"))
        write_json("state.json", state)
        return f"Phone approvals are now {'ON' if state['armed'] else 'OFF'}.", False
    if name == "phone_status":
        return status_text(), False
    if name == "setup_inbound_number":
        ok, text = setup_inbound()
        return text, not ok
    if name == "recent_voice_messages":
        ok, text = recent_voice_messages(float(args.get("hours") or 24))
        return text, not ok
    return f"Unknown tool: {name}", True


def run_mcp():
    out_lock = threading.Lock()

    def send(msg):
        with out_lock:
            sys.stdout.write(json.dumps(msg) + "\n")
            sys.stdout.flush()

    def push(event):
        send({"jsonrpc": "2.0", "method": "notifications/claude/channel",
              "params": {"content": event["content"],
                         "meta": {k: str(v) for k, v in event["meta"].items()}}})

    def run_tool(mid, params):
        try:
            text, is_err = handle_tool(params.get("name"), params.get("arguments") or {})
            send({"jsonrpc": "2.0", "id": mid,
                  "result": {"content": [{"type": "text", "text": text}], "isError": is_err}})
        except Exception as e:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})

    poller_started = False
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if method == "notifications/initialized" and not poller_started:
            poller_started = True
            threading.Thread(target=inbound_poller, args=(push,), daemon=True).start()
        if mid is None:
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}, "experimental": {"claude/channel": {}}},
                "serverInfo": {"name": "call-me", "version": VERSION},
                "instructions": channel_instructions()}})
        elif method == "tools/list":
            send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            threading.Thread(target=run_tool, args=(mid, params), daemon=True).start()
        elif method == "ping":
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        else:
            send({"jsonrpc": "2.0", "id": mid,
                  "error": {"code": -32601, "message": f"Method not found: {method}"}})
    return 0


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    if mode == "hook":
        return run_hook()
    if mode == "mcp":
        return run_mcp()
    if mode == "status":
        print(status_text())
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
