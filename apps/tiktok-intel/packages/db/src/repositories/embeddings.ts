import type Database from 'better-sqlite3';

export class EmbeddingRepository {
  constructor(private db: Database.Database) {}

  upsert(
    videoId: string,
    sourceType: string,
    sourceText: string,
    embedding: Buffer,
    model: string,
    dimensions: number
  ): void {
    this.db
      .prepare(
        `INSERT OR REPLACE INTO embeddings (video_id, source_type, source_text, embedding, model, dimensions)
         VALUES (?, ?, ?, ?, ?, ?)`
      )
      .run(videoId, sourceType, sourceText, embedding, model, dimensions);
  }

  getForVideo(
    videoId: string,
    sourceType: string
  ): { embedding: Buffer; sourceText: string } | null {
    const row = this.db
      .prepare('SELECT embedding, source_text as sourceText FROM embeddings WHERE video_id = ? AND source_type = ?')
      .get(videoId, sourceType) as any;
    return row || null;
  }

  getAll(sourceType: string): Array<{ videoId: string; embedding: Buffer; sourceText: string }> {
    return this.db
      .prepare(
        'SELECT video_id as videoId, embedding, source_text as sourceText FROM embeddings WHERE source_type = ?'
      )
      .all(sourceType) as any[];
  }

  getUnembedded(sourceType: string, limit: number): string[] {
    const rows = this.db
      .prepare(
        `SELECT v.id FROM videos v
         LEFT JOIN embeddings e ON v.id = e.video_id AND e.source_type = ?
         WHERE e.id IS NULL
         LIMIT ?`
      )
      .all(sourceType, limit) as any[];
    return rows.map((r: any) => r.id);
  }

  count(): number {
    return (this.db.prepare('SELECT COUNT(*) as c FROM embeddings').get() as any).c;
  }
}
