"""DeepInfra API client wrapper using OpenAI-compatible endpoints."""
from openai import OpenAI
from typing import Dict, Any, Optional
import requests


class DeepInfraClient:
    """Client for interacting with DeepInfra's OpenAI-compatible APIs."""
    
    def __init__(self, api_key: str):
        """Initialize DeepInfra client."""
        self.api_key = api_key
        self.base_url = "https://api.deepinfra.com/v1/openai"
        self.client = OpenAI(
            api_key=api_key,
            base_url=self.base_url
        )
    
    def generate_text(
        self,
        model: str,
        prompt: str,
        system_prompt: Optional[str] = None,
        max_tokens: int = 2000,
        temperature: float = 0.7
    ) -> str:
        """Generate text using DeepSeek-V3.1 or other text models."""
        messages = []
        
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        
        messages.append({"role": "user", "content": prompt})
        
        response = self.client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature
        )
        
        return response.choices[0].message.content
    
    def generate_speech(
        self,
        text: str,
        voice: str = "af_bella",
        model: str = "hexgrad/Kokoro-82M",
        response_format: str = "mp3"
    ) -> bytes:
        """Generate speech using Kokoro-82M TTS via DeepInfra Speech API."""
        response = self.client.audio.speech.create(
            model=model,
            voice=voice,
            input=text,
            response_format=response_format
        )
        
        return response.content
    
    def generate_image(
        self,
        prompt: str,
        model: str = "black-forest-labs/FLUX-1-dev",
        width: int = 1920,
        height: int = 1080
    ) -> bytes:
        """Generate image using FLUX-1-dev."""
        response = self.client.images.generate(
            model=model,
            prompt=prompt,
            size=f"{width}x{height}",
            n=1
        )
        
        # Download the image
        image_url = response.data[0].url
        image_response = requests.get(image_url)
        return image_response.content
    
    def generate_motion(
        self,
        image_path: str,
        prompt: str,
        model: str = "ByteDance/SeeDance-I2V"
    ) -> bytes:
        """Generate motion video using SeeDance-I2V (image-to-video)."""
        # Note: This uses a different endpoint format
        url = f"https://api.deepinfra.com/v1/inference/{model}"
        
        with open(image_path, 'rb') as f:
            image_data = f.read()
        
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        
        # SeeDance-I2V expects base64 encoded image
        import base64
        image_b64 = base64.b64encode(image_data).decode('utf-8')
        
        payload = {
            "image": image_b64,
            "prompt": prompt
        }
        
        response = requests.post(url, json=payload, headers=headers)
        response.raise_for_status()
        
        # The response contains the video data
        result = response.json()
        
        # Download the generated video
        if 'video_url' in result:
            video_response = requests.get(result['video_url'])
            return video_response.content
        
        return response.content
