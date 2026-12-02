import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Check, Copy, Pencil, Plus, Search } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { useDebouncedValue } from "@/hooks/use-debounced-value";
import { companyAssessmentService } from "@/services/api/company/assessment";
import { ProblemAuthoringDialog } from "./ProblemAuthoringDialog";

const DIFF_STYLE: Record<string, string> = {
  Easy: "border-success/40 bg-success/10 text-success",
  Medium: "border-amber-400/50 bg-amber-50 text-amber-700 dark:bg-amber-950/30 dark:text-amber-400",
  Hard: "border-destructive/30 bg-destructive/5 text-destructive",
};

const STATUS_STYLE: Record<string, string> = {
  draft: "border-border text-muted-foreground",
  rejected: "border-destructive/30 bg-destructive/5 text-destructive",
};

/** Searchable list of the platform's validated problems plus the company's own
 *  (drafts and rejected ones shown, but only validated problems can be added). */
export function ProblemPicker({
  chosen,
  onAdd,
}: {
  chosen: Set<string>;
  onAdd: (p: { id: string; title: string }) => void;
}) {
  const [q, setQ] = useState("");
  const [difficulty, setDifficulty] = useState<string>("");
  const debounced = useDebouncedValue(q, 250);
  const qc = useQueryClient();
  const [authoring, setAuthoring] = useState<{ open: boolean; id: string | null }>({
    open: false,
    id: null,
  });

  const { data, isLoading } = useQuery({
    queryKey: ["company-oa-problems", debounced, difficulty],
    queryFn: () =>
      companyAssessmentService.listProblems({
        q: debounced || undefined,
        difficulty: difficulty || undefined,
        includeDrafts: true,
      }),
  });

  const clone = useMutation({
    mutationFn: (id: string) => companyAssessmentService.cloneProblem(id),
    onSuccess: (p) => {
      qc.invalidateQueries({ queryKey: ["company-oa-problems"] });
      toast.success("Copied. Add a reference solution and validate it to use it.");
      setAuthoring({ open: true, id: p.id });
    },
    onError: (e) => toast.error(e instanceof Error ? e.message : "Couldn't copy the problem."),
  });

  return (
    <div className="space-y-2 rounded-md border border-border p-3">
      <div className="flex flex-wrap items-center gap-2">
        <div className="relative min-w-[12rem] flex-1">
          <Search className="absolute left-2.5 top-2.5 h-4 w-4 text-muted-foreground" />
          <Input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Search problems…"
            className="pl-8"
            aria-label="Search problems"
          />
        </div>
        <Button
          size="sm"
          variant="outline"
          className="h-8 text-xs"
          onClick={() => setAuthoring({ open: true, id: null })}
        >
          <Plus className="mr-1 h-3.5 w-3.5" /> New problem
        </Button>
        {["", "Easy", "Medium", "Hard"].map((d) => (
          <button
            key={d || "all"}
            onClick={() => setDifficulty(d)}
            className={
              "rounded-md border px-2.5 py-1.5 text-xs " +
              (difficulty === d
                ? "border-primary bg-primary/10 text-primary"
                : "border-border hover:bg-muted")
            }
          >
            {d || "All"}
          </button>
        ))}
      </div>
      <div className="max-h-56 space-y-1 overflow-y-auto">
        {isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : (data ?? []).length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">
            No problems match. Write your own with "New problem", or run the import (see backend
            README) if the library is empty.
          </p>
        ) : (
          (data ?? []).map((p) => {
            const picked = chosen.has(p.id);
            const usable = p.status === "validated";
            return (
              <div
                key={p.id}
                className="flex items-center gap-2 rounded px-2 py-1.5 hover:bg-muted/50"
              >
                <span className="min-w-0 flex-1 truncate text-sm">{p.title}</span>
                {p.owner === "company" && (
                  <Badge
                    variant="outline"
                    className={
                      "text-[10px] " + (STATUS_STYLE[p.status] ?? "border-primary/30 text-primary")
                    }
                  >
                    {p.status === "validated" ? "Yours" : p.status}
                  </Badge>
                )}
                {p.difficulty && (
                  <Badge variant="outline" className={"text-[10px] " + DIFF_STYLE[p.difficulty]}>
                    {p.difficulty}
                  </Badge>
                )}
                {p.owner === "company" && (
                  <Button
                    size="sm"
                    variant="ghost"
                    className="h-7 px-2"
                    onClick={() => setAuthoring({ open: true, id: p.id })}
                    aria-label={`Edit ${p.title}`}
                  >
                    <Pencil className="h-3.5 w-3.5" />
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="ghost"
                  className="h-7 px-2"
                  disabled={clone.isPending}
                  onClick={() => clone.mutate(p.id)}
                  aria-label={`Copy ${p.title}`}
                  title="Make an editable copy"
                >
                  <Copy className="h-3.5 w-3.5" />
                </Button>
                <Button
                  size="sm"
                  variant={picked ? "secondary" : "outline"}
                  className="h-7 px-2 text-xs"
                  disabled={picked || !usable}
                  title={usable ? undefined : "Validate this problem before adding it"}
                  onClick={() => onAdd({ id: p.id, title: p.title })}
                >
                  {picked ? <Check className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />}
                </Button>
              </div>
            );
          })
        )}
      </div>
      <ProblemAuthoringDialog
        open={authoring.open}
        problemId={authoring.id}
        onOpenChange={(o) => setAuthoring((a) => ({ ...a, open: o }))}
      />
    </div>
  );
}
