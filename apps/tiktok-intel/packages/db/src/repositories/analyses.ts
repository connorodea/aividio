import type Database from 'better-sqlite3';
import type { VideoAnalysis, TrendAnalysis } from '@tiktok-intel/shared';

export class AnalysisRepository {
  constructor(private db: Database.Database) {}

  /**
   * Save a video analysis result.
   */
  saveVideoAnalysis(analysis: VideoAnalysis): number {
    const stmt = this.db.prepare(`
      INSERT INTO analyses (video_id, analysis_type, model, prompt_version, result, tokens_used, cost_cents)
      VALUES (?, 'video', ?, ?, ?, ?, ?)
    `);

    const info = stmt.run(
      analysis.videoId,
      analysis.model,
      analysis.promptVersion,
      JSON.stringify(analysis),
      0, // tokens tracked at claude-client level
      0
    );

    return info.lastInsertRowid as number;
  }

  /**
   * Save a trend analysis result.
   */
  saveTrendAnalysis(analysis: TrendAnalysis, videoIds: string[]): number {
    const stmt = this.db.prepare(`
      INSERT INTO analyses (video_id, analysis_type, model, prompt_version, result)
      VALUES (?, 'trend', ?, ?, ?)
    `);

    // Use first video ID as anchor, store all IDs in the result
    const info = stmt.run(
      videoIds[0] || 'batch',
      analysis.model,
      analysis.promptVersion,
      JSON.stringify({ ...analysis, videoIds })
    );

    return info.lastInsertRowid as number;
  }

  /**
   * Get the latest analysis for a video.
   */
  getForVideo(videoId: string, type = 'video'): VideoAnalysis | null {
    const row = this.db
      .prepare(
        'SELECT result FROM analyses WHERE video_id = ? AND analysis_type = ? ORDER BY created_at DESC LIMIT 1'
      )
      .get(videoId, type) as any;

    if (!row) return null;
    return JSON.parse(row.result);
  }

  /**
   * Get all analyses for a batch of video IDs.
   */
  getForVideos(videoIds: string[]): Map<string, VideoAnalysis> {
    const map = new Map<string, VideoAnalysis>();
    if (videoIds.length === 0) return map;

    const placeholders = videoIds.map(() => '?').join(',');
    const rows = this.db
      .prepare(
        `SELECT video_id, result FROM analyses
         WHERE video_id IN (${placeholders}) AND analysis_type = 'video'
         ORDER BY created_at DESC`
      )
      .all(...videoIds) as any[];

    for (const row of rows) {
      if (!map.has(row.video_id)) {
        map.set(row.video_id, JSON.parse(row.result));
      }
    }

    return map;
  }

  /**
   * Check if a video has been analyzed.
   */
  hasAnalysis(videoId: string, type = 'video'): boolean {
    const row = this.db
      .prepare('SELECT 1 FROM analyses WHERE video_id = ? AND analysis_type = ? LIMIT 1')
      .get(videoId, type);
    return !!row;
  }

  /**
   * Count total analyses by type.
   */
  countByType(): Array<{ type: string; count: number }> {
    return this.db
      .prepare('SELECT analysis_type as type, COUNT(*) as count FROM analyses GROUP BY analysis_type')
      .all() as Array<{ type: string; count: number }>;
  }
}
