/**
 * Online Assessment API — company side. Everything is scoped server-side to
 * the caller's own company through the job/drive.
 *
 *   GET    /company/oa/problems[?q&difficulty&topic&include_drafts]  platform library + this company's own
 *   GET    /company/oa/problems/{id}                          preview (full detail for an own problem)
 *   POST   /company/oa/problems                               create + validate a company problem
 *   PUT    /company/oa/problems/{id}                          edit + re-validate
 *   POST   /company/oa/problems/{id}/clone                    private, editable copy
 *   DELETE /company/oa/problems/{id}                          delete (archived if an assessment uses it)
 *   GET|PUT|DELETE /company/jobs/{job}/drives/{drive}/assessment
 *   GET|POST       .../assessment/invites     (+ /{app}/resend, DELETE /{app})
 *   POST           .../assessment/remind
 *   GET            .../assessment/results[/{application}]
 */

import { request } from "../client";
import type {
  CameraSnapshot,
  Precheck,
  CameraSnapshots,
  IntegrityEvent,
  SimilarityCompare,
  SimilarityCompareSide,
  SimilarityPair,
  SimilarityPerson,
  SimilarityReport,
  IntegrityTimeline,
  Assessment,
  AssessmentDraft,
  InviteResult,
  InviteRow,
  LibraryProblem,
  OwnedProblem,
  ProblemAuthoringInput,
  ProblemPreview,
  ValidationReport,
  ResultDetail,
  ResultRow,
  Results,
  SectionKind,
} from "@/types/company/assessment";

type Raw = Record<string, unknown>;
const base = (jobId: string, driveId: string) =>
  `/company/jobs/${jobId}/drives/${driveId}/assessment`;

function normalizeAssessment(raw: Raw): Assessment {
  const stats = raw.stats as Raw;
  return {
    id: raw.id as string,
    title: raw.title as string,
    inviteMode: raw.invite_mode as Assessment["inviteMode"],
    webcamMode: (raw.webcam_mode as Assessment["webcamMode"]) ?? "off",
    monitorMode: (raw.monitor_mode as Assessment["monitorMode"]) ?? "off",
    locked: Boolean(raw.locked),
    codingEnabled: Boolean(raw.coding_enabled),
    stats: {
      invited: Number(stats.invited),
      started: Number(stats.started),
      submitted: Number(stats.submitted),
    },
    totalDurationMinutes: Number(raw.total_duration_minutes),
    sections: ((raw.sections as Raw[]) ?? []).map((s) => ({
      position: Number(s.position),
      title: s.title as string,
      kind: s.kind as SectionKind,
      durationMinutes: Number(s.duration_minutes),
      questions: ((s.questions as Raw[]) ?? []).map((q) => ({
        position: Number(q.position),
        qtype: q.qtype as "mcq" | "coding",
        title: q.title as string,
        points: Number(q.points),
        problemId: (q.problem_id as string | null) ?? null,
      })),
    })),
  };
}

function normalizeTimeline(t: Raw): IntegrityTimeline {
  return {
    items: ((t.items as Raw[]) ?? []).map((e) => {
      const d = (e.detail as Raw | undefined) ?? {};
      return {
        type: e.type as IntegrityEvent["type"],
        at: e.at as string,
        offsetSeconds: e.offset_seconds == null ? null : Number(e.offset_seconds),
        question: (e.question as IntegrityEvent["question"]) ?? null,
        text: typeof d.text === "string" ? d.text : undefined,
        length: d.length == null ? undefined : Number(d.length),
        truncated: d.truncated ? true : undefined,
        target: d.target as IntegrityEvent["target"],
        awayMs: d.away_ms == null ? undefined : Number(d.away_ms),
      };
    }),
    counts: (t.counts as IntegrityTimeline["counts"]) ?? {},
    largestPaste: Number(t.largest_paste ?? 0),
    logged: Number(t.logged ?? 0),
    capped: Boolean(t.capped),
  };
}

