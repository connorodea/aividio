import Database from 'better-sqlite3';
import * as fs from 'fs';
import * as path from 'path';

let db: Database.Database | null = null;

/**
 * Get or create the SQLite database connection.
 * Uses WAL mode for concurrent reads with single writer.
 */
export function getDb(dataDir?: string): Database.Database {
  if (db) return db;

  const dir = dataDir || path.join(process.cwd(), 'data', 'db');
  fs.mkdirSync(dir, { recursive: true });

  const dbPath = path.join(dir, 'tiktok.db');
  db = new Database(dbPath);

  // Performance pragmas
  db.pragma('journal_mode = WAL');
  db.pragma('synchronous = NORMAL');
  db.pragma('foreign_keys = ON');

  // Run migrations
  runMigrations(db);

  return db;
}

/**
 * Close the database connection.
 */
export function closeDb(): void {
  if (db) {
    db.close();
    db = null;
  }
}

/**
 * Run all pending SQL migrations.
 */
function runMigrations(database: Database.Database): void {
  // Create migrations tracking table
  database.exec(`
    CREATE TABLE IF NOT EXISTS _migrations (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      filename TEXT NOT NULL UNIQUE,
      applied_at TEXT DEFAULT (datetime('now'))
    )
  `);

  const migrationsDir = path.join(__dirname, '..', 'src', 'migrations');
  // Also check dist-relative path for compiled output
  const altMigrationsDir = path.join(__dirname, 'migrations');

  let dir = migrationsDir;
  if (!fs.existsSync(dir)) {
    dir = altMigrationsDir;
  }
  if (!fs.existsSync(dir)) {
    // Try going up from dist
    dir = path.join(__dirname, '..', 'migrations');
  }
  if (!fs.existsSync(dir)) return;

  const applied = new Set(
    database
      .prepare('SELECT filename FROM _migrations')
      .all()
      .map((row: any) => row.filename)
  );

  const files = fs.readdirSync(dir)
    .filter((f) => f.endsWith('.sql'))
    .sort();

  for (const file of files) {
    if (applied.has(file)) continue;

    const sql = fs.readFileSync(path.join(dir, file), 'utf-8');
    database.exec(sql);
    database.prepare('INSERT INTO _migrations (filename) VALUES (?)').run(file);
  }
}
