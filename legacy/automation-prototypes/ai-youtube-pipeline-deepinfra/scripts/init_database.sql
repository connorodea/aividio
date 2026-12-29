-- Initialize database schema for AI YouTube Pipeline
-- This script creates the necessary tables for tracking uploads and channel statistics

-- Uploads table: tracks all video uploads
CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_name TEXT NOT NULL,
    title TEXT NOT NULL,
    video_id TEXT,
    video_path TEXT,
    metadata_path TEXT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    status TEXT DEFAULT 'completed',
    views INTEGER DEFAULT 0,
    likes INTEGER DEFAULT 0
);

-- Channel statistics table: aggregated metrics per channel
CREATE TABLE IF NOT EXISTS channel_stats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_name TEXT UNIQUE NOT NULL,
    total_uploads INTEGER DEFAULT 0,
    total_views INTEGER DEFAULT 0,
    total_likes INTEGER DEFAULT 0,
    last_upload DATETIME,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- Create indexes for better query performance
CREATE INDEX IF NOT EXISTS idx_uploads_channel ON uploads(channel_name);
CREATE INDEX IF NOT EXISTS idx_uploads_timestamp ON uploads(timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_channel_stats_name ON channel_stats(channel_name);
