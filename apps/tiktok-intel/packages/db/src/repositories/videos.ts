import type Database from 'better-sqlite3';
import type { TikTokVideo } from '@tiktok-intel/shared';

export class VideoRepository {
  constructor(private db: Database.Database) {}

  /**
   * Insert or update a video. Uses REPLACE to handle duplicates.
   */
  upsert(video: TikTokVideo): void {
    const stmt = this.db.prepare(`
      INSERT OR REPLACE INTO videos (
        id, author_id, author_username, author_nickname, author_followers, author_verified,
        description, hashtags, mentions,
        music_id, music_title, music_author, music_is_original,
        views, likes, shares, comments, duration_seconds,
        created_at, video_url, thumbnail_url, web_url,
        scraped_at, source, raw_json
      ) VALUES (
        ?, ?, ?, ?, ?, ?,
        ?, ?, ?,
        ?, ?, ?, ?,
        ?, ?, ?, ?, ?,
        ?, ?, ?, ?,
        ?, ?, ?
      )
    `);

    stmt.run(
      video.id,
      video.author.id,
      video.author.username,
      video.author.nickname,
      video.author.followers,
      video.author.verified ? 1 : 0,
      video.description,
      JSON.stringify(video.hashtags),
      JSON.stringify(video.mentions),
      video.music.id,
      video.music.title,
      video.music.author,
      video.music.isOriginal ? 1 : 0,
      video.views,
      video.likes,
      video.shares,
      video.comments,
      video.durationSeconds,
      video.createdAt,
      video.videoUrl,
      video.thumbnailUrl,
      video.webUrl,
      video.scrapedAt,
      video.source,
      video.rawJson || null
    );
  }

  /**
   * Bulk insert videos in a transaction.
   */
  upsertMany(videos: TikTokVideo[]): number {
    const tx = this.db.transaction((vids: TikTokVideo[]) => {
      let count = 0;
      for (const v of vids) {
        this.upsert(v);
        count++;
      }
      return count;
    });
    return tx(videos);
  }

  /**
   * Get a video by ID.
   */
  getById(id: string): TikTokVideo | null {
    const row = this.db.prepare('SELECT * FROM videos WHERE id = ?').get(id) as any;
    return row ? this.rowToVideo(row) : null;
  }

  /**
   * Find videos by hashtag (partial match).
   */
  findByHashtag(hashtag: string, limit = 50): TikTokVideo[] {
    const rows = this.db
      .prepare('SELECT * FROM videos WHERE hashtags LIKE ? ORDER BY views DESC LIMIT ?')
      .all(`%"${hashtag}"%`, limit) as any[];
    return rows.map((r) => this.rowToVideo(r));
  }

  /**
   * Find videos by author username.
   */
  findByAuthor(username: string, limit = 50): TikTokVideo[] {
    const rows = this.db
      .prepare('SELECT * FROM videos WHERE author_username = ? ORDER BY views DESC LIMIT ?')
      .all(username, limit) as any[];
    return rows.map((r) => this.rowToVideo(r));
  }

  /**
   * Get top videos by metric.
   */
  getTop(
    sortBy: 'views' | 'likes' | 'shares' | 'comments' = 'views',
    limit = 50,
    minViews = 0
  ): TikTokVideo[] {
    const rows = this.db
      .prepare(
        `SELECT * FROM videos WHERE views >= ? ORDER BY ${sortBy} DESC LIMIT ?`
      )
      .all(minViews, limit) as any[];
    return rows.map((r) => this.rowToVideo(r));
  }

  /**
   * Get videos scraped since a given date.
   */
  getRecent(since: string, limit = 100): TikTokVideo[] {
    const rows = this.db
      .prepare('SELECT * FROM videos WHERE scraped_at >= ? ORDER BY scraped_at DESC LIMIT ?')
      .all(since, limit) as any[];
    return rows.map((r) => this.rowToVideo(r));
  }

  /**
   * Get video IDs that haven't been analyzed yet.
   */
  getUnanalyzed(analysisType: string, limit = 50): TikTokVideo[] {
    const rows = this.db
      .prepare(`
        SELECT v.* FROM videos v
        LEFT JOIN analyses a ON v.id = a.video_id AND a.analysis_type = ?
        WHERE a.id IS NULL
        ORDER BY v.views DESC
        LIMIT ?
      `)
      .all(analysisType, limit) as any[];
    return rows.map((r) => this.rowToVideo(r));
  }

  /**
   * Get database stats.
   */
  getStats(): {
    totalVideos: number;
    totalAnalyses: number;
    totalBriefs: number;
    topHashtags: Array<{ hashtag: string; count: number }>;
    sourceBreakdown: Array<{ source: string; count: number }>;
  } {
    const totalVideos = (this.db.prepare('SELECT COUNT(*) as c FROM videos').get() as any).c;
    const totalAnalyses = (this.db.prepare('SELECT COUNT(*) as c FROM analyses').get() as any).c;
    const totalBriefs = (this.db.prepare('SELECT COUNT(*) as c FROM creative_briefs').get() as any).c;

    // Source breakdown
    const sourceBreakdown = this.db
      .prepare('SELECT source, COUNT(*) as count FROM videos GROUP BY source ORDER BY count DESC')
      .all() as Array<{ source: string; count: number }>;

    // Top hashtags — extract from JSON arrays
    // SQLite doesn't have native JSON array iteration, so we do it in JS
    const allHashtags = this.db
      .prepare('SELECT hashtags FROM videos WHERE hashtags != \'[]\' LIMIT 1000')
      .all() as Array<{ hashtags: string }>;

    const hashtagCounts = new Map<string, number>();
    for (const row of allHashtags) {
      try {
        const tags: string[] = JSON.parse(row.hashtags);
        for (const tag of tags) {
          hashtagCounts.set(tag, (hashtagCounts.get(tag) || 0) + 1);
        }
      } catch {
        continue;
      }
    }

    const topHashtags = [...hashtagCounts.entries()]
      .sort((a, b) => b[1] - a[1])
      .slice(0, 10)
      .map(([hashtag, count]) => ({ hashtag, count }));

    return { totalVideos, totalAnalyses, totalBriefs, topHashtags, sourceBreakdown };
  }

  /**
   * Count total videos.
   */
  count(): number {
    return (this.db.prepare('SELECT COUNT(*) as c FROM videos').get() as any).c;
  }

  // ── Row to TikTokVideo conversion ──

  private rowToVideo(row: any): TikTokVideo {
    return {
      id: row.id,
      description: row.description || '',
      hashtags: JSON.parse(row.hashtags || '[]'),
      mentions: JSON.parse(row.mentions || '[]'),
      author: {
        id: row.author_id || '',
        username: row.author_username || '',
        nickname: row.author_nickname || '',
        bio: '',
        followers: row.author_followers || 0,
        following: 0,
        totalLikes: 0,
        videoCount: 0,
        verified: !!row.author_verified,
        avatarUrl: '',
      },
      music: {
        id: row.music_id || '',
        title: row.music_title || '',
        author: row.music_author || '',
        isOriginal: !!row.music_is_original,
        duration: 0,
        playUrl: '',
        coverUrl: '',
      },
      views: row.views || 0,
      likes: row.likes || 0,
      shares: row.shares || 0,
      comments: row.comments || 0,
      durationSeconds: row.duration_seconds || 0,
      createdAt: row.created_at || 0,
      videoUrl: row.video_url || '',
      thumbnailUrl: row.thumbnail_url || '',
      webUrl: row.web_url || '',
      scrapedAt: row.scraped_at || '',
      source: row.source || 'manual',
      rawJson: row.raw_json,
    };
  }
}
