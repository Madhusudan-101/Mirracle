import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { CheckCircle2, Loader2, Plus, Trash2, XCircle } from "lucide-react";
import { CodeEditor } from "@/components/candidate/oa/CodeEditor";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";
import { ApiClientError } from "@/services/api/client";
import { companyAssessmentService, normalizeReport } from "@/services/api/company/assessment";
import type {
  OwnedProblem,
  ProblemAuthoringInput,
  ReferenceLanguage,
  ValidationReport,
} from "@/types/company/assessment";

const LANGUAGES: ReferenceLanguage[] = ["python", "javascript", "java", "cpp"];

interface TestRow {
  argsText: string; // JSON array of positional arguments, e.g. [[2,7,11,15], 9]
  isVisible: boolean;
  weight: number;
}

interface FormState {
  title: string;
  difficulty: "" | "Easy" | "Medium" | "Hard";
  statementHtml: string;
  constraintsHtml: string;
  functionName: string;
  paramsText: string;
  compare: "exact" | "unordered";
  timeLimitMs: string;
  memoryMb: string;
  solutions: Partial<Record<ReferenceLanguage, string>>;
  tests: TestRow[];
}

const EMPTY: FormState = {
  title: "",
  difficulty: "",
  statementHtml: "",
  constraintsHtml: "",
  functionName: "",
  paramsText: "",
  compare: "exact",
  timeLimitMs: "",
  memoryMb: "",
  solutions: { python: "" },
  tests: [
    { argsText: "", isVisible: true, weight: 0 },
    { argsText: "", isVisible: true, weight: 0 },
    ...Array.from({ length: 6 }, () => ({ argsText: "", isVisible: false, weight: 1 })),
  ],
};

function fromProblem(p: OwnedProblem): FormState {
  return {
    title: p.title,
    difficulty: p.difficulty ?? "",
    statementHtml: p.statementHtml,
    constraintsHtml: p.constraintsHtml,
    functionName: p.functionName,
    paramsText: p.params.join(", "),
    compare: p.compare,
    timeLimitMs: p.timeLimitMs == null ? "" : String(p.timeLimitMs),
    memoryMb: p.memoryMb == null ? "" : String(p.memoryMb),
    solutions: { python: "", ...p.referenceSolutions },
    tests: p.tests.map((t) => ({
      argsText: JSON.stringify(t.args),
      isVisible: t.isVisible,
      weight: t.weight,
    })),
  };
}

/** Turn the form into the API payload, or a list of what's wrong with it. */
function toInput(f: FormState): { input?: ProblemAuthoringInput; problems: string[] } {
  const problems: string[] = [];
  const tests = f.tests
    .filter((t) => t.argsText.trim())
    .map((t, i) => {
      try {
        const args = JSON.parse(t.argsText);
        if (!Array.isArray(args)) throw new Error();
        return { args, isVisible: t.isVisible, weight: t.weight };
      } catch {
        problems.push(`Test ${i + 1}: arguments must be a JSON array, e.g. [[1,2,3], 4].`);
        return null;
      }
    })
    .filter((t): t is NonNullable<typeof t> => t !== null);
  if (!f.solutions.python?.trim()) problems.push("A Python reference solution is required.");
  if (problems.length) return { problems };
  return {
    problems,
    input: {
      title: f.title.trim(),
      difficulty: f.difficulty || null,
      topics: [],
      statementHtml: f.statementHtml,
      constraintsHtml: f.constraintsHtml,
      functionName: f.functionName.trim(),
      params: f.paramsText
        .split(",")
        .map((p) => p.trim())
        .filter(Boolean),
      compare: f.compare,
      timeLimitMs: f.timeLimitMs ? Number(f.timeLimitMs) : null,
      memoryMb: f.memoryMb ? Number(f.memoryMb) : null,
      referenceSolutions: f.solutions,
      tests,
    },
  };
}

