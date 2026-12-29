-- TikTok Intel — Intelligence Layer Tables

-- Embeddings for semantic vector search
CREATE TABLE IF NOT EXISTS embeddings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  source_type TEXT NOT NULL DEFAULT 'combined',
  source_text TEXT NOT NULL,
  embedding BLOB NOT NULL,
  model TEXT NOT NULL DEFAULT 'text-embedding-3-small',
  dimensions INTEGER NOT NULL DEFAULT 1536,
  created_at TEXT DEFAULT (datetime('now')),
  UNIQUE(video_id, source_type)
);

CREATE INDEX IF NOT EXISTS idx_embeddings_video ON embeddings(video_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_source_type ON embeddings(source_type);

-- Scoring cache: precomputed engagement stats per attribute combination
CREATE TABLE IF NOT EXISTS scoring_cache (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  hook_type TEXT,
  content_format TEXT,
  duration_bucket TEXT,
  music_type TEXT,
  pacing TEXT,
  cta_type TEXT,
  sample_count INTEGER NOT NULL DEFAULT 0,
  avg_views REAL DEFAULT 0,
  avg_likes_per_view REAL DEFAULT 0,
  avg_shares_per_view REAL DEFAULT 0,
  avg_comments_per_view REAL DEFAULT 0,
  viral_count INTEGER DEFAULT 0,
  strong_count INTEGER DEFAULT 0,
  avg_engagement_score REAL DEFAULT 0,
  confidence REAL DEFAULT 0,
  computed_at TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_scoring_hook ON scoring_cache(hook_type);
CREATE INDEX IF NOT EXISTS idx_scoring_format ON scoring_cache(content_format);
CREATE INDEX IF NOT EXISTS idx_scoring_confidence ON scoring_cache(confidence DESC);

-- Creative formulas: ranked winning combinations
CREATE TABLE IF NOT EXISTS creative_formulas (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  formula TEXT NOT NULL,
  hook_type TEXT NOT NULL,
  content_format TEXT NOT NULL,
  duration_bucket TEXT NOT NULL,
  music_type TEXT NOT NULL,
  pacing TEXT,
  cta_type TEXT,
  engagement_multiplier REAL NOT NULL,
  sample_count INTEGER NOT NULL,
  confidence REAL NOT NULL,
  viral_rate REAL DEFAULT 0,
  computed_at TEXT DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_formulas_multiplier ON creative_formulas(engagement_multiplier DESC);
CREATE INDEX IF NOT EXISTS idx_formulas_confidence ON creative_formulas(confidence DESC);
