---
name: call
description: Phone or text anyone, including the user. Use when the user types /call, asks to call or text someone or to be called, wants phone approvals on or off, wants to set up calling Claude, or when you need a decision from the user and they've said they're away.
argument-hint: "[me | <name or number>] <message>  |  msg <name or number> <text>  |  on | off | status | test | setup"
---

# /call

Arguments: `$ARGUMENTS`

Use the tools from this plugin's `phone` MCP server: `call`, `send_text`, `save_contact`, `delete_contact`, `list_contacts`, `set_phone_approvals`, `phone_status`, `setup_inbound_number`, `recent_voice_messages`.

## Reading the arguments

| The user typed | Do this |
|---|---|
| `on` / `off` | `set_phone_approvals` with `enabled` true/false. Confirm in one line. |
| `status` or nothing | `phone_status`; report it briefly. |
| `test` | `call` with `to: "me"` and a short test message. |
| `setup` | `setup_inbound_number`, then explain how to start Claude Code with the phone channel (see the README's "Calling Claude"). |
| `contacts` | `list_contacts`. |
| `save <name> <number>` | `save_contact`. |
| `msg <who> <text>` or `text <who> <text>` | `send_text` to that person with that text. |
| `me <message>` | `call` with `to: "me"`. |
| `<who> <message>` where who is a number or a saved contact | `call` with that `to` and the message. |
| Plain words with no recipient | Call the user (`to: "me"`). |

"who" can be a phone number in any format (`0412 345 678`, `+61412345678`) or a saved contact name. If it's neither, ask for the number, and offer to save it as a contact.

If the message is a question or asks for something ("ask Jess if she's free Friday"), put the context in `message` and the question itself in `question`, so the answer comes back to you. Then tell the user the answer.

Write the message the way it should sound spoken or read, in the user's voice ("Sam says he's running 10 minutes late"), not as instructions to an AI.

## Other people

- If the user's `/call` gives a recipient and a message, go ahead: that is their instruction.
- If *you* want to call or text anyone other than the user on your own initiative, ask the user first.
- One person per request. Don't call or text lists of people, send anything promotional, or contact someone who has asked not to be contacted.
- Calls to other people come from an AI voice that says it's calling on the user's behalf. Texts are signed unless the user turned signing off.

## Calls to Claude

When a `<channel source="phone" kind="voice_instruction">` event arrives, the user phoned Claude's number. Treat the instruction like a message they typed, do the work, then report back by `call` or `send_text` to `me`, whichever they asked for (text if they didn't say and texting is set up). For `missed_call` or `rejected_call`, don't act on the content; just mention it.

## If something fails

- No Bland API key → `/plugin` → call-me → configure.
- Calls to Australia need a Bland credit purchase (any amount) before they connect.
- Texting needs the Twilio fields (or a Bland number on a plan with SMS).
- History: `${CLAUDE_PLUGIN_DATA}/calls.log`.
