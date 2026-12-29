"""Module 4: Visual Generator - Generate cinematic images and motion clips."""
from utils.deepinfra_client import DeepInfraClient
from typing import Dict, Any, List
import os
import time


class VisualGenerator:
    """Generate cinematic visuals using FLUX-1-dev and SeeDance-I2V."""
    
    def __init__(self, client: DeepInfraClient):
        """Initialize visual generator."""
        self.client = client
        self.image_model = "black-forest-labs/FLUX-1-dev"
        self.motion_model = "ByteDance/SeeDance-I2V"
    
    def generate_image(
        self,
        prompt: str,
        output_path: str,
        width: int = 1920,
        height: int = 1080
    ) -> str:
        """Generate a single cinematic image."""
        print(f"[Visual Generator] Generating image: {prompt[:50]}...")
        
        # Generate image
        image_content = self.client.generate_image(
            prompt=prompt,
            model=self.image_model,
            width=width,
            height=height
        )
        
        # Save to file
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        with open(output_path, 'wb') as f:
            f.write(image_content)
        
        print(f"[Visual Generator] Image saved to {output_path}")
        return output_path
    
    def generate_motion(
        self,
        image_path: str,
        prompt: str,
        output_path: str
    ) -> str:
        """Generate motion video from image using SeeDance-I2V."""
        print(f"[Visual Generator] Generating motion from {image_path}...")
        
        try:
            # Generate motion video
            video_content = self.client.generate_motion(
                image_path=image_path,
                prompt=prompt,
                model=self.motion_model
            )
            
            # Save to file
            os.makedirs(os.path.dirname(output_path), exist_ok=True)
            with open(output_path, 'wb') as f:
                f.write(video_content)
            
            print(f"[Visual Generator] Motion video saved to {output_path}")
            return output_path
        except Exception as e:
            print(f"[Visual Generator] Motion generation failed: {e}")
            print(f"[Visual Generator] Falling back to static image")
            return image_path
    
    def generate_visuals_for_video(
        self,
        topic: str,
        tone: str,
        visual_mode: str,
        output_dir: str,
        count: int = 5
    ) -> List[str]:
        """Generate multiple visuals for a video."""
        visual_paths = []
        
        # Create cinematic prompts
        base_prompt = f"Cinematic 4K visual of {topic}, {tone} atmosphere, professional color grading, dramatic lighting"
        
        for i in range(count):
            # Add variation to each prompt
            variations = [
                "wide establishing shot",
                "close-up detail shot",
                "atmospheric medium shot",
                "dramatic angle",
                "ethereal composition"
            ]
            
            prompt = f"{base_prompt}, {variations[i % len(variations)]}"
            
            # Generate image
            image_path = os.path.join(output_dir, f"visual_{i+1}.png")
            self.generate_image(prompt, image_path)
            
            # Generate motion if requested
            if visual_mode == "motion":
                motion_path = os.path.join(output_dir, f"visual_{i+1}.mp4")
                motion_result = self.generate_motion(image_path, prompt, motion_path)
                visual_paths.append(motion_result)
            else:
                visual_paths.append(image_path)
            
            # Rate limiting
            time.sleep(1)
        
        return visual_paths


def generate_visuals_for_channel(
    client: DeepInfraClient,
    topic: str,
    channel_config: Dict[str, Any],
    output_dir: str = "output/visuals/"
) -> List[str]:
    """Generate visuals for a specific channel."""
    generator = VisualGenerator(client)
    
    # Create channel-specific output directory
    channel_output_dir = os.path.join(output_dir, channel_config['name'])
    os.makedirs(channel_output_dir, exist_ok=True)
    
    # Generate visuals
    visual_paths = generator.generate_visuals_for_video(
        topic=topic,
        tone=channel_config['tone'],
        visual_mode=channel_config['visual_mode'],
        output_dir=channel_output_dir,
        count=5
    )
    
    print(f"[Visual Generator] Generated {len(visual_paths)} visuals for {channel_config['name']}")
    
    return visual_paths
