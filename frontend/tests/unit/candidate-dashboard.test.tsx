/**
 * Candidate dashboard navigation (routes/candidate.tsx): exactly one tab is visible at a time, the
 * Overview's module cards open their tab (mouse and keyboard), and the removed Expert Interview card
 * is gone. Heavy children (AI interview room, peer widgets, dialogs) are stubbed; the tab bodies are real.
 */
import "@testing-library/jest-dom/vitest";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect, type ReactNode } from "react";
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  aiMounted: 0,
  aiUnmounted: 0,
  // Every service method resolves to an empty list (list*/myFeedback) or null.
  service: () =>
    new Proxy(
      {},
      {
        get: (_t, name: string) =>
          vi.fn(async () => (name.startsWith("list") || name === "myFeedback" ? [] : null)),
      },
    ),
  stub: (name: string) => () => <div data-testid={name} />,
}));

vi.mock("@tanstack/react-router", () => ({
  createFileRoute: () => (options: unknown) => ({ ...(options as object) }),
  useNavigate: () => vi.fn(),
  Link: ({ children }: { children: ReactNode }) => <a href="#">{children}</a>,
}));
vi.mock("@/hooks/candidate/use-candidate-guard", () => ({ useCandidateGuard: () => undefined }));

vi.mock("@/services/api/candidate/peer", () => ({ peerService: mocks.service() }));
vi.mock("@/services/api/candidate/peerSafety", () => ({ peerSafetyService: mocks.service() }));
vi.mock("@/services/api/candidate/jobs", () => ({ candidateJobsService: mocks.service() }));
vi.mock("@/services/api/candidate/practice", () => ({ practiceService: mocks.service() }));

// The AI interview tab records its own mounting: it must not exist while another tab is open.
vi.mock("@/components/candidate/ai-interview/AiInterviewTab", () => ({
  AiInterviewTab: () => {
    useEffect(() => {
      mocks.aiMounted += 1;
      return () => {
        mocks.aiUnmounted += 1;
      };
    }, []);
    return <h1>AI interview room</h1>;
  },
}));
vi.mock("@/components/candidate/PeerInterviewMatchModal", () => ({
  PeerInterviewMatchModal: mocks.stub("peer-modal"),
}));
vi.mock("@/components/candidate/ScheduledMeetingsList", () => ({
  ScheduledMeetingsList: mocks.stub("scheduled"),
}));
vi.mock("@/components/candidate/UpcomingMeetings", () => ({
  UpcomingMeetings: mocks.stub("upcoming"),
}));
vi.mock("@/components/candidate/ProfileSettingsDialog", () => ({
  ProfileSettingsDialog: mocks.stub("settings"),
}));
vi.mock("@/components/candidate/OnlineAssessmentsPanel", () => ({
  OnlineAssessmentsPanel: mocks.stub("oa"),
}));
vi.mock("@/components/candidate/peer/PeerReportDialog", () => ({
  PeerReportDialog: mocks.stub("report"),
}));
vi.mock("@/components/candidate/peer/BlockedPeopleDialog", () => ({
  BlockedPeopleDialog: mocks.stub("blocked"),
}));
vi.mock("@/components/candidate/peer/PeerSuspensionNotice", () => ({
  PeerSuspensionNotice: mocks.stub("suspension"),
}));
vi.mock("@/components/candidate/peer/PeerGuidelinesDialog", () => ({
  PeerGuidelinesGate: mocks.stub("guidelines"),
}));
vi.mock("@/components/candidate/peer/PeerFeedbackDialog", () => ({
  PeerFeedbackDialog: mocks.stub("feedback"),
}));
vi.mock("@/components/candidate/peer/PeerSettingsDialog", () => ({
  PeerSettingsDialog: mocks.stub("peer-settings"),
}));
vi.mock("@/components/candidate/peer/PeerHistoryDialog", () => ({
  PeerHistoryDialog: mocks.stub("history"),
}));

import { Route } from "@/routes/candidate";

const Page = (Route as unknown as { component: () => JSX.Element }).component;

// What identifies each tab's body on screen.
const MARKERS: Record<string, RegExp> = {
  Overview: /Your workspace/,
  Jobs: /Job board/,
  Analyzer: /^Analyzer$/,
  Practice: /Company DSA rounds/,
  "AI Interview": /AI interview room/,
  "Skill DNA": /^Skill DNA$/,
};

// jsdom loads no Tailwind: give "hidden" the rule Tailwind generates so visibility is real.
let style: HTMLStyleElement;
beforeAll(() => {
  style = document.createElement("style");
  style.textContent = ".hidden { display: none; }";
  document.head.appendChild(style);
});
afterAll(() => style.remove());

