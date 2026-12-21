"""Module 3: TTS Generator - Generate lifelike voiceovers using Kokoro-82M."""
from utils.deepinfra_client import DeepInfraClient
from typing import Dict, Any
import os


class TTSGenerator:
    """Generate text-to-speech audio using Kokoro-82M via DeepInfra."""
    
    def __init__(self, client: DeepInfraClient):
        """Initialize TTS generator."""
        self.client = client
        self.model = "hexgrad/Kokoro-82M"
    
    def generate_audio(
        self,
        text: str,
        voice: str = "af_bella",
        output_path: str = "output.mp3"
    ) -> str:
        """Generate audio from text and save to file."""
        print(f"[TTS Generator] Generating audio with voice: {voice}")
        
        # Generate speech
        audio_content = self.client.generate_speech(
            text=text,
            voice=voice,
            model=self.model,
            response_format="mp3"
        )
        
        # Save to file
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, 'wb') as f:
            f.write(audio_content)
        
        file_size_mb = len(audio_content) / (1024 * 1024)
        print(f"[TTS Generator] Audio saved to {output_path} ({file_size_mb:.2f} MB)")
        
        return output_path


def generate_voiceover_for_channel(
    client: DeepInfraClient,
    script: str,
    channel_config: Dict[str, Any],
    output_dir: str = "output/audio/"
) -> str:
    """Generate voiceover audio for a specific channel."""
    generator = TTSGenerator(client)
    
    # Create output filename
    channel_name = channel_config['name']
    output_path = os.path.join(output_dir, f"{channel_name}_voiceover.mp3")
    
    # Generate audio
    audio_path = generator.generate_audio(
        text=script,
        voice=channel_config['tts_voice'],
        output_path=output_path
    )
    
    return audio_path
