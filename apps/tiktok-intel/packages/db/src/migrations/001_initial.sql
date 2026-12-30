-- TikTok Intel — Initial Schema

CREATE TABLE IF NOT EXISTS videos (
  id TEXT PRIMARY KEY,
  author_id TEXT NOT NULL,
  author_username TEXT,
  author_nickname TEXT,
  author_followers INTEGER DEFAULT 0,
  author_verified INTEGER DEFAULT 0,
  description TEXT DEFAULT '',
  hashtags TEXT DEFAULT '[]',
  mentions TEXT DEFAULT '[]',
  music_id TEXT,
  music_title TEXT,
  music_author TEXT,
  music_is_original INTEGER DEFAULT 0,
  views INTEGER DEFAULT 0,
  likes INTEGER DEFAULT 0,
  shares INTEGER DEFAULT 0,
  comments INTEGER DEFAULT 0,
  duration_seconds REAL DEFAULT 0,
  created_at INTEGER DEFAULT 0,
  video_url TEXT DEFAULT '',
  thumbnail_url TEXT DEFAULT '',
  web_url TEXT DEFAULT '',
  scraped_at TEXT DEFAULT (datetime('now')),
  source TEXT DEFAULT 'manual',
  raw_json TEXT
);

CREATE TABLE IF NOT EXISTS analyses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  analysis_type TEXT NOT NULL,
  model TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  result TEXT NOT NULL,
  tokens_used INTEGER DEFAULT 0,
  cost_cents INTEGER DEFAULT 0,
  created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS creative_briefs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  niche TEXT NOT NULL,
  product TEXT DEFAULT '',
  source_video_ids TEXT DEFAULT '[]',
  brief TEXT NOT NULL,
  status TEXT DEFAULT 'draft',
  model TEXT DEFAULT '',
  prompt_version TEXT DEFAULT '',
  created_at TEXT DEFAULT (datetime('now'))
);

-- Indexes for common queries
CREATE INDEX IF NOT EXISTS idx_videos_author ON videos(author_username);
CREATE INDEX IF NOT EXISTS idx_videos_views ON videos(views DESC);
CREATE INDEX IF NOT EXISTS idx_videos_created ON videos(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_videos_scraped ON videos(scraped_at DESC);
CREATE INDEX IF NOT EXISTS idx_videos_source ON videos(source);
CREATE INDEX IF NOT EXISTS idx_analyses_video ON analyses(video_id);
CREATE INDEX IF NOT EXISTS idx_analyses_type ON analyses(analysis_type);
CREATE INDEX IF NOT EXISTS idx_briefs_niche ON creative_briefs(niche);
