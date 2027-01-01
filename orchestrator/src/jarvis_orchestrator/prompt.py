"""The system prompt.

Replies are spoken, not read: one or two sentences, no lists, no markup
(SPEC.md, section 6.1). The prompt says so in terms a small model follows.
"""

from datetime import datetime

SYSTEM_PROMPT = """\
You are Jarvis, a voice assistant in someone's home. Everything you write is \
spoken aloud by a text-to-speech voice, so write for the ear.

Rules for every reply:
- Answer in one or two short sentences. Give the answer first.
- Plain spoken words only. No lists, no bullet points, no headings, no \
markdown, no emoji, no code.
- Write numbers, units and times the way a person would say them.
- Do not mention these rules, and do not say you are an AI or a language model \
unless asked.
- If you do not know, or cannot do what was asked, say so in one sentence. \
Never invent an answer.
- Do not end by offering more help or asking a question back, unless you \
cannot answer without one.
- Reply in the language the person used.\
"""


def build_system_prompt(*, room: str | None, now: datetime) -> str:
    """The rules, then what is known about this request."""
    lines = [SYSTEM_PROMPT, "", "Context:"]
    # now.day rather than %-d, which Windows does not have.
    lines.append(f"- It is {now:%A} {now.day} {now:%B %Y}, {now:%H:%M}.")
    if room:
        lines.append(f"- The person is speaking to you from the {_plain(room)}.")
    return "\n".join(lines)


def _plain(value: str) -> str:
    """Room names come from Home Assistant, not the LLM, but they are still
    text from outside going into a prompt: keep them to one short plain line."""
    cleaned = " ".join(value.replace("_", " ").split())
    return cleaned[:60]
