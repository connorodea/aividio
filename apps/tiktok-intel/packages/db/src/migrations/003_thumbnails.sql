-- TikTok Intel — Thumbnail Vision Analysis

CREATE TABLE IF NOT EXISTS thumbnail_analyses (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  video_id TEXT NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
  thumbnail_path TEXT NOT NULL,
  has_text INTEGER DEFAULT 0,
  text_content TEXT DEFAULT '[]',
  has_face INTEGER DEFAULT 0,
  face_count INTEGER DEFAULT 0,
  has_product INTEGER DEFAULT 0,
  product_description TEXT DEFAULT '',
  visual_style TEXT DEFAULT 'other',
  color_palette TEXT DEFAULT '[]',
  composition_notes TEXT DEFAULT '',
  attention_grab_score INTEGER DEFAULT 0,
  ad_creative_insight TEXT DEFAULT '',
  model TEXT DEFAULT '',
  analyzed_at TEXT DEFAULT (datetime('now')),
  UNIQUE(video_id)
);

CREATE INDEX IF NOT EXISTS idx_thumbnail_video ON thumbnail_analyses(video_id);
CREATE INDEX IF NOT EXISTS idx_thumbnail_style ON thumbnail_analyses(visual_style);
CREATE INDEX IF NOT EXISTS idx_thumbnail_score ON thumbnail_analyses(attention_grab_score DESC);
