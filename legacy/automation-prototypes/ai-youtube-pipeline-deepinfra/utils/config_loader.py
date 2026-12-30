"""Configuration loader for multi-channel YouTube automation system."""
import yaml
import os
from typing import Dict, List, Any


def load_config(config_path: str = "config.yaml") -> Dict[str, Any]:
    """Load configuration from YAML file."""
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"Configuration file not found: {config_path}")
    
    with open(config_path, 'r') as f:
        config = yaml.safe_load(f)
    
    # Validate required fields
    required_fields = ['deepinfra_api_key', 'channels']
    for field in required_fields:
        if field not in config:
            raise ValueError(f"Missing required configuration field: {field}")
    
    # Create output directories if they don't exist
    if 'output' in config:
        for output_type, path in config['output'].items():
            os.makedirs(path, exist_ok=True)
    
    # Create asset directories for each channel
    for channel in config['channels']:
        for folder_key in ['music_folder', 'overlay_folder', 'lut_folder']:
            if folder_key in channel:
                os.makedirs(channel[folder_key], exist_ok=True)
    
    return config


def get_channel_config(config: Dict[str, Any], channel_name: str) -> Dict[str, Any]:
    """Get configuration for a specific channel."""
    for channel in config['channels']:
        if channel['name'] == channel_name:
            return channel
    
    raise ValueError(f"Channel not found: {channel_name}")


def get_all_channel_names(config: Dict[str, Any]) -> List[str]:
    """Get list of all channel names."""
    return [channel['name'] for channel in config['channels']]
