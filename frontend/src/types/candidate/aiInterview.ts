export type AiInterviewDomain = "ai_ml" | "web_dev" | "dsa";

export interface AiInterviewSession {
  serverUrl: string;
  roomName: string;
  participantToken: string;
  maxMinutes: number;
}

/** Limits and rules version the briefing screen must show; fetched before the candidate can start. */
export interface AiInterviewConfig {
  maxMinutes: number;
  dailyLimit: number;
  usedToday: number;
  remainingToday: number;
  consentVersion: string;
}

/** An interview a company has sent this candidate. Never includes the rubric or any scoring. */
export interface AiInterviewAssignment {
  id: string;
  company_name: string;
  role_title: string;
  level: "intern" | "junior" | "mid" | "senior";
  duration_minutes: number;
  instructions: string;
  expires_at: string;
  status: "invited" | "started" | "completed" | "expired";
  /** The candidate has already asked this company for an accommodation. */
  accommodation_requested?: boolean;
}

export type IntegrityKind =
  | "tab_hidden"
  | "window_blur"
  | "camera_lost"
  | "camera_restored"
  | "mic_lost"
  | "mic_restored"
  /** Seen by the AI interviewer's video check (only with the candidate's consent). */
  | "no_face"
  | "multiple_faces"
  | "camera_blocked";

export type VideoFlagKind = "no_face" | "multiple_faces" | "camera_blocked";

export interface IntegrityEvent {
  kind: IntegrityKind;
  offset_seconds: number;
  source?: "browser" | "agent";
}

export interface IntegritySummary {
  tab_switches: number;
  camera_lost: number;
  mic_lost: number;
  video_flags: number;
  total: number;
}

export interface AiInterviewQuestionFeedback {
  question: string;
  feedback: string;
  score: number | null; // 1-10; null = not assessed (no verifiable quote)
  /** A quote of the candidate's own words that was found in the real transcript. */
  evidence?: string;
  /** The grader gave a score but its quote was not in what the candidate said, so the score was dropped. */
  evidence_unverified?: boolean;
}

/** 'verbatim' = graded from the recorded conversation; 'summary' = from the interviewer's own notes. */
export type TranscriptSource = "verbatim" | "summary";

export interface TranscriptTurn {
  turn_index: number;
  speaker: "candidate" | "interviewer";
  text: string;
  spoken_at: string;
}

/** The conversation behind a report, loaded only when someone opens it. */
export interface TranscriptPayload {
  transcript_source: TranscriptSource | null;
  turns: TranscriptTurn[];
  /** Older reports only have one text (the interviewer's summaries) instead of turns. */
  legacy_transcript: string | null;
}

/** Scores are 0-100, same scale as PeerReport, so the dashboard can combine them. */
export interface AiInterviewReport {
  id: string;
  room_id: string;
  domain: AiInterviewDomain;
  partial: boolean;
  overall_score: number | null;
  technical_score: number | null;
  communication_score: number | null;
  strengths: string[];
  weaknesses: string[];
  red_flags: string[];
  per_question: AiInterviewQuestionFeedback[];
  final_recommendation: string | null;
  duration_seconds: number | null;
  created_at: string;
  integrity?: IntegritySummary;
}

export interface AiInterviewReportDetail extends AiInterviewReport {
  report_markdown: string | null;
  /** The transcript is not sent with the report; load it with getReportTurns when it is opened. */
  has_transcript?: boolean;
  transcript_source?: TranscriptSource | null;
  score_evidence?: Record<string, string>;
  not_assessed?: string[];
  integrity_events?: IntegrityEvent[];
}
