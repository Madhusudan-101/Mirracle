import { useState } from "react";
import type { TranscriptPayload, TranscriptSource } from "@/types/candidate/aiInterview";

type State =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "error" }
  | { status: "done"; data: TranscriptPayload };

/**
 * "View full transcript": a collapsed section that fetches the conversation only when it is opened,
 * so reports never carry the transcript by default. Shared by the candidate's practice report and
 * the hiring team's results sheet.
 */
export function TranscriptDetails({
  load,
  source,
}: {
  load: () => Promise<TranscriptPayload>;
  /** From the report, shown before the transcript is opened. */
  source?: TranscriptSource | null;
}) {
  const [state, setState] = useState<State>({ status: "idle" });

  const open = () => {
    setState({ status: "loading" });
    load().then(
      (data) => setState({ status: "done", data }),
      () => setState({ status: "error" }),
    );
  };

  const shown = state.status === "done" ? state.data.transcript_source : source;

  return (
    <details
      className="text-sm"
      onToggle={(e) => {
        if ((e.currentTarget as HTMLDetailsElement).open && state.status !== "done" && state.status !== "loading") {
          open();
        }
      }}
    >
      <summary className="cursor-pointer font-medium">View full transcript</summary>
      <div className="mt-2 space-y-2">
        {state.status === "loading" && <p className="text-muted-foreground">Loading…</p>}
        {state.status === "error" && (
          <p className="text-destructive">
            Could not load the transcript.{" "}
            <button type="button" className="underline" onClick={open}>
              Try again
            </button>
          </p>
        )}
        {shown === "summary" && (
          <p className="rounded-md bg-muted/50 p-2 text-xs text-muted-foreground">
            Not word for word: this report was graded from the interviewer&apos;s own short notes, because the
            conversation was not captured.
          </p>
        )}
        {state.status === "done" && <Body data={state.data} />}
      </div>
    </details>
  );
}

function Body({ data }: { data: TranscriptPayload }) {
  if (data.turns.length > 0) {
    return (
      <ol className="space-y-2">
        {data.turns.map((t) => (
          <li key={t.turn_index} className="text-muted-foreground">
            <span className="font-medium text-foreground">
              {t.speaker === "candidate" ? "Candidate" : "Interviewer"}:
            </span>{" "}
            {t.text}
          </li>
        ))}
      </ol>
    );
  }
  if (data.legacy_transcript) {
    return (
      <pre className="whitespace-pre-wrap font-sans text-muted-foreground">{data.legacy_transcript}</pre>
    );
  }
  return <p className="text-muted-foreground">The transcript is no longer stored.</p>;
}