function normalizeRow(r: Raw): ResultRow {
  return {
    applicationId: r.application_id as string,
    name: r.name as string,
    email: (r.email as string | null) ?? null,
    invited: Boolean(r.invited),
    state: r.state as ResultRow["state"],
    score: r.score == null ? null : Number(r.score),
    maxScore: r.max_score == null ? null : Number(r.max_score),
    percent: r.percent == null ? null : Number(r.percent),
    startedAt: (r.started_at as string | null) ?? null,
    submittedAt: (r.submitted_at as string | null) ?? null,
    timeTakenSeconds: r.time_taken_seconds == null ? null : Number(r.time_taken_seconds),
    tabSwitches: Number(r.tab_switches ?? 0),
    fullscreenExits: Number(r.fullscreen_exits ?? 0),
    pasteEvents: Number(r.paste_events ?? 0),
    snapshots: Number(r.snapshots ?? 0),
    snapshotsNoFace: Number(r.snapshots_no_face ?? 0),
    snapshotsMultiFace: Number(r.snapshots_multi_face ?? 0),
    rating: r.rating == null ? null : Number(r.rating),
    webcamMode: (r.webcam_mode as ResultRow["webcamMode"]) ?? "off",
    webcamConsented: Boolean(r.webcam_consented),
    flagged: Boolean(r.flagged),
  };
}

function toPayload(d: AssessmentDraft): Raw {
  return {
    title: d.title,
    invite_mode: d.inviteMode,
    webcam_mode: d.webcamMode ?? "off",
    monitor_mode: d.monitorMode ?? "off",
    template: d.template ?? null,
    sections: d.template
      ? null
      : (d.sections ?? []).map((s) => ({
          title: s.title,
          kind: s.kind,
          duration_minutes: s.durationMinutes,
          questions: s.questions.map((q) => {
            if (q.problemId) return { problem_id: q.problemId, points: q.points ?? null };
            const m = q.mcq!;
            // Drop blank options and re-point the "correct" marker at the survivor.
            const kept = m.options
              .map((text, i) => ({ text: text.trim(), i }))
              .filter((o) => o.text);
            return {
              points: q.points ?? m.points,
              mcq: {
                title: m.title,
                prompt: m.prompt,
                options: kept.map((o) => o.text),
                correct_option: Math.max(
                  0,
                  kept.findIndex((o) => o.i === m.correctOption),
                ),
                points: m.points,
              },
            };
          }),
        })),
  };
}

export function normalizeReport(r: Raw | null | undefined): ValidationReport | null {
  if (!r) return null;
  return {
    ok: Boolean(r.ok),
    status: (r.status as ValidationReport["status"]) ?? (r.ok ? "validated" : "rejected"),
    checkedAt: (r.checked_at as string) ?? "",
    rules: ((r.rules as Raw[]) ?? []).map((x) => ({
      rule: x.rule as string,
      ok: Boolean(x.ok),
      message: x.message as string,
    })),
    errors: (r.errors as string[]) ?? [],
    notes: (r.notes as string[]) ?? [],
    languages: (r.languages as string[]) ?? [],
    cases: ((r.cases as Raw[]) ?? []).map((c) => ({
      position: Number(c.position),
      args: (c.args as unknown[]) ?? [],
      isVisible: Boolean(c.is_visible),
      weight: Number(c.weight ?? 0),
      output: c.output,
      error: (c.error as string | undefined) ?? undefined,
    })),
  };
}

function normalizeOwned(r: Raw): OwnedProblem {
  const tests = ((r.tests as Raw[]) ?? []).map((t) => ({
    position: Number(t.position),
    args: (t.args as unknown[]) ?? [],
    expected: t.expected,
    isVisible: Boolean(t.is_visible),
    weight: Number(t.weight ?? 0),
  }));
  const report = normalizeReport(r.validation_report as Raw | null);
  return {
    id: r.id as string,
    title: r.title as string,
    difficulty: (r.difficulty as OwnedProblem["difficulty"]) ?? null,
    topics: (r.topics as string[]) ?? [],
    statementHtml: r.statement_html as string,
    constraintsHtml: (r.constraints_html as string) ?? "",
    functionName: r.function_name as string,
    params: (r.params as string[]) ?? [],
    compare: (r.compare as OwnedProblem["compare"]) ?? "exact",
    timeLimitMs: r.time_limit_ms == null ? null : Number(r.time_limit_ms),
    memoryMb: r.memory_mb == null ? null : Number(r.memory_mb),
    referenceSolutions: (r.reference_solutions as OwnedProblem["referenceSolutions"]) ?? {},
    // Editable inputs: the stored tests, or (when outputs couldn't be produced) the last report's cases.
    tests: (tests.length ? tests : (report?.cases ?? [])).map((t) => ({
      args: t.args,
      isVisible: t.isVisible,
      weight: t.weight,
    })),
    storedTests: tests,
    status: (r.status as OwnedProblem["status"]) ?? "draft",
    active: Boolean(r.active),
    clonedFrom: (r.cloned_from as string | null) ?? null,
    languages: (r.languages as string[]) ?? [],
    validationReport: report,
  };
}

