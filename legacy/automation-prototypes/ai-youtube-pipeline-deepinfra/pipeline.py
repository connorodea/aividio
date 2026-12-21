"""Main pipeline orchestrator - runs the complete video generation workflow."""
from utils.config_loader import load_config, get_channel_config
from utils.deepinfra_client import DeepInfraClient
from modules.topic_generator import generate_topic_for_channel
from modules.script_writer import write_script_for_channel
from modules.tts_generator import generate_voiceover_for_channel
from modules.visual_generator import generate_visuals_for_channel
from modules.video_editor import edit_video_for_channel
from modules.metadata_generator import generate_metadata_for_channel
from modules.uploader import upload_video_for_channel
from modules.database import Database
from typing import Dict, Any
import os


class VideoPipeline:
    """Complete video generation pipeline."""
    
    def __init__(self, config_path: str = "config.yaml"):
        """Initialize pipeline with configuration."""
        self.config = load_config(config_path)
        self.client = DeepInfraClient(self.config['deepinfra_api_key'])
        self.database = Database(self.config['database']['path'])
    
    def run_for_channel(self, channel_name: str) -> Dict[str, Any]:
        """Run complete pipeline for a specific channel."""
        print(f"\n{'='*60}")
        print(f"Starting pipeline for channel: {channel_name}")
        print(f"{'='*60}\n")
        
        # Get channel configuration
        channel_config = get_channel_config(self.config, channel_name)
        
        try:
            # Step 1: Generate Topic
            print("\n[Step 1/7] Generating topic...")
            topic = generate_topic_for_channel(self.client, channel_config)
            
            # Step 2: Write Script
            print("\n[Step 2/7] Writing script...")
            script = write_script_for_channel(self.client, topic, channel_config)
            
            # Step 3: Generate Voiceover
            print("\n[Step 3/7] Generating voiceover...")
            audio_path = generate_voiceover_for_channel(
                self.client,
                script,
                channel_config,
                self.config['output']['audio']
            )
            
            # Step 4: Generate Visuals
            print("\n[Step 4/7] Generating visuals...")
            visual_paths = generate_visuals_for_channel(
                self.client,
                topic,
                channel_config,
                self.config['output']['visuals']
            )
            
            # Step 5: Edit Video
            print("\n[Step 5/7] Editing video...")
            video_path = edit_video_for_channel(
                visual_paths,
                audio_path,
                channel_config,
                self.config['output']['videos']
            )
            
            # Step 6: Generate Metadata
            print("\n[Step 6/7] Generating metadata...")
            metadata = generate_metadata_for_channel(
                self.client,
                topic,
                script,
                channel_config,
                self.config['output']['metadata']
            )
            
            metadata_path = os.path.join(
                self.config['output']['metadata'],
                f"{channel_name}_metadata.json"
            )
            
            # Step 7: Upload and Log
            print("\n[Step 7/7] Uploading and logging...")
            video_id = upload_video_for_channel(
                video_path,
                metadata,
                metadata_path,
                channel_config,
                self.database
            )
            
            print(f"\n{'='*60}")
            print(f"Pipeline completed successfully for {channel_name}!")
            print(f"Video ID: {video_id}")
            print(f"{'='*60}\n")
            
            return {
                'success': True,
                'channel': channel_name,
                'topic': topic,
                'video_id': video_id,
                'video_path': video_path,
                'metadata': metadata
            }
        
        except Exception as e:
            print(f"\n[ERROR] Pipeline failed for {channel_name}: {e}")
            import traceback
            traceback.print_exc()
            
            return {
                'success': False,
                'channel': channel_name,
                'error': str(e)
            }
    
    def run_all_channels(self) -> Dict[str, Any]:
        """Run pipeline for all configured channels."""
        results = {}
        
        for channel in self.config['channels']:
            channel_name = channel['name']
            result = self.run_for_channel(channel_name)
            results[channel_name] = result
        
        return results
