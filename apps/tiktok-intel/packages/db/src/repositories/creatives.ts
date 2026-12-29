import type Database from 'better-sqlite3';
import type { CreativeBrief } from '@tiktok-intel/shared';

export class CreativeRepository {
  constructor(private db: Database.Database) {}

  /**
   * Save a creative brief.
   */
  save(brief: CreativeBrief): number {
    const stmt = this.db.prepare(`
      INSERT INTO creative_briefs (niche, product, source_video_ids, brief, model, prompt_version)
      VALUES (?, ?, ?, ?, ?, ?)
    `);

    const info = stmt.run(
      brief.niche,
      brief.product,
      JSON.stringify(brief.sourceVideoIds),
      JSON.stringify(brief),
      brief.model,
      brief.promptVersion
    );

    return info.lastInsertRowid as number;
  }

  /**
   * Get a brief by ID.
   */
  getById(id: number): CreativeBrief | null {
    const row = this.db
      .prepare('SELECT brief FROM creative_briefs WHERE id = ?')
      .get(id) as any;
    if (!row) return null;
    return JSON.parse(row.brief);
  }

  /**
   * List briefs by niche.
   */
  listByNiche(niche: string, limit = 20): Array<{ id: number; niche: string; product: string; status: string; createdAt: string }> {
    return this.db
      .prepare(
        'SELECT id, niche, product, status, created_at as createdAt FROM creative_briefs WHERE niche LIKE ? ORDER BY created_at DESC LIMIT ?'
      )
      .all(`%${niche}%`, limit) as any[];
  }

  /**
   * List all briefs.
   */
  listAll(limit = 20): Array<{ id: number; niche: string; product: string; status: string; createdAt: string }> {
    return this.db
      .prepare(
        'SELECT id, niche, product, status, created_at as createdAt FROM creative_briefs ORDER BY created_at DESC LIMIT ?'
      )
      .all(limit) as any[];
  }

  /**
   * Update brief status.
   */
  updateStatus(id: number, status: string): void {
    this.db
      .prepare('UPDATE creative_briefs SET status = ? WHERE id = ?')
      .run(status, id);
  }
}
