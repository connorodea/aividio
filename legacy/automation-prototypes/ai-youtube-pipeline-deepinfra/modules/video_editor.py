"""Module 5: Video Editor - Compose final videos with MoviePy."""
from moviepy.editor import (
    VideoFileClip, ImageClip, AudioFileClip, CompositeVideoClip,
    concatenate_videoclips, ColorClip
)
from moviepy.video.fx import fadein, fadeout
from typing import List, Dict, Any, Optional
import os
import random
from pydub import AudioSegment


class VideoEditor:
    """Compose final videos with transitions, overlays, and music."""
    
    def __init__(self):
        """Initialize video editor."""
        self.default_fps = 30
        self.default_resolution = (1920, 1080)
    
    def create_clip_from_visual(
        self,
        visual_path: str,
        duration: float,
        fps: int = 30
    ) -> VideoFileClip:
        """Create a video clip from an image or video file."""
        if visual_path.endswith(('.mp4', '.mov', '.avi')):
            # It's already a video
            clip = VideoFileClip(visual_path)
            if clip.duration < duration:
                # Loop if too short
                clip = clip.loop(duration=duration)
            else:
                clip = clip.subclip(0, duration)
        else:
            # It's an image, create a clip with duration
            clip = ImageClip(visual_path, duration=duration)
        
        # Ensure correct resolution
        clip = clip.resize(self.default_resolution)
        clip = clip.set_fps(fps)
        
        return clip
    
    def add_transitions(
        self,
        clips: List[VideoFileClip],
        transition_duration: float = 0.5
    ) -> List[VideoFileClip]:
        """Add fade transitions between clips."""
        processed_clips = []
        
        for i, clip in enumerate(clips):
            # Add fade in to first clip
            if i == 0:
                clip = fadein(clip, transition_duration)
            
            # Add fade out to last clip
            if i == len(clips) - 1:
                clip = fadeout(clip, transition_duration)
            
            # Add crossfade between clips
            if i > 0:
                clip = fadein(clip, transition_duration)
            if i < len(clips) - 1:
                clip = fadeout(clip, transition_duration)
            
            processed_clips.append(clip)
        
        return processed_clips
    
    def add_overlay(
        self,
        video: VideoFileClip,
        overlay_folder: str
    ) -> VideoFileClip:
        """Add overlay effects to video."""
        if not os.path.exists(overlay_folder):
            return video
        
        # Find overlay files
        overlay_files = [
            f for f in os.listdir(overlay_folder)
            if f.endswith(('.png', '.jpg'))
        ]
        
        if not overlay_files:
            return video
        
        # Select random overlay
        overlay_path = os.path.join(overlay_folder, random.choice(overlay_files))
        
        try:
            overlay = ImageClip(overlay_path, duration=video.duration)
            overlay = overlay.resize(self.default_resolution)
            overlay = overlay.set_opacity(0.3)  # Semi-transparent
            
            # Composite overlay on top of video
            video = CompositeVideoClip([video, overlay])
        except Exception as e:
            print(f"[Video Editor] Failed to add overlay: {e}")
        
        return video
    
    def get_background_music(
        self,
        music_folder: str,
        video_duration: float
    ) -> Optional[AudioFileClip]:
        """Get background music for the video."""
        if not os.path.exists(music_folder):
            print(f"[Video Editor] Music folder not found: {music_folder}")
            return None
        
        # Find music files
        music_files = [
            f for f in os.listdir(music_folder)
            if f.endswith(('.mp3', '.wav', '.m4a'))
        ]
        
        if not music_files:
            print(f"[Video Editor] No music files found in {music_folder}")
            return None
        
        # Select random music
        music_path = os.path.join(music_folder, random.choice(music_files))
        
        try:
            music = AudioFileClip(music_path)
            
            # Loop or trim to match video duration
            if music.duration < video_duration:
                # Loop the music
                loops_needed = int(video_duration / music.duration) + 1
                music = concatenate_videoclips([music] * loops_needed)
            
            music = music.subclip(0, video_duration)
            
            # Lower volume for background music
            music = music.volumex(0.2)
            
            return music
        except Exception as e:
            print(f"[Video Editor] Failed to load music: {e}")
            return None
    
    def compose_video(
        self,
        visual_paths: List[str],
        audio_path: str,
        output_path: str,
        channel_config: Dict[str, Any]
    ) -> str:
        """Compose final video from visuals and audio."""
        print(f"[Video Editor] Composing video with {len(visual_paths)} visuals")
        
        # Load voiceover audio to get duration
        voiceover = AudioFileClip(audio_path)
        total_duration = voiceover.duration
        
        # Calculate duration per visual
        duration_per_visual = total_duration / len(visual_paths)
        
        # Create clips from visuals
        clips = []
        for visual_path in visual_paths:
            clip = self.create_clip_from_visual(
                visual_path,
                duration_per_visual,
                fps=self.default_fps
            )
            clips.append(clip)
        
        # Add transitions
        clips = self.add_transitions(clips, transition_duration=0.5)
        
        # Concatenate all clips
        video = concatenate_videoclips(clips, method="compose")
        
        # Add overlay if configured
        if 'overlay_folder' in channel_config:
            video = self.add_overlay(video, channel_config['overlay_folder'])
        
        # Add voiceover audio
        video = video.set_audio(voiceover)
        
        # Add background music if configured
        if 'music_folder' in channel_config:
            music = self.get_background_music(
                channel_config['music_folder'],
                total_duration
            )
            if music:
                # Mix voiceover and music
                from moviepy.audio.AudioClip import CompositeAudioClip
                final_audio = CompositeAudioClip([voiceover, music])
                video = video.set_audio(final_audio)
        
        # Export video
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        
        print(f"[Video Editor] Rendering video to {output_path}...")
        video.write_videofile(
            output_path,
            fps=self.default_fps,
            codec='libx264',
            audio_codec='aac',
            temp_audiofile='temp-audio.m4a',
            remove_temp=True,
            preset='medium'
        )
        
        # Clean up
        video.close()
        voiceover.close()
        if music:
            music.close()
        
        print(f"[Video Editor] Video saved to {output_path}")
        return output_path


def edit_video_for_channel(
    visual_paths: List[str],
    audio_path: str,
    channel_config: Dict[str, Any],
    output_dir: str = "output/videos/"
) -> str:
    """Edit and compose video for a specific channel."""
    editor = VideoEditor()
    
    # Create output filename
    channel_name = channel_config['name']
    output_path = os.path.join(output_dir, f"{channel_name}_video.mp4")
    
    # Compose video
    video_path = editor.compose_video(
        visual_paths=visual_paths,
        audio_path=audio_path,
        output_path=output_path,
        channel_config=channel_config
    )
    
    return video_path
