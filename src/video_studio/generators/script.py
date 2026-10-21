"""Script generation from topic via LLM."""

import anthropic
import json


def generate_script(topic: str) -> dict:
    """Generate a video script from a topic using Claude.

    Returns:
        {
            "title": str,
            "scenes": [{"duration_sec": int, "text": str, "notes": str}, ...],
            "voiceover": str (full narration),
            "key_phrases": [str, ...]
        }
    """
    client = anthropic.Anthropic()

    prompt = f"""
    Create a concise, engaging short-form video script for this topic:

    Topic: {topic}

    Return ONLY valid JSON (no markdown, no explanation) with this structure:
    {{
        "title": "Video title (2-4 words)",
        "scenes": [
            {{
                "duration_sec": 5-10,
                "text": "Scene description/visual direction",
                "notes": "Optional production notes"
            }}
        ],
        "voiceover": "Full narration script for the video (60-120 words)",
        "key_phrases": ["phrase1", "phrase2", ...]
    }}

    Guidelines:
    - Total video duration: 60-180 seconds
    - 3-5 scenes max
    - Voiceover should be natural, conversational, engaging
    - Key phrases are used for stock footage search
    """

    message = client.messages.create(
        model="claude-opus-4-1-20250805",
        max_tokens=1024,
        messages=[
            {"role": "user", "content": prompt}
        ]
    )

    response_text = message.content[0].text
    script = json.loads(response_text)

    return script