function toProblemPayload(p: ProblemAuthoringInput): Raw {
  return {
    title: p.title,
    difficulty: p.difficulty,
    topics: p.topics,
    statement_html: p.statementHtml,
    constraints_html: p.constraintsHtml,
    function_name: p.functionName,
    params: p.params,
    compare: p.compare,
    time_limit_ms: p.timeLimitMs,
    memory_mb: p.memoryMb,
    reference_solutions: Object.fromEntries(
      Object.entries(p.referenceSolutions).filter(([, src]) => src && src.trim()),
    ),
    tests: p.tests.map((t) => ({ args: t.args, is_visible: t.isVisible, weight: t.weight })),
  };
}

export const companyAssessmentService = {
  listProblems: (
    params: { q?: string; difficulty?: string; topic?: string; includeDrafts?: boolean } = {},
  ): Promise<LibraryProblem[]> => {
    const qs = new URLSearchParams();
    const { includeDrafts, ...rest } = params;
    Object.entries(rest).forEach(([k, v]) => v && qs.set(k, v));
    if (includeDrafts) qs.set("include_drafts", "true");
    return request<Raw[]>(`/company/oa/problems${qs.size ? `?${qs}` : ""}`).then((rows) =>
      rows.map((r) => ({
        id: r.id as string,
        title: r.title as string,
        difficulty: (r.difficulty as LibraryProblem["difficulty"]) ?? null,
        topics: (r.topics as string[]) ?? [],
        languages: (r.languages as string[]) ?? [],
        owner: (r.owner as LibraryProblem["owner"]) ?? "platform",
        status: (r.status as LibraryProblem["status"]) ?? "validated",
      })),
    );
  },

  /** An own problem in full (hidden tests, reference solutions, last report). */
  getOwnedProblem: (id: string): Promise<OwnedProblem> =>
    request<Raw>(`/company/oa/problems/${id}`).then(normalizeOwned),

  /** Create and validate. Resolves with the stored problem — check `status`. */
  createProblem: (input: ProblemAuthoringInput): Promise<OwnedProblem> =>
    request<Raw>("/company/oa/problems", { method: "POST", body: toProblemPayload(input) }).then(
      normalizeOwned,
    ),

  /** Edit and re-validate. A 422 whose error `detail.validation_report` is set means the
   *  problem is in use and the failing version was NOT saved. */
  updateProblem: (id: string, input: ProblemAuthoringInput): Promise<OwnedProblem> =>
    request<Raw>(`/company/oa/problems/${id}`, {
      method: "PUT",
      body: toProblemPayload(input),
    }).then(normalizeOwned),

  cloneProblem: (id: string): Promise<OwnedProblem> =>
    request<Raw>(`/company/oa/problems/${id}/clone`, { method: "POST" }).then(normalizeOwned),

  deleteProblem: (id: string): Promise<{ archived: boolean; deleted: boolean }> =>
    request<{ archived: boolean; deleted: boolean }>(`/company/oa/problems/${id}`, {
      method: "DELETE",
    }),

  previewProblem: (id: string): Promise<ProblemPreview> =>
    request<Raw>(`/company/oa/problems/${id}`).then((r) => ({
      id: r.id as string,
      title: r.title as string,
      difficulty: (r.difficulty as ProblemPreview["difficulty"]) ?? null,
      topics: (r.topics as string[]) ?? [],
      languages: (r.languages as string[]) ?? [],
      statementHtml: r.statement_html as string,
      constraintsHtml: (r.constraints_html as string) ?? "",
      examples: ((r.examples as Raw[]) ?? []).map((e) => ({
        input: e.input as string,
        expected: e.expected,
      })),
      hiddenTestCount: Number(r.hidden_test_count),
    })),

  get: (jobId: string, driveId: string): Promise<Assessment | null> =>
    request<Raw | null>(base(jobId, driveId)).then((r) => (r ? normalizeAssessment(r) : null)),

  save: (jobId: string, driveId: string, draft: AssessmentDraft): Promise<Assessment> =>
    request<Raw>(base(jobId, driveId), { method: "PUT", body: toPayload(draft) }).then(
      normalizeAssessment,
    ),

  remove: (jobId: string, driveId: string): Promise<void> =>
    request<unknown>(base(jobId, driveId), { method: "DELETE" }).then(() => undefined),

  listInvites: (jobId: string, driveId: string): Promise<InviteRow[]> =>
    request<Raw[]>(`${base(jobId, driveId)}/invites`).then((rows) =>
      rows.map((r) => ({
        applicationId: r.application_id as string,
        name: r.name as string,
        email: (r.email as string | null) ?? null,
        invited: Boolean(r.invited),
        emailStatus: (r.email_status as InviteRow["emailStatus"]) ?? null,
        attempt: (r.attempt as InviteRow["attempt"]) ?? null,
      })),
    ),

  invite: (
    jobId: string,
    driveId: string,
    body: { all?: boolean; applicationIds?: string[] },
  ): Promise<InviteResult> =>
    request<Raw>(`${base(jobId, driveId)}/invites`, {
      method: "POST",
      body: { all: body.all ?? false, application_ids: body.applicationIds ?? null },
    }).then((r) => ({
      invited: Number(r.invited),
      alreadyInvited: Number(r.already_invited),
      notEligible: Number(r.not_eligible),
      email: r.email as InviteResult["email"],
    })),

  resend: (jobId: string, driveId: string, applicationId: string): Promise<{ email: string }> =>
    request<{ email: string }>(`${base(jobId, driveId)}/invites/${applicationId}/resend`, {
      method: "POST",
    }),

  revoke: (jobId: string, driveId: string, applicationId: string): Promise<void> =>
    request<unknown>(`${base(jobId, driveId)}/invites/${applicationId}`, {
      method: "DELETE",
    }).then(() => undefined),

  remind: (
    jobId: string,
    driveId: string,
  ): Promise<{ sent: number; skipped: number; failed: number }> =>
    request(`${base(jobId, driveId)}/remind`, { method: "POST" }),

  similarity: (jobId: string, driveId: string): Promise<SimilarityReport> =>
    request<Raw>(`${base(jobId, driveId)}/similarity`).then((r) => {
      const person = (p: Raw): SimilarityPerson => ({
        applicationId: p.application_id as string,
        name: p.name as string,
        draft: p.draft ? true : undefined,
      });
      const s = (r.summary as Raw) ?? {};
      return {
        note: r.note as string,
        minSimilarity: Number(r.min_similarity),
        summary: {
          flaggedPairs: Number(s.flagged_pairs ?? 0),
          candidatesInvolved: Number(s.candidates_involved ?? 0),
        },
        questions: ((r.questions as Raw[]) ?? []).map((q) => ({
          questionId: q.question_id as string,
          title: q.title as string,
          section: (q.section as number | null) ?? null,
          position: Number(q.position),
          compared: Number(q.compared),
          skipped: Number(q.skipped),
          pairs: ((q.pairs as Raw[]) ?? []).map((p) => ({
            a: person(p.a as Raw),
            b: person(p.b as Raw),
            language: p.language as string,
            similarity: Number(p.similarity),
            overlap: Number(p.overlap),
            rawOverlap: Number(p.raw_overlap),
            level: p.level as SimilarityPair["level"],
          })),
          clusters: ((q.clusters as Raw[]) ?? []).map((c) => ({
            size: Number(c.size),
            members: ((c.members as Raw[]) ?? []).map(person),
          })),
        })),
      };
    }),

  similarityCompare: (
    jobId: string,
    driveId: string,
    questionId: string,
    a: string,
    b: string,
  ): Promise<SimilarityCompare> =>
    request<Raw>(
      `${base(jobId, driveId)}/similarity/compare?question_id=${encodeURIComponent(questionId)}&a=${encodeURIComponent(a)}&b=${encodeURIComponent(b)}`,
    ).then((r) => {
      const side = (x: Raw): SimilarityCompareSide => ({
        applicationId: x.application_id as string,
        name: x.name as string,
        language: x.language as string,
        source: x.source as string,
        draft: Boolean(x.draft),
        matchedLines: (x.matched_lines as number[]) ?? [],
        skipped: (x.skipped as string | null) ?? null,
      });
      const q = r.question as Raw;
      return {
        note: r.note as string,
        question: { id: q.id as string, title: q.title as string },
        similarity: Number(r.similarity),
        rawOverlap: Number(r.raw_overlap),
        level: (r.level as SimilarityCompare["level"]) ?? null,
        comparable: Boolean(r.comparable),
        a: side(r.a as Raw),
        b: side(r.b as Raw),
      };
    }),

  results: (jobId: string, driveId: string): Promise<Results> =>
    request<Raw>(`${base(jobId, driveId)}/results`).then((r) => {
      const s = r.stats as Raw;
      return {
        rows: ((r.rows as Raw[]) ?? []).map(normalizeRow),
        stats: {
          invited: Number(s.invited),
          started: Number(s.started),
          submitted: Number(s.submitted),
          averagePercent: s.average_percent == null ? null : Number(s.average_percent),
          flagged: Number(s.flagged),
          averageRating: s.average_rating == null ? null : Number(s.average_rating),
          feedbackCount: Number(s.feedback_count ?? 0),
        },
      };
    }),

  cameraSnapshots: (
    jobId: string,
    driveId: string,
    applicationId: string,
  ): Promise<CameraSnapshots> =>
    request<Raw>(`${base(jobId, driveId)}/results/${applicationId}/snapshots`).then((r) => ({
      mode: (r.mode as CameraSnapshots["mode"]) ?? "off",
      consentedAt: (r.consented_at as string | null) ?? null,
      retentionDays: Number(r.retention_days ?? 30),
      items: ((r.items as Raw[]) ?? []).map((i) => ({
        id: i.id as string,
        takenAt: i.taken_at as string,
        offsetSeconds: Number(i.offset_seconds ?? 0),
        faces: i.faces == null ? null : Number(i.faces),
        question: (i.question as CameraSnapshot["question"]) ?? null,
        url: (i.url as string | null) ?? null,
      })),
    })),

  resultDetail: (jobId: string, driveId: string, applicationId: string): Promise<ResultDetail> =>
    request<Raw>(`${base(jobId, driveId)}/results/${applicationId}`).then((r) => ({
      candidate: normalizeRow(r.candidate as Raw),
      assessmentTitle: r.assessment_title as string,
      sectionTitles: (r.section_titles as Record<number, string>) ?? {},
      details: r.details
        ? {
            fullName: String((r.details as Raw).full_name ?? ""),
            phone: String((r.details as Raw).phone ?? ""),
            college: String((r.details as Raw).college ?? ""),
            rollNumber: String((r.details as Raw).roll_number ?? ""),
            branch: String((r.details as Raw).branch ?? ""),
            graduationYear: Number((r.details as Raw).graduation_year),
            cgpa: Number((r.details as Raw).cgpa),
          }
        : null,
      detailsConfirmedAt: (r.details_confirmed_at as string | null) ?? null,
      precheck: r.precheck
        ? {
            webcam: (r.precheck as Raw).webcam as Precheck["webcam"],
            monitors: ((r.precheck as Raw).monitors as Precheck["monitors"]) ?? null,
            fullscreen: Boolean((r.precheck as Raw).fullscreen),
            browser: ((r.precheck as Raw).browser as string | null) ?? null,
            screen: ((r.precheck as Raw).screen as string | null) ?? null,
          }
        : null,
      monitorMode: (r.monitor_mode as ResultDetail["monitorMode"]) ?? "off",
      feedback: r.feedback
        ? {
            rating: Number((r.feedback as Raw).rating),
            comment: ((r.feedback as Raw).comment as string | null) ?? null,
            at: (r.feedback as Raw).at as string,
          }
        : null,
      events: normalizeTimeline((r.events as Raw | undefined) ?? {}),
      questions: ((r.questions as Raw[]) ?? []).map((q) => ({
        section: (q.section as number | null) ?? null,
        position: Number(q.position),
        qtype: q.qtype as "mcq" | "coding",
        title: q.title as string,
        points: Number(q.points),
        options: (q.options as string[] | null) ?? null,
        correctOption: (q.correct_option as number | null) ?? null,
        chosenOption: (q.chosen_option as number | null) ?? null,
        bestScore: q.best_score == null ? undefined : Number(q.best_score),
        draft: (q.draft as { language: string | null; source: string | null } | null) ?? null,
        submissions: ((q.submissions as Raw[]) ?? []).map((s) => ({
          id: s.id as string,
          language: s.language as string,
          verdict: s.verdict as string,
          passed: Number(s.passed),
          total: Number(s.total),
          score: Number(s.score),
          createdAt: s.created_at as string,
          source: s.source as string,
        })),
      })),
    })),
};
