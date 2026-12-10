import { metric } from "@vercel/functions";
import { ensureCertificatesTable, getSql } from "./_db.js";

export async function GET(request) {
  const startedAt = performance.now();
  try {
    const url = new URL(request.url);
    const id = String(url.searchParams.get("id") || "").trim().toUpperCase();

    if (!/^C404-[A-F0-9]{4}-[A-F0-9]{4}$/.test(id)) {
      metric("certificates.verified", 1, { outcome: "invalid_id" });
      return Response.json({ verified: false, error: "Invalid certificate ID format" }, { status: 400 });
    }

    const sql = getSql();
    await ensureCertificatesTable(sql);

    const rows = await sql`
      SELECT id, student_name, course_tag, course_title, completion_date, issued_at
      FROM certificates
      WHERE id = ${id}
      LIMIT 1
    `;

    if (!rows.length) {
      metric("certificates.verified", 1, { outcome: "not_found" });
      return Response.json({ verified: false, error: "Certificate not found" }, { status: 404 });
    }

    metric("certificates.verified", 1, { outcome: "verified" });
    return Response.json({ verified: true, certificate: rows[0] }, { status: 200 });
  } catch (err) {
    console.error("Failed to verify certificate:", err);
    metric("certificates.verified", 1, { outcome: "error" });
    return Response.json({ verified: false, error: "Verification service unavailable" }, { status: 500 });
  } finally {
    metric("certificates.db.latency_ms", Math.round(performance.now() - startedAt), { endpoint: "verify" });
  }
}
