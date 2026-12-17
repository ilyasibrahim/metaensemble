"""An agent's own transcript, for tests that replay a subagent's stop.

The runtime names the agent's transcript with every SubagentStop (observed on
Claude Code 2.1.334 and 2.1.337), and a stop is confirmed as a Run's end only
on what that transcript shows. A test that replays an ordinary stop therefore
sends one that ends where the agent stopped, as the runtime does. A test about
a stop with no readable transcript says so itself.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

# What the one message in an ended transcript used. Small and fixed, so a test
# that reads token figures can name them.
USAGE = {"input_tokens": 10, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def ended_transcript(folder: Path, agent_id: str, said: str | None = "Done.", *,
                     stopped: datetime | None = None) -> Path:
    """Write a transcript whose one message closes the agent's turn, and return its path.

    The message is stamped just before `stopped` (now, when not given): the
    runtime writes an agent's last message before it reports the stop.
    """
    when = (stopped or datetime.now(timezone.utc)) - timedelta(milliseconds=40)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"agent-{agent_id}.jsonl"
    record = {
        "type": "assistant", "version": "2.1.337", "timestamp": when.isoformat().replace("+00:00", "Z"),
        "message": {"role": "assistant", "id": f"msg-{agent_id}-{when.timestamp():.6f}",
                    "model": "claude-haiku-5-5", "stop_reason": "end_turn", "usage": USAGE,
                    "content": [{"type": "text", "text": said or ""}]},
    }
    path.write_text(json.dumps(record) + "\n")
    return path
