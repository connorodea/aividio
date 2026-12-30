import type Database from 'better-sqlite3';

export interface ThumbnailAnalysisRow {
  videoId: string;
  thumbnailPath: string;
  hasText: boolean;
  textContent: string[];
  hasFace: boolean;
  faceCount: number;
  hasProduct: boolean;
  productDescription: string;
  visualStyle: string;
  colorPalette: string[];
  compositionNotes: string;
  attentionGrabScore: number;
  adCreativeInsight: string;
  model: string;
  analyzedAt: string;
}

export class ThumbnailRepository {
  constructor(private db: Database.Database) {}

  upsert(analysis: ThumbnailAnalysisRow): void {
    this.db.prepare(`
      INSERT OR REPLACE INTO thumbnail_analyses (
        video_id, thumbnail_path, has_text, text_content, has_face, face_count,
        has_product, product_description, visual_style, color_palette,
        composition_notes, attention_grab_score, ad_creative_insight, model
      ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    `).run(
      analysis.videoId,
      analysis.thumbnailPath,
      analysis.hasText ? 1 : 0,
      JSON.stringify(analysis.textContent),
      analysis.hasFace ? 1 : 0,
      analysis.faceCount,
      analysis.hasProduct ? 1 : 0,
      analysis.productDescription,
      analysis.visualStyle,
      JSON.stringify(analysis.colorPalette),
      analysis.compositionNotes,
      analysis.attentionGrabScore,
      analysis.adCreativeInsight,
      analysis.model
    );
  }

  getForVideo(videoId: string): ThumbnailAnalysisRow | null {
    const row = this.db.prepare('SELECT * FROM thumbnail_analyses WHERE video_id = ?').get(videoId) as any;
    return row ? this.toRow(row) : null;
  }

  getUnanalyzed(limit: number): string[] {
    const rows = this.db.prepare(`
      SELECT v.id FROM videos v
      LEFT JOIN thumbnail_analyses t ON v.id = t.video_id
      WHERE t.id IS NULL AND v.thumbnail_url != ''
      LIMIT ?
    `).all(limit) as any[];
    return rows.map((r: any) => r.id);
  }

  count(): number {
    return (this.db.prepare('SELECT COUNT(*) as c FROM thumbnail_analyses').get() as any).c;
  }

  getTopByScore(limit = 20): ThumbnailAnalysisRow[] {
    const rows = this.db.prepare(
      'SELECT * FROM thumbnail_analyses ORDER BY attention_grab_score DESC LIMIT ?'
    ).all(limit) as any[];
    return rows.map(this.toRow);
  }

  private toRow(r: any): ThumbnailAnalysisRow {
    return {
      videoId: r.video_id,
      thumbnailPath: r.thumbnail_path,
      hasText: !!r.has_text,
      textContent: JSON.parse(r.text_content || '[]'),
      hasFace: !!r.has_face,
      faceCount: r.face_count,
      hasProduct: !!r.has_product,
      productDescription: r.product_description || '',
      visualStyle: r.visual_style,
      colorPalette: JSON.parse(r.color_palette || '[]'),
      compositionNotes: r.composition_notes || '',
      attentionGrabScore: r.attention_grab_score,
      adCreativeInsight: r.ad_creative_insight || '',
      model: r.model || '',
      analyzedAt: r.analyzed_at || '',
    };
  }
}
