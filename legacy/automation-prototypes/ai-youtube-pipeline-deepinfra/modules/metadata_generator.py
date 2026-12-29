"""Module 6: Metadata Generator - Generate SEO-optimized metadata."""
from utils.deepinfra_client import DeepInfraClient
from typing import Dict, Any
import json
import os


class MetadataGenerator:
    """Generate SEO-optimized titles, descriptions, and tags."""
    
    def __init__(self, client: DeepInfraClient):
        """Initialize metadata generator."""
        self.client = client
        self.model = "deepseek-ai/DeepSeek-V3.1"
    
    def generate_metadata(
        self,
        topic: str,
        script: str,
        theme: str
    ) -> Dict[str, Any]:
        """Generate complete metadata for a video."""
        prompt = f"""Generate SEO-optimized YouTube metadata for a video.

Video Topic: {topic}
Theme: {theme}

Generate the following:

1. TITLE (60 characters max, clickable and SEO-friendly)
2. DESCRIPTION (200 words, engaging and keyword-rich)
3. TAGS (15 relevant tags for YouTube SEO)

Format your response as JSON:
{{
  "title": "Your SEO Title Here",
  "description": "Your 200-word description here...",
  "tags": ["tag1", "tag2", "tag3", ...]
}}

Requirements:
- Title should be attention-grabbing and include main keywords
- Description should hook viewers in first 2 lines, then provide context
- Tags should include broad and specific keywords related to {theme}
- Use natural language, avoid keyword stuffing

Generate the metadata now:"""

        response = self.client.generate_text(
            model=self.model,
            prompt=prompt,
            temperature=0.7,
            max_tokens=1000
        )
        
        # Parse JSON response
        try:
            # Extract JSON from response (handle markdown code blocks)
            response_clean = response.strip()
            if '```json' in response_clean:
                response_clean = response_clean.split('```json')[1].split('```')[0]
            elif '```' in response_clean:
                response_clean = response_clean.split('```')[1].split('```')[0]
            
            metadata = json.loads(response_clean.strip())
            
            # Validate required fields
            required_fields = ['title', 'description', 'tags']
            for field in required_fields:
                if field not in metadata:
                    raise ValueError(f"Missing required field: {field}")
            
            return metadata
        
        except (json.JSONDecodeError, ValueError) as e:
            print(f"[Metadata Generator] Failed to parse metadata: {e}")
            # Return fallback metadata
            return {
                "title": topic[:60],
                "description": f"Explore {topic}. {script[:150]}...",
                "tags": [
                    theme.split()[0] if theme else "video",
                    "youtube",
                    "content",
                    "viral",
                    "trending"
                ]
            }
    
    def save_metadata(
        self,
        metadata: Dict[str, Any],
        output_path: str
    ) -> str:
        """Save metadata to JSON file."""
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        
        with open(output_path, 'w') as f:
            json.dump(metadata, f, indent=2)
        
        print(f"[Metadata Generator] Metadata saved to {output_path}")
        return output_path


def generate_metadata_for_channel(
    client: DeepInfraClient,
    topic: str,
    script: str,
    channel_config: Dict[str, Any],
    output_dir: str = "output/metadata/"
) -> Dict[str, Any]:
    """Generate metadata for a specific channel."""
    generator = MetadataGenerator(client)
    
    # Generate metadata
    metadata = generator.generate_metadata(
        topic=topic,
        script=script,
        theme=channel_config['theme']
    )
    
    # Save to file
    channel_name = channel_config['name']
    output_path = os.path.join(output_dir, f"{channel_name}_metadata.json")
    generator.save_metadata(metadata, output_path)
    
    print(f"[Metadata Generator] Generated metadata for {channel_config['name']}")
    print(f"  Title: {metadata['title']}")
    print(f"  Tags: {len(metadata['tags'])} tags")
    
    return metadata
