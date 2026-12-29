"""APScheduler for automated multi-channel video generation."""
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from pipeline import VideoPipeline
from utils.config_loader import load_config
from datetime import datetime


class PipelineScheduler:
    """Scheduler for automated video generation across channels."""
    
    def __init__(self, config_path: str = "config.yaml"):
        """Initialize scheduler."""
        self.config = load_config(config_path)
        self.pipeline = VideoPipeline(config_path)
        self.scheduler = BackgroundScheduler()
    
    def schedule_channel(self, channel_name: str, interval_minutes: int):
        """Schedule a channel to run at specified interval."""
        job_id = f"channel_{channel_name}"
        
        # Remove existing job if present
        if self.scheduler.get_job(job_id):
            self.scheduler.remove_job(job_id)
        
        # Add new job
        self.scheduler.add_job(
            func=lambda: self.pipeline.run_for_channel(channel_name),
            trigger=IntervalTrigger(minutes=interval_minutes),
            id=job_id,
            name=f"Generate video for {channel_name}",
            replace_existing=True
        )
        
        print(f"[Scheduler] Scheduled {channel_name} to run every {interval_minutes} minutes")
    
    def schedule_all_channels(self):
        """Schedule all channels based on configuration."""
        interval_minutes = self.config.get('schedule_interval_minutes', 720)
        
        for channel in self.config['channels']:
            channel_name = channel['name']
            # Use channel-specific interval if provided, otherwise use global
            channel_interval = channel.get('interval_minutes', interval_minutes)
            self.schedule_channel(channel_name, channel_interval)
    
    def start(self):
        """Start the scheduler."""
        if not self.scheduler.running:
            self.scheduler.start()
            print("[Scheduler] Started successfully")
    
    def stop(self):
        """Stop the scheduler."""
        if self.scheduler.running:
            self.scheduler.shutdown()
            print("[Scheduler] Stopped")
    
    def get_jobs(self):
        """Get all scheduled jobs."""
        return self.scheduler.get_jobs()
