"""Module 2: Script Writer - Generate cinematic YouTube scripts."""
from utils.deepinfra_client import DeepInfraClient
from typing import Dict, Any


class ScriptWriter:
    """Generate cinematic narration scripts using DeepSeek-V3.1."""
    
    def __init__(self, client: DeepInfraClient):
        """Initialize script writer."""
        self.client = client
        self.model = "deepseek-ai/DeepSeek-V3.1"
    
    def write_script(
        self,
        topic: str,
        tone: str,
        theme: str,
        duration_minutes: int = 2
    ) -> str:
        """Generate a YouTube script for the given topic."""
        system_prompt = """You are a professional cinematic scriptwriter specializing in YouTube narration.

Your scripts are:
- Poetic and emotionally resonant
- Structured with a clear beginning, middle, and end
- Written in second person ("you") to engage viewers
- Rich with vivid imagery and metaphors
- Designed to be read aloud with natural pauses
- Free of filler words and awkward phrasing

Write scripts that captivate, inspire, and leave viewers thinking."""

        user_prompt = f"""Write a {duration_minutes}-minute YouTube script titled "{topic}".

Theme: {theme}
Tone: {tone}

Structure:
1. Hook (first 10 seconds) - Grab attention immediately
2. Introduction - Set the scene and context
3. Main Content - Explore the topic with depth and emotion
4. Climax - Build to a powerful realization or insight
5. Conclusion - Leave viewers with something meaningful

Requirements:
- Approximately {duration_minutes * 150} words (150 words per minute)
- Use vivid, sensory language
- Create emotional resonance
- Include natural pauses for emphasis
- End with a thought-provoking statement

Write the script now:"""

        script = self.client.generate_text(
            model=self.model,
            prompt=user_prompt,
            system_prompt=system_prompt,
            temperature=0.7,
            max_tokens=2000
        )
        
        return script.strip()


def write_script_for_channel(
    client: DeepInfraClient,
    topic: str,
    channel_config: Dict[str, Any]
) -> str:
    """Generate a script for a specific channel and topic."""
    writer = ScriptWriter(client)
    
    script = writer.write_script(
        topic=topic,
        tone=channel_config['tone'],
        theme=channel_config['theme'],
        duration_minutes=2
    )
    
    word_count = len(script.split())
    print(f"[Script Writer] Generated script for '{topic}'")
    print(f"[Script Writer] Word count: {word_count} words")
    
    return script