export function ValidationReportView({ report }: { report: ValidationReport }) {
  return (
    <div className="space-y-3 rounded-md border border-border p-3 text-sm">
      <div className="flex items-center gap-2">
        {report.ok ? (
          <CheckCircle2 className="h-4 w-4 text-success" />
        ) : (
          <XCircle className="h-4 w-4 text-destructive" />
        )}
        <span className="font-medium">
          {report.ok ? "Validated — ready to use in an assessment" : "Not validated"}
        </span>
      </div>
      {report.errors.length > 0 && (
        <ul className="list-disc space-y-1 pl-5 text-destructive">
          {report.errors.map((e, i) => (
            <li key={i} className="break-words">
              {e}
            </li>
          ))}
        </ul>
      )}
      <ul className="space-y-1">
        {report.rules.map((r) => (
          <li key={r.rule} className="flex items-start gap-2">
            {r.ok ? (
              <CheckCircle2 className="mt-0.5 h-3.5 w-3.5 shrink-0 text-success" />
            ) : (
              <XCircle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-destructive" />
            )}
            <span className={r.ok ? "text-muted-foreground" : ""}>{r.message}</span>
          </li>
        ))}
      </ul>
      {report.notes.map((n, i) => (
        <p key={i} className="text-xs text-muted-foreground">
          {n}
        </p>
      ))}
      {report.cases.some((c) => c.output !== undefined || c.error) && (
        <div className="max-h-48 overflow-y-auto rounded border border-border/60">
          <table className="w-full text-xs">
            <thead className="bg-muted/50 text-left">
              <tr>
                <th className="px-2 py-1">#</th>
                <th className="px-2 py-1">Input</th>
                <th className="px-2 py-1">Reference output (becomes the expected value)</th>
              </tr>
            </thead>
            <tbody>
              {report.cases.map((c) => (
                <tr key={c.position} className="border-t border-border/60 align-top">
                  <td className="px-2 py-1">
                    {c.position}
                    {c.isVisible && <span className="text-muted-foreground"> (visible)</span>}
                  </td>
                  <td className="px-2 py-1 font-mono">{JSON.stringify(c.args)}</td>
                  <td className={cn("px-2 py-1 font-mono", c.error && "text-destructive")}>
                    {c.error ?? JSON.stringify(c.output)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

/** Create or edit a company-authored coding problem. Expected outputs are never typed:
 *  the server runs the reference solution on every input to produce them. */
export function ProblemAuthoringDialog({
  open,
  onOpenChange,
  problemId,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** An own problem to edit (e.g. a fresh clone); omit to create a new one. */
  problemId?: string | null;
}) {
  const qc = useQueryClient();
  const [id, setId] = useState<string | null>(problemId ?? null);
  const [form, setForm] = useState<FormState>(EMPTY);
  const [lang, setLang] = useState<ReferenceLanguage>("python");
  const [report, setReport] = useState<ValidationReport | null>(null);

  const existing = useQuery({
    queryKey: ["company-oa-problem", problemId],
    queryFn: () => companyAssessmentService.getOwnedProblem(problemId!),
    enabled: open && !!problemId,
  });

  useEffect(() => {
    if (!open) return;
    setId(problemId ?? null);
    setReport(null);
    setLang("python");
    if (!problemId) setForm(EMPTY);
  }, [open, problemId]);

  useEffect(() => {
    if (existing.data) {
      setForm(fromProblem(existing.data));
      setReport(existing.data.validationReport);
    }
  }, [existing.data]);

  const validate = useMutation({
    mutationFn: (input: ProblemAuthoringInput) =>
      id
        ? companyAssessmentService.updateProblem(id, input)
        : companyAssessmentService.createProblem(input),
    onSuccess: (p) => {
      setId(p.id);
      setReport(p.validationReport);
      qc.invalidateQueries({ queryKey: ["company-oa-problems"] });
      if (p.status === "validated") toast.success("Problem validated.");
      else toast.error("The problem didn't pass validation — see the report.");
    },
    onError: (e) => {
      const detail =
        e instanceof ApiClientError ? (e.detail as Record<string, unknown> | undefined) : undefined;
      const r = normalizeReport(detail?.validation_report as Record<string, unknown> | undefined);
      if (r) setReport(r);
      toast.error(e instanceof Error ? e.message : "Couldn't validate the problem.");
    },
  });

  const set = <K extends keyof FormState>(key: K, value: FormState[K]) =>
    setForm((f) => ({ ...f, [key]: value }));
  const setTest = (i: number, patch: Partial<TestRow>) =>
    set(
      "tests",
      form.tests.map((t, j) => (j === i ? { ...t, ...patch } : t)),
    );

  const onValidate = () => {
    const { input, problems } = toInput(form);
    if (!input) {
      problems.forEach((p) => toast.error(p));
      return;
    }
    validate.mutate(input);
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[90vh] max-w-3xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{id ? "Edit coding problem" : "New coding problem"}</DialogTitle>
          <DialogDescription>
            Write the statement, a reference solution and test inputs. The server runs your
            reference solution in the sandbox to produce every expected output.
          </DialogDescription>
        </DialogHeader>

        {problemId && existing.isLoading ? (
          <Skeleton className="h-64 w-full" />
        ) : (
          <div className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-[1fr_10rem]">
              <div className="space-y-1">
                <Label htmlFor="pa-title">Title</Label>
                <Input
                  id="pa-title"
                  value={form.title}
                  onChange={(e) => set("title", e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="pa-diff">Difficulty</Label>
                <select
                  id="pa-diff"
                  value={form.difficulty}
                  onChange={(e) => set("difficulty", e.target.value as FormState["difficulty"])}
                  className="h-10 w-full rounded-md border border-input bg-background px-2 text-sm"
                >
                  <option value="">—</option>
                  <option>Easy</option>
                  <option>Medium</option>
                  <option>Hard</option>
                </select>
              </div>
            </div>

            <div className="space-y-1">
              <Label htmlFor="pa-statement">Statement (HTML)</Label>
              <Textarea
                id="pa-statement"
                rows={5}
                value={form.statementHtml}
                onChange={(e) => set("statementHtml", e.target.value)}
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="pa-constraints">Constraints (HTML, optional)</Label>
              <Textarea
                id="pa-constraints"
                rows={2}
                value={form.constraintsHtml}
                onChange={(e) => set("constraintsHtml", e.target.value)}
              />
            </div>

            <div className="grid gap-3 sm:grid-cols-4">
              <div className="space-y-1">
                <Label htmlFor="pa-fn">Function name</Label>
                <Input
                  id="pa-fn"
                  placeholder="twoSum"
                  value={form.functionName}
                  onChange={(e) => set("functionName", e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="pa-params">Parameters</Label>
                <Input
                  id="pa-params"
                  placeholder="nums, target"
                  value={form.paramsText}
                  onChange={(e) => set("paramsText", e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="pa-time">Time / case (ms)</Label>
                <Input
                  id="pa-time"
                  type="number"
                  placeholder="2000"
                  value={form.timeLimitMs}
                  onChange={(e) => set("timeLimitMs", e.target.value)}
                />
              </div>
              <div className="space-y-1">
                <Label htmlFor="pa-mem">Memory (MB)</Label>
                <Input
                  id="pa-mem"
                  type="number"
                  placeholder="512"
                  value={form.memoryMb}
                  onChange={(e) => set("memoryMb", e.target.value)}
                />
              </div>
            </div>
            <label className="flex items-center gap-2 text-sm">
              <Switch
                checked={form.compare === "unordered"}
                onCheckedChange={(v) => set("compare", v ? "unordered" : "exact")}
              />
              Accept answers in any order (for "return in any order" problems)
            </label>

            <div className="space-y-1">
              <Label>Reference solution</Label>
              <p className="text-xs text-muted-foreground">
                Python is required (name the function in snake_case, e.g. two_sum). Other languages
                are optional; every one you add must produce the same outputs.
              </p>
              <CodeEditor
                languages={LANGUAGES}
                language={lang}
                value={form.solutions[lang] ?? ""}
                onChange={(code) => set("solutions", { ...form.solutions, [lang]: code })}
                onLanguageChange={(l) => setLang(l as ReferenceLanguage)}
              />
            </div>

            <div className="space-y-2">
              <div className="flex items-center justify-between">
                <Label>Test inputs</Label>
                <span className="text-xs text-muted-foreground">
                  8+ cases, 2–3 visible, 3+ hidden. Visible examples usually weigh 0.
                </span>
              </div>
              <div className="space-y-1.5">
                {form.tests.map((t, i) => (
                  <div key={i} className="flex items-center gap-2">
                    <span className="w-6 text-right text-xs text-muted-foreground">{i + 1}</span>
                    <Input
                      className="flex-1 font-mono text-xs"
                      placeholder="[[2,7,11,15], 9]"
                      value={t.argsText}
                      onChange={(e) => setTest(i, { argsText: e.target.value })}
                      aria-label={`Test ${i + 1} arguments`}
                    />
                    <label className="flex items-center gap-1.5 text-xs">
                      <Switch
                        checked={t.isVisible}
                        onCheckedChange={(v) => setTest(i, { isVisible: v, weight: v ? 0 : 1 })}
                        aria-label={`Test ${i + 1} visible`}
                      />
                      Visible
                    </label>
                    <Input
                      type="number"
                      min={0}
                      max={100}
                      step="any"
                      className="w-20 text-xs"
                      value={t.weight}
                      onChange={(e) => setTest(i, { weight: Number(e.target.value) || 0 })}
                      aria-label={`Test ${i + 1} weight`}
                    />
                    <Button
                      variant="ghost"
                      size="icon"
                      className="h-8 w-8"
                      onClick={() =>
                        set(
                          "tests",
                          form.tests.filter((_, j) => j !== i),
                        )
                      }
                      aria-label={`Remove test ${i + 1}`}
                    >
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  </div>
                ))}
              </div>
              <Button
                variant="outline"
                size="sm"
                onClick={() =>
                  set("tests", [...form.tests, { argsText: "", isVisible: false, weight: 1 }])
                }
              >
                <Plus className="mr-1 h-3.5 w-3.5" /> Add test
              </Button>
            </div>

            {report && <ValidationReportView report={report} />}
          </div>
        )}

        <DialogFooter className="items-center gap-2">
          {id && existing.data?.clonedFrom && (
            <Badge variant="outline" className="mr-auto text-[10px]">
              Copy of {existing.data.clonedFrom}
            </Badge>
          )}
          <Button variant="outline" onClick={() => onOpenChange(false)}>
            Close
          </Button>
          <Button onClick={onValidate} disabled={validate.isPending}>
            {validate.isPending && <Loader2 className="mr-1.5 h-4 w-4 animate-spin" />}
            Validate
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
