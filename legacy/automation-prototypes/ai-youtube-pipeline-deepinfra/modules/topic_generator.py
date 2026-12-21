"""Module 1: Topic Generator - Generate viral YouTube video ideas."""
from utils.deepinfra_client import DeepInfraClient
from typing import List, Dict, Any
import random


class TopicGenerator:
    """Generate viral YouTube video topics using DeepSeek-V3.1."""
    
    def __init__(self, client: DeepInfraClient):
        """Initialize topic generator."""
        self.client = client
        self.model = "deepseek-ai/DeepSeek-V3.1"
    
    def generate_topics(
        self,
        theme: str,
        tone: str,
        count: int = 10
    ) -> List[str]:
        """Generate viral video topic ideas for a channel."""
        prompt = f"""Generate {count} viral YouTube video ideas about {theme}.

Requirements:
- Each title should be under 8 words
- Make them attention-grabbing and clickable
- Match a {tone} tone
- Focus on topics that resonate emotionally
- Return only the titles, one per line, numbered

Example format:
1. The Hidden Truth About Consciousness
2. Why Your Mind Creates Reality
3. Ancient Wisdom for Modern Life"""

        response = self.client.generate_text(
            model=self.model,
            prompt=prompt,
            temperature=0.8,
            max_tokens=500
        )
        
        # Parse the response to extract topics
        topics = []
        for line in response.strip().split('\n'):
            line = line.strip()
            if line and (line[0].isdigit() or line.startswith('-')):
                # Remove numbering and clean up
                topic = line.split('.', 1)[-1].strip()
                topic = topic.lstrip('- ').strip()
                if topic:
                    topics.append(topic)
        
        return topics[:count]
    
    def select_topic(self, topics: List[str]) -> str:
        """Select a random topic from the generated list."""
        return random.choice(topics) if topics else "Untitled Video"


def generate_topic_for_channel(
    client: DeepInfraClient,
    channel_config: Dict[str, Any]
) -> str:
    """Generate and select a topic for a specific channel."""
    generator = TopicGenerator(client)
    
    topics = generator.generate_topics(
        theme=channel_config['theme'],
        tone=channel_config['tone'],
        count=10
    )
    
    selected_topic = generator.select_topic(topics)
    
    print(f"[Topic Generator] Generated {len(topics)} topics for {channel_config['name']}")
    print(f"[Topic Generator] Selected: {selected_topic}")
    
    return selected_topic