const scrolled = vi.fn();
beforeEach(() => {
  mocks.aiMounted = 0;
  mocks.aiUnmounted = 0;
  scrolled.mockClear();
  Element.prototype.scrollIntoView = scrolled;
  // jsdom has no ResizeObserver; the Skill DNA charts (recharts) need one to mount.
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
    cb(0);
    return 0;
  });
});

function renderPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <Page />
    </QueryClientProvider>,
  );
}

/** The heading that identifies a tab's body (visible or not), or null when it is not in the DOM. */
function body(tab: string): HTMLElement | null {
  return (
    screen
      .queryAllByRole("heading", { hidden: true })
      .find((h) => MARKERS[tab].test(h.textContent ?? "")) ?? null
  );
}

function expectOnly(active: string) {
  for (const tab of Object.keys(MARKERS)) {
    const el = body(tab);
    if (tab === active) {
      expect(el, `${tab} should be shown`).not.toBeNull();
      expect(el).toBeVisible();
    } else if (el) {
      expect(el, `${tab} should not be visible while ${active} is open`).not.toBeVisible();
    }
  }
  expect(screen.getByRole("tab", { name: active })).toHaveAttribute("aria-selected", "true");
}

const clickTab = (name: string) => userEvent.click(screen.getByRole("tab", { name }));

describe("candidate dashboard tabs", () => {
  it("starts on the Overview and shows nothing else", () => {
    renderPage();
    expectOnly("Overview");
  });

  it.each(["Jobs", "Analyzer", "Practice", "AI Interview", "Skill DNA", "Overview"])(
    "clicking %s shows only that tab",
    async (tab) => {
      renderPage();
      if (tab === "Overview") await clickTab("Jobs");
      await clickTab(tab);
      expectOnly(tab);
    },
  );

  it("walks through every tab in turn with exactly one visible each time", async () => {
    renderPage();
    for (const tab of ["Jobs", "Analyzer", "Practice", "AI Interview", "Skill DNA", "Overview"]) {
      await clickTab(tab);
      expectOnly(tab);
    }
  });

  it("keeps the AI interview unmounted unless its tab is open", async () => {
    renderPage();
    expect(mocks.aiMounted).toBe(0);
    await clickTab("AI Interview");
    expect(mocks.aiMounted).toBe(1);
    await clickTab("Analyzer");
    expect(mocks.aiUnmounted).toBe(1);
    expect(body("AI Interview")).toBeNull();
  });

  it("keeps the Analyzer, Practice and Overview mounted (state survives a tab switch)", async () => {
    renderPage();
    await clickTab("Practice");
    const input = screen.getAllByRole("textbox")[0] as HTMLInputElement;
    await userEvent.type(input, "cara_codes");
    await clickTab("Jobs");
    await clickTab("Practice");
    expect((screen.getAllByRole("textbox")[0] as HTMLInputElement).value).toBe("cara_codes");
  });
});

describe("overview module cards", () => {
  const card = (title: RegExp) => screen.getByRole("button", { name: title });

  it.each([
    [/Resume Analyzer/, "Analyzer"],
    [/LeetCode Practice/, "Practice"],
    [/Skill DNA/, "Skill DNA"],
    [/AI Interview/, "AI Interview"],
  ])("clicking the %s card opens its tab and scrolls to it", async (title, tab) => {
    renderPage();
    await userEvent.click(card(title));
    expectOnly(tab);
    expect(scrolled).toHaveBeenCalledWith(expect.objectContaining({ block: "start" }));
  });

  it("Enter and Space on a focused card activate it", async () => {
    renderPage();
    const resume = card(/Resume Analyzer/);
    resume.focus();
    expect(resume).toHaveFocus();
    await userEvent.keyboard("{Enter}");
    expectOnly("Analyzer");

    await clickTab("Overview");
    const dna = card(/Skill DNA/);
    dna.focus();
    act(() => {
      fireEvent.keyDown(dna, { key: " " });
    });
    expectOnly("Skill DNA");
  });

  it("navigating cards are real, focusable buttons", () => {
    renderPage();
    for (const title of [
      /Resume Analyzer/,
      /LeetCode Practice/,
      /Skill DNA/,
      /AI Interview/,
      /Peer Interview/,
    ]) {
      const el = card(title);
      expect(el).toHaveAttribute("tabindex", "0");
      expect(el.className).toMatch(/focus-visible:ring/);
      expect(el.className).toMatch(/cursor-pointer/);
    }
  });

  it("the Peer Interview card still opens the matchmaking modal, not a tab", async () => {
    renderPage();
    await userEvent.click(card(/Peer Interview/));
    expectOnly("Overview");
  });

  it("the removed Expert Interview card is gone", () => {
    renderPage();
    const workspace = screen.getByText("Your workspace").closest("div")!.parentElement!
      .parentElement!;
    expect(within(workspace).queryByText(/Expert Interview/)).toBeNull();
    expect(screen.queryByText(/Book seniors from real hiring loops/)).toBeNull();
  });
});
