# Call Me: phone and text from Claude Code

- **Approval calls:** when Claude Code needs permission, it rings your mobile. Say "yes" or "no". If you don't answer or it's unclear, the normal on-screen prompt shows.
- **Call or text anyone:** `/call jess ask if she's free Friday` or `/call msg 0412 345 678 running 10 minutes late`.
- **Call Claude:** ring Claude's number and say what you want done. Claude does it, then calls or texts you back.

## Setup

1. **Bland** (for calls). Sign up at app.bland.ai and copy an API key. **Buy credit (any amount)** on the billing page, because calls to Australia won't connect until you do.
2. **Twilio** (for texts, optional). At console.twilio.com, copy your Account SID and Auth Token. Then either buy an Australian number or use an alphanumeric sender ID (your name, e.g. `Sam`; recipients can't reply to it).
3. **Install** in Claude Code:
   ```
   /plugin marketplace add /path/to/call-me-marketplace
   /plugin install call-me@call-me-marketplace
   ```
4. **Configure** when prompted (or later with `/plugin` → call-me). Keys and the passphrase go to your system keychain. Settings left as `none` are skipped.
5. **Test:** `/call test`

Requires `python3`. No other dependencies.

## Commands

| You type | What happens |
|---|---|
| `/call test` | Claude rings you |
| `/call me the build is done` | Claude rings you with a message |
| `/call +61412345678 tell him I'm on my way` | AI voice rings that number with the message |
| `/call jess ask if she's free Friday` | Rings a saved contact, asks, and tells you the answer |
| `/call msg jess running 10 min late` | Texts her |
| `/call save jess 0412 345 678` | Saves a contact |
| `/call contacts` | Lists contacts |
| `/call on` / `/call off` | Approval calls on or off (turn off at your desk) |
| `/call status` | Shows your settings |
| `/call setup` | Sets up Claude's number for calling Claude |

The skill may show as `/call-me:call`.

On calls to other people, the AI voice says it's an AI assistant calling for you, never pretends to be you, and only relays messages. Texts to others end with "- sent for <your name> by their AI assistant" (you can turn this off). Only contact people who'd expect to hear from you. In Australia, unsolicited marketing calls and texts are regulated (Spam Act, Do Not Call Register).

## Calling Claude

1. **Get a number.** Buy one in the Bland dashboard (US numbers, about $15/month; ringing it from Australia is an international call). For an Australian number, buy it from Twilio and add it to Bland with "Bring Your Own Twilio".
2. Put it in **Claude's phone number**. Optionally set a **passphrase** (use words, e.g. "purple elephant") that you say at the start of each call. That protects against someone faking your caller ID.
3. Run `/call setup`.
4. **Start Claude Code with the phone channel.** Channels are a research preview, so they need a flag:
   ```
   claude --dangerously-load-development-channels plugin:call-me@call-me-marketplace
   ```
5. Ring the number: "Fix the failing login test and text me when it's done." About 10 seconds after you hang up, the instruction appears in your Claude Code session. Claude works on it, then calls or texts you back.

Only your number (plus any in **Other numbers allowed to call Claude**) gets through. Other callers show up as a "missed call", and Claude doesn't act on what they said. If Claude Code wasn't running with the flag, ask `/call` for recent voice messages to catch up.

## How it works

- `hooks/hooks.json`: a `PermissionRequest` hook that places the approval call and returns allow/deny. It allows up to about 4.5 minutes per approval.
- `scripts/callme.py mcp`: an MCP server (tools `call`, `send_text`, contacts, settings) that is also a channel. It polls Bland for calls to Claude's number and pushes them into the session.
- Only one outgoing call runs at a time. History (without keys) is in `~/.claude/plugins/data/call-me*/calls.log`.
- A "yes" on the phone can't override deny rules in your Claude Code settings.
