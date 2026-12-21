"""Module 7: Database - SQLite database for upload tracking and metrics."""
import sqlite3
from typing import Dict, Any, List, Optional
from datetime import datetime
import os


class Database:
    """SQLite database for tracking video uploads and channel metrics."""
    
    def __init__(self, db_path: str = "uploads.db"):
        """Initialize database connection."""
        self.db_path = db_path
        self.init_database()
    
    def get_connection(self) -> sqlite3.Connection:
        """Get database connection."""
        return sqlite3.connect(self.db_path)
    
    def init_database(self):
        """Initialize database tables."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # Create uploads table
        cursor.execute("""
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
            )
        """)
        
        # Create channel_stats table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS channel_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_name TEXT UNIQUE NOT NULL,
                total_uploads INTEGER DEFAULT 0,
                total_views INTEGER DEFAULT 0,
                total_likes INTEGER DEFAULT 0,
                last_upload DATETIME,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        conn.commit()
        conn.close()
        
        print(f"[Database] Initialized database at {self.db_path}")
    
    def log_upload(
        self,
        channel_name: str,
        title: str,
        video_path: str,
        metadata_path: str,
        video_id: Optional[str] = None
    ) -> int:
        """Log a video upload to the database."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        # Generate simulated video ID if not provided
        if not video_id:
            video_id = f"SIM_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        
        # Insert upload record
        cursor.execute("""
            INSERT INTO uploads (channel_name, title, video_id, video_path, metadata_path)
            VALUES (?, ?, ?, ?, ?)
        """, (channel_name, title, video_id, video_path, metadata_path))
        
        upload_id = cursor.lastrowid
        
        # Update channel stats
        cursor.execute("""
            INSERT INTO channel_stats (channel_name, total_uploads, last_upload)
            VALUES (?, 1, CURRENT_TIMESTAMP)
            ON CONFLICT(channel_name) DO UPDATE SET
                total_uploads = total_uploads + 1,
                last_upload = CURRENT_TIMESTAMP
        """, (channel_name,))
        
        conn.commit()
        conn.close()
        
        print(f"[Database] Logged upload: {title} (ID: {video_id})")
        return upload_id
    
    def get_all_uploads(self, limit: int = 50) -> List[tuple]:
        """Get all uploads from database."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT id, channel_name, title, video_id, timestamp
            FROM uploads
            ORDER BY timestamp DESC
            LIMIT ?
        """, (limit,))
        
        uploads = cursor.fetchall()
        conn.close()
        
        return uploads
    
    def get_channel_uploads(self, channel_name: str, limit: int = 20) -> List[tuple]:
        """Get uploads for a specific channel."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT id, title, video_id, timestamp, status
            FROM uploads
            WHERE channel_name = ?
            ORDER BY timestamp DESC
            LIMIT ?
        """, (channel_name, limit))
        
        uploads = cursor.fetchall()
        conn.close()
        
        return uploads
    
    def get_channel_stats(self, channel_name: str) -> Optional[Dict[str, Any]]:
        """Get statistics for a specific channel."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT total_uploads, total_views, total_likes, last_upload
            FROM channel_stats
            WHERE channel_name = ?
        """, (channel_name,))
        
        result = cursor.fetchone()
        conn.close()
        
        if result:
            return {
                'total_uploads': result[0],
                'total_views': result[1],
                'total_likes': result[2],
                'last_upload': result[3]
            }
        
        return None
    
    def get_all_channel_stats(self) -> List[Dict[str, Any]]:
        """Get statistics for all channels."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        cursor.execute("""
            SELECT channel_name, total_uploads, total_views, total_likes, last_upload
            FROM channel_stats
            ORDER BY total_uploads DESC
        """)
        
        results = cursor.fetchall()
        conn.close()
        
        stats = []
        for row in results:
            stats.append({
                'channel_name': row[0],
                'total_uploads': row[1],
                'total_views': row[2],
                'total_likes': row[3],
                'last_upload': row[4]
            })
        
        return stats
    
    def update_video_metrics(
        self,
        video_id: str,
        views: Optional[int] = None,
        likes: Optional[int] = None
    ):
        """Update metrics for a video (for future YouTube API integration)."""
        conn = self.get_connection()
        cursor = conn.cursor()
        
        updates = []
        params = []
        
        if views is not None:
            updates.append("views = ?")
            params.append(views)
        
        if likes is not None:
            updates.append("likes = ?")
            params.append(likes)
        
        if updates:
            params.append(video_id)
            query = f"UPDATE uploads SET {', '.join(updates)} WHERE video_id = ?"
            cursor.execute(query, params)
            conn.commit()
        
        conn.close()
