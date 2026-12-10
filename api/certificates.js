import crypto from "node:crypto";
import { metric } from "@vercel/functions";
import { ensureCertificatesTable, getSql } from "./_db.js";

function buildCertificateId(courseTag, studentName, completionDate) {
  const hash = crypto
    .createHash("sha256")
    .update(`${courseTag}|${studentName.toLowerCase()}|${completionDate}`)
    .digest("hex")
    .toUpperCase();
  return `C404-${hash.slice(0, 4)}-${hash.slice(4, 8)}`;
}

export async function POST(request) {
  const startedAt = performance.now();
  try {
    const body = await request.json().catch(() => null);
    if (!body || typeof body !== "object") {
      metric("certificates.issued", 1, { outcome: "invalid_input" });
      return Response.json({ ok: false, error: "Invalid JSON payload" }, { status: 400 });
    }

    const name = String(body.name || "").trim().slice(0, 80);
    const courseTag = String(body.courseTag || "").trim().slice(0, 80);
    const courseTitle = String(body.courseTitle || "").trim().slice(0, 200);
    const completionDate = String(body.completionDate || "").trim().slice(0, 64);
    const completedCount = Number(body.completedCount || 0);
    const totalCount = Number(body.totalCount || 0);

    if (!name || !courseTag || !courseTitle || !completionDate) {
      metric("certificates.issued", 1, { outcome: "invalid_input" });
      return Response.json({ ok: false, error: "Missing required certificate fields" }, { status: 400 });
    }

    if (!Number.isFinite(totalCount) || totalCount <= 0 || completedCount < totalCount) {
      metric("certificates.issued", 1, { outcome: "incomplete" });
      return Response.json({ ok: false, error: "Course must be 100% completed" }, { status: 403 });
    }

    const id = buildCertificateId(courseTag, name, completionDate);
    const sql = getSql();
    await ensureCertificatesTable(sql);

    const rows = await sql`
      INSERT INTO certificates (
        id, student_name, course_tag, course_title, completion_date, completed_count, total_count
      ) VALUES (
        ${id}, ${name}, ${courseTag}, ${courseTitle}, ${completionDate}, ${Math.floor(completedCount)}, ${Math.floor(totalCount)}
      )
      ON CONFLICT (id) DO UPDATE SET
        student_name = EXCLUDED.student_name,
        course_title = EXCLUDED.course_title,
        completion_date = EXCLUDED.completion_date
      RETURNING id, student_name, course_tag, course_title, completion_date, issued_at
    `;

    metric("certificates.issued", 1, { outcome: "success" });
    return Response.json({ ok: true, certificate: rows[0] }, { status: 201 });
  } catch (err) {
    console.error("Failed to issue certificate:", err);
    metric("certificates.issued", 1, { outcome: "error" });
    return Response.json({ ok: false, error: "Database error issuing certificate" }, { status: 500 });
  } finally {
    metric("certificates.db.latency_ms", Math.round(performance.now() - startedAt), { endpoint: "issue" });
  }
}
