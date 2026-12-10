import { neon } from "@neondatabase/serverless";

let _sql = null;
let _schemaReady = false;

/**
 * Lazily initializes the Neon serverless SQL client using DATABASE_URL.
 */
export function getSql() {
  if (!_sql) {
    const url = process.env.DATABASE_URL;
    if (!url) {
      throw new Error("DATABASE_URL environment variable is not configured");
    }
    _sql = neon(url);
  }
  return _sql;
}

/**
 * Ensures the certificates table exists before reads/writes.
 */
export async function ensureCertificatesTable(sql) {
  if (_schemaReady) return;
  await sql`
    CREATE TABLE IF NOT EXISTS certificates (
      id TEXT PRIMARY KEY,
      student_name TEXT NOT NULL,
      course_tag TEXT NOT NULL,
      course_title TEXT NOT NULL,
      completion_date TEXT NOT NULL,
      completed_count INTEGER NOT NULL DEFAULT 0,
      total_count INTEGER NOT NULL DEFAULT 0,
      issued_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
  `;
  _schemaReady = true;
}
