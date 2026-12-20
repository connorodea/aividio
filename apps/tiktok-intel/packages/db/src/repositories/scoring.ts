import type Database from 'better-sqlite3';
import type { ScoringResult, CreativeFormula, ScoringDimensions } from '@tiktok-intel/shared';

export class ScoringRepository {
  constructor(private db: Database.Database) {}

  replaceCache(results: ScoringResult[]): void {
    const tx = this.db.transaction(() => {
      this.db.exec('DELETE FROM scoring_cache');
      const stmt = this.db.prepare(
        `INSERT INTO scoring_cache (
          hook_type, content_format, duration_bucket, music_type, pacing, cta_type,
          sample_count, avg_views, avg_likes_per_view, avg_shares_per_view, avg_comments_per_view,
          viral_count, strong_count, avg_engagement_score, confidence
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
      );

      for (const r of results) {
        stmt.run(
          r.dimensions.hookType || null,
          r.dimensions.contentFormat || null,
          r.dimensions.durationBucket || null,
          r.dimensions.musicType || null,
          r.dimensions.pacing || null,
          r.dimensions.ctaType || null,
          r.sampleCount,
          r.avgViews,
          r.avgLikesPerView,
          r.avgSharesPerView,
          r.avgCommentsPerView,
          r.viralCount,
          r.strongCount,
          r.avgEngagementScore,
          r.confidence
        );
      }
    });
    tx();
  }

  query(
    filters: Partial<ScoringDimensions>,
    minConfidence = 0,
    limit = 50
  ): ScoringResult[] {
    const conditions: string[] = ['confidence >= ?'];
    const params: any[] = [minConfidence];

    if (filters.hookType) {
      conditions.push('hook_type = ?');
      params.push(filters.hookType);
    }
    if (filters.contentFormat) {
      conditions.push('content_format = ?');
      params.push(filters.contentFormat);
    }
    if (filters.durationBucket) {
      conditions.push('duration_bucket = ?');
      params.push(filters.durationBucket);
    }

    params.push(limit);

    const rows = this.db
      .prepare(
        `SELECT * FROM scoring_cache WHERE ${conditions.join(' AND ')}
         ORDER BY avg_engagement_score DESC LIMIT ?`
      )
      .all(...params) as any[];

    return rows.map(this.rowToResult);
  }

  replaceFormulas(formulas: CreativeFormula[]): void {
    const tx = this.db.transaction(() => {
      this.db.exec('DELETE FROM creative_formulas');
      const stmt = this.db.prepare(
        `INSERT INTO creative_formulas (
          formula, hook_type, content_format, duration_bucket, music_type,
          pacing, cta_type, engagement_multiplier, sample_count, confidence, viral_rate
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
      );

      for (const f of formulas) {
        stmt.run(
          f.formula,
          f.hookType,
          f.contentFormat,
          f.durationBucket,
          f.musicType,
          f.pacing || null,
          f.ctaType || null,
          f.engagementMultiplier,
          f.sampleCount,
          f.confidence,
          f.viralRate
        );
      }
    });
    tx();
  }

  getTopFormulas(limit = 10, minConfidence = 0.3): CreativeFormula[] {
    const rows = this.db
      .prepare(
        `SELECT * FROM creative_formulas
         WHERE confidence >= ?
         ORDER BY engagement_multiplier DESC
         LIMIT ?`
      )
      .all(minConfidence, limit) as any[];

    return rows.map(this.rowToFormula);
  }

  getBestFormula(constraints: Partial<ScoringDimensions>): CreativeFormula | null {
    const conditions: string[] = ['1=1'];
    const params: any[] = [];

    if (constraints.hookType) {
      conditions.push('hook_type = ?');
      params.push(constraints.hookType);
    }
    if (constraints.contentFormat) {
      conditions.push('content_format = ?');
      params.push(constraints.contentFormat);
    }

    const row = this.db
      .prepare(
        `SELECT * FROM creative_formulas
         WHERE ${conditions.join(' AND ')}
         ORDER BY engagement_multiplier DESC LIMIT 1`
      )
      .get(...params) as any;

    return row ? this.rowToFormula(row) : null;
  }

  private rowToResult(row: any): ScoringResult {
    return {
      dimensions: {
        hookType: row.hook_type || undefined,
        contentFormat: row.content_format || undefined,
        durationBucket: row.duration_bucket || undefined,
        musicType: row.music_type || undefined,
        pacing: row.pacing || undefined,
        ctaType: row.cta_type || undefined,
      },
      sampleCount: row.sample_count,
      avgViews: row.avg_views,
      avgLikesPerView: row.avg_likes_per_view,
      avgSharesPerView: row.avg_shares_per_view,
      avgCommentsPerView: row.avg_comments_per_view,
      viralCount: row.viral_count,
      strongCount: row.strong_count,
      avgEngagementScore: row.avg_engagement_score,
      confidence: row.confidence,
    };
  }

  private rowToFormula(row: any): CreativeFormula {
    return {
      id: row.id,
      formula: row.formula,
      hookType: row.hook_type,
      contentFormat: row.content_format,
      durationBucket: row.duration_bucket,
      musicType: row.music_type,
      pacing: row.pacing || undefined,
      ctaType: row.cta_type || undefined,
      engagementMultiplier: row.engagement_multiplier,
      sampleCount: row.sample_count,
      confidence: row.confidence,
      viralRate: row.viral_rate,
      computedAt: row.computed_at,
    };
  }
}
