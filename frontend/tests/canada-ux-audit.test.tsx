import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import path from "node:path";
import { apiClient, type JobDetail, type JobSummary } from "../src/api/client";
import { App } from "../src/App";
import { JobCard } from "../src/components/JobCard";
import { JobDetailContent } from "../src/components/JobDetailContent";
import { JobDetailModal } from "../src/components/JobDetailModal";
import { summarizeLocations } from "../src/utils/locations";
import { readCss } from "./cssTokens";

const multiLocationJob: JobSummary = {
  job_id: "tr:multi-1",
  title: "Software Engineer",
  company: "Thomson Reuters",
  location: "Eagan, MN",
  country: "United States",
  workplace_type: "hybrid",
  role_type: "full_time",
  source_name: "workday",
  skills: ["TypeScript"],
  locations: [
    { location: "Eagan, MN", country: "United States" },
    { location: "Toronto, ON", country: "Canada" },
  ],
};

function mockAppApis(jobs: JobSummary[] = [multiLocationJob]) {
  vi.spyOn(apiClient, "getOverview").mockResolvedValue({
    total_postings: jobs.length,
    total_companies: 1,
    total_locations: 2,
    total_skills: 1,
  });
  vi.spyOn(apiClient, "getCountries").mockResolvedValue([]);
  vi.spyOn(apiClient, "getSkills").mockResolvedValue([]);
  vi.spyOn(apiClient, "getRoleStats").mockResolvedValue([]);
  vi.spyOn(apiClient, "getWorkplaceStats").mockResolvedValue([]);
  vi.spyOn(apiClient, "getCompanyStats").mockResolvedValue([]);
  vi.spyOn(apiClient, "getCompanies").mockResolvedValue([]);
  vi.spyOn(apiClient, "getSourceStatus").mockResolvedValue([]);
  vi.spyOn(apiClient, "getJobFilters").mockResolvedValue({
    countries: ["Canada", "United States"],
    companies: ["Thomson Reuters"],
    skills: ["TypeScript"],
    workplace_types: ["hybrid"],
    locations: ["Toronto (GTA)", "Vancouver"],
  });
  vi.spyOn(apiClient, "getJobs").mockResolvedValue({
    total: jobs.length,
    limit: 20,
    offset: 0,
    jobs,
  });
}

beforeEach(() => {
  vi.stubEnv("DEV", false);
  window.matchMedia = vi.fn(() => ({
    matches: false,
    media: "",
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  })) as unknown as typeof window.matchMedia;
});

afterEach(() => vi.restoreAllMocks());

describe("Multi-location card location priority", () => {
  it("leads with Toronto, ON when preferredCountries is Canada even if primary job.country is United States", () => {
    const { container } = render(
      <JobCard job={multiLocationJob} onClick={() => {}} preferredCountries={["Canada"]} />
    );
    expect(container.querySelector(".meta-location")?.textContent).toBe(
      "Toronto, ON, Canada +1 location"
    );
  });

  it("leads with Toronto, ON when preferredCountries is Canada even if job.country is already Canada", () => {
    const canadaTaggedUsFirst: JobSummary = {
      ...multiLocationJob,
      country: "Canada",
    };
    const { container } = render(
      <JobCard job={canadaTaggedUsFirst} onClick={() => {}} preferredCountries={["Canada"]} />
    );
    expect(container.querySelector(".meta-location")?.textContent).toBe(
      "Toronto, ON, Canada +1 location"
    );
  });

  it("prioritizes Canadian city/metro or province filters without requiring preferredCountries", () => {
    const vancouverAndToronto: JobSummary = {
      ...multiLocationJob,
      location: "Eagan, MN",
      country: "United States",
      locations: [
        { location: "Eagan, MN", country: "United States" },
        { location: "Vancouver, BC", country: "Canada" },
        { location: "Toronto, ON", country: "Canada" },
      ],
    };

    const byTorontoMetro = summarizeLocations(vancouverAndToronto, {
      locations: ["Toronto (GTA)"],
    });
    expect(byTorontoMetro.primary).toBe("Toronto, ON, Canada");
    expect(byTorontoMetro.all).toEqual([
      "Toronto, ON, Canada",
      "Vancouver, BC, Canada",
      "Eagan, MN",
    ]);

    const byProvince = summarizeLocations(multiLocationJob, { locations: ["Ontario"] });
    expect(byProvince.primary).toBe("Toronto, ON, Canada");

    const byProvinceCode = summarizeLocations(multiLocationJob, { locations: ["ON"] });
    expect(byProvinceCode.primary).toBe("Toronto, ON, Canada");
  });

  it("splits delimited multi-country location strings and prioritizes the filtered country", () => {
    const delimitedOnly: JobSummary = {
      ...multiLocationJob,
      location: "Eagan, MN; Toronto, ON",
      country: "Canada",
      locations: undefined,
    };
    const summary = summarizeLocations(delimitedOnly, { countries: ["Canada"] });
    expect(summary.primary).toBe("Toronto, ON, Canada");
    expect(summary.all).toEqual(["Toronto, ON, Canada", "Eagan, MN"]);
  });

  it("leads with Eagan, MN when filtering by United States", () => {
    const { container } = render(
      <JobCard
        job={multiLocationJob}
        onClick={() => {}}
        preferredCountries={["United States"]}
      />
    );
    expect(container.querySelector(".meta-location")?.textContent).toBe(
      "Eagan, MN +1 location"
    );
  });

  it("prioritizes Toronto, ON in JobExplorer when filtering by Canada or Toronto (GTA)", async () => {
    mockAppApis([multiLocationJob]);
    window.history.replaceState(null, "", "/jobs?country=Canada&sort=newest");
    render(<App />);
    await screen.findByRole("button", { name: /View details for Software Engineer/ });
    expect(document.querySelector(".meta-location")?.textContent).toBe(
      "Toronto, ON, Canada +1 location"
    );

    await userEvent.selectOptions(
      screen.getByRole("combobox", { name: "Location" }),
      "location:Toronto (GTA)"
    );
    await waitFor(() =>
      expect(document.querySelector(".meta-location")?.textContent).toBe(
        "Toronto, ON, Canada +1 location"
      )
    );
  });

  it.each([
    {
      raw: "Los Angeles, CA; Toronto, ON",
      expectedSecondary: "Los Angeles, CA",
      forbidden: /Los Angeles,\s*Canada/i,
    },
    {
      raw: "Remote - US; Toronto, ON",
      expectedSecondary: "US · Remote",
      forbidden: /US,\s*Canada/i,
    },
  ])(
    "parses multi-segment $raw independently across card, desktop pane, and mobile modal when locations is []",
    async ({ raw, expectedSecondary, forbidden }) => {
      const job: JobSummary = {
        ...multiLocationJob,
        job_id: `multi:${raw}`,
        location: raw,
        country: "Canada",
        locations: [],
      };
      const detail: JobDetail = {
        ...job,
        description: "<p>Role details</p>",
        company_apply_url: "https://example.com/apply",
      };
      vi.spyOn(apiClient, "getJob").mockResolvedValue(detail);

      // 1. JobCard
      const { container } = render(
        <JobCard job={job} onClick={() => {}} preferredCountries={["Canada"]} />
      );
      const cardLoc = container.querySelector(".meta-location");
      expect(cardLoc?.textContent).toBe("Toronto, ON, Canada +1 location");
      expect(cardLoc?.getAttribute("title")).not.toMatch(forbidden);
      expect(cardLoc?.getAttribute("title")).toContain("Toronto, ON, Canada");

      // 2. Desktop detail pane
      const paneView = render(
        <JobDetailContent
          jobId={job.job_id}
          variant="pane"
          preview={job}
          preferredCountries={["Canada"]}
          onClose={() => {}}
        />
      );
      await waitFor(() =>
        expect(paneView.container.querySelector(".job-detail-location-primary")?.textContent).toBe(
          "Toronto, ON, Canada"
        )
      );
      await userEvent.click(within(paneView.container).getByRole("button", { name: "+1 location" }));
      const paneList = within(paneView.container).getByRole("list", {
        name: "Additional locations",
      });
      expect(paneList.textContent).toContain(expectedSecondary);
      expect(paneList.textContent).not.toMatch(forbidden);
      paneView.unmount();

      // 3. Mobile modal
      render(
        <JobDetailModal
          jobId={job.job_id}
          preferredCountries={["Canada"]}
          onClose={() => {}}
        />
      );
      const dialog = await screen.findByRole("dialog");
      await waitFor(() =>
        expect(dialog.querySelector(".job-detail-location-primary")?.textContent).toBe(
          "Toronto, ON, Canada"
        )
      );
      await userEvent.click(within(dialog).getByRole("button", { name: "+1 location" }));
      const modalList = within(dialog).getByRole("list", { name: "Additional locations" });
      expect(modalList.textContent).toContain(expectedSecondary);
      expect(modalList.textContent).not.toMatch(forbidden);
    }
  );

  it("honors structured country values so US Vancouver is not overridden to Canada", () => {
    const structured: JobSummary = {
      ...multiLocationJob,
      location: "Vancouver",
      country: "United States",
      locations: [
        { location: "Vancouver", country: "United States" },
        { location: "Toronto, ON", country: "Canada" },
      ],
    };
    const summary = summarizeLocations(structured, { countries: ["Canada"] });
    expect(summary.all).toEqual(["Toronto, ON, Canada", "Vancouver"]);
  });

  it("ignores inherited Object.prototype property names in metro location filters without crashing", () => {
    const preferredLocations = ["constructor", "toString", "valueOf", "__proto__"];
    expect(() =>
      summarizeLocations(multiLocationJob, { locations: preferredLocations })
    ).not.toThrow();
    const { container } = render(
      <JobCard
        job={multiLocationJob}
        onClick={() => {}}
        preferredLocations={preferredLocations}
      />
    );
    expect(container.querySelector(".meta-location")?.textContent).toBe("Eagan, MN +1 location");
  });
});

describe("Canada early-career landing view and toggle", () => {
  it("defaults to Early-Career Canada, shows its job count at the top, and allows toggling to All Roles", async () => {
    mockAppApis([multiLocationJob]);
    window.history.replaceState(null, "", "/jobs");
    render(<App />);

    await screen.findByRole("button", { name: /View details for Software Engineer/ });

    expect(screen.getByText(/Canada-first for students & new grads/i)).toBeInTheDocument();
    expect(screen.getByTestId("early-career-count")).toHaveTextContent("1 early-career Canada job");
    expect(screen.getByTestId("landing-scope-indicator")).toHaveTextContent(
      /Showing Canadian internships, co-ops & entry-level roles/i
    );
    expect(screen.getByRole("combobox", { name: "Sort jobs" })).toHaveDisplayValue(
      "Recommended (Canada-first)"
    );
    expect(apiClient.getJobs).toHaveBeenLastCalledWith(
      expect.objectContaining({
        country: ["Canada"],
        experience_level: ["internship", "entry"],
      }),
      expect.any(AbortSignal)
    );

    const earlyBtn = screen.getByRole("button", { name: "Early-Career Canada" });
    const allBtn = screen.getByRole("button", { name: "All Roles" });
    expect(earlyBtn).toHaveAttribute("aria-pressed", "true");
    expect(allBtn).toHaveAttribute("aria-pressed", "false");
    expect(window.location.search).toBe("");

    await userEvent.click(allBtn);
    await waitFor(() =>
      expect(apiClient.getJobs).toHaveBeenLastCalledWith(
        expect.objectContaining({
          country: undefined,
          experience_level: undefined,
        }),
        expect.any(AbortSignal)
      )
    );
    expect(allBtn).toHaveAttribute("aria-pressed", "true");
    expect(earlyBtn).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByTestId("landing-scope-indicator")).toHaveTextContent(
      /All roles · Ranked Canada-first by freshness/i
    );
    expect(screen.getByTestId("early-career-count")).toHaveTextContent("1 early-career Canada job");
    expect(window.location.search).toBe("?view=all");

    await userEvent.click(earlyBtn);
    await waitFor(() =>
      expect(apiClient.getJobs).toHaveBeenLastCalledWith(
        expect.objectContaining({
          country: ["Canada"],
          experience_level: ["internship", "entry"],
        }),
        expect.any(AbortSignal)
      )
    );
    expect(earlyBtn).toHaveAttribute("aria-pressed", "true");
    expect(allBtn).toHaveAttribute("aria-pressed", "false");
    expect(window.location.search).toBe("");
  });

  it("treats term=summer as non-preset, makes active preset clicks no-ops, and restores state on Back", async () => {
    mockAppApis([multiLocationJob]);
    window.history.replaceState(null, "", "/jobs?term=summer");
    render(<App />);

    await screen.findByRole("button", { name: /View details for Software Engineer/ });
    await waitFor(() =>
      expect(apiClient.getJobs).toHaveBeenLastCalledWith(
        expect.objectContaining({ term: ["summer"] }),
        expect.any(AbortSignal)
      )
    );

    const earlyBtn = screen.getByRole("button", { name: "Early-Career Canada" });
    const allBtn = screen.getByRole("button", { name: "All Roles" });
    expect(allBtn).toHaveAttribute("aria-pressed", "false");
    expect(earlyBtn).toHaveAttribute("aria-pressed", "false");

    // Clicking All Roles from ?term=summer clears term and updates URL/API
    await userEvent.click(allBtn);
    await waitFor(() =>
      expect(apiClient.getJobs).toHaveBeenLastCalledWith(
        expect.objectContaining({ term: undefined }),
        expect.any(AbortSignal)
      )
    );
    expect(window.location.search).toBe("?view=all");
    expect(allBtn).toHaveAttribute("aria-pressed", "true");

    // Clicking All Roles again while already active is a strict no-op
    const historyLenAfterAll = window.history.length;
    const callsAfterAll = vi.mocked(apiClient.getJobs).mock.calls.length;
    await userEvent.click(allBtn);
    expect(window.history.length).toBe(historyLenAfterAll);
    expect(vi.mocked(apiClient.getJobs).mock.calls.length).toBe(callsAfterAll);
    expect(allBtn).toHaveAttribute("aria-pressed", "true");

    // Clicking Early-Career Canada updates state, and a repeat click is a no-op
    await userEvent.click(earlyBtn);
    await waitFor(() => expect(earlyBtn).toHaveAttribute("aria-pressed", "true"));
    expect(window.location.search).toBe("");
    const historyLenAfterEarly = window.history.length;
    const callsAfterEarly = vi.mocked(apiClient.getJobs).mock.calls.length;
    await userEvent.click(earlyBtn);
    expect(window.history.length).toBe(historyLenAfterEarly);
    expect(vi.mocked(apiClient.getJobs).mock.calls.length).toBe(callsAfterEarly);

    // Back returns to /jobs?view=all (All Roles active), then back again to /jobs?term=summer (neither active)
    await act(async () => {
      window.history.back();
      await new Promise((r) => setTimeout(r, 25));
    });
    await waitFor(() => expect(allBtn).toHaveAttribute("aria-pressed", "true"));
    expect(earlyBtn).toHaveAttribute("aria-pressed", "false");
    expect(window.location.search).toBe("?view=all");

    await act(async () => {
      window.history.back();
      await new Promise((r) => setTimeout(r, 25));
    });
    await waitFor(() => expect(allBtn).toHaveAttribute("aria-pressed", "false"));
    expect(earlyBtn).toHaveAttribute("aria-pressed", "false");
    expect(new URLSearchParams(window.location.search).get("term")).toBe("summer");
    expect(apiClient.getJobs).toHaveBeenLastCalledWith(
      expect.objectContaining({ term: ["summer"] }),
      expect.any(AbortSignal)
    );
  });

  it("shows skeleton rows instead of Loading jobs text while fetching", async () => {
    mockAppApis([multiLocationJob]);
    let resolveJobs!: (value: { total: number; limit: number; offset: number; jobs: JobSummary[] }) => void;
    vi.spyOn(apiClient, "getJobs").mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveJobs = resolve;
        })
    );

    window.history.replaceState(null, "", "/jobs");
    render(<App />);

    const skeleton = screen.getByTestId("job-list-skeleton");
    expect(skeleton).toBeInTheDocument();
    expect(skeleton.querySelectorAll(".job-card-skeleton").length).toBe(6);
    expect(screen.queryByText(/Loading jobs/i)).not.toBeInTheDocument();

    await act(async () => {
      resolveJobs({ total: 1, limit: 20, offset: 0, jobs: [multiLocationJob] });
    });

    await screen.findByRole("button", { name: /View details for Software Engineer/ });
    expect(screen.queryByTestId("job-list-skeleton")).not.toBeInTheDocument();
  });
});

describe("Role scope toggle contrast compliance", () => {
  const css = readCss(path.resolve(__dirname, "..", "src", "index.css"));
  const hex = (h: string) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
  const lum = (rgb: number[]) => {
    const [r, g, b] = rgb
      .map((v) => v / 255)
      .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (a: number[], b: number[]) => {
    const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
  };
  const getToken = (blockPattern: RegExp, token: string) => {
    const block = css.match(blockPattern)?.[1] ?? "";
    return block.match(new RegExp(`--${token}:\\s*(#[0-9a-f]{6})`, "i"))?.[1] ?? "";
  };
  const resolveColor = (selector: string, themeBlock: RegExp) => {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const body = css.match(new RegExp(`${escaped}\\s*\\{([^}]*)\\}`))?.[1] ?? "";
    const match = body.match(/(?<![-\w])color:\s*(#[0-9a-f]{6}|var\(--([\w-]+)\))/i);
    if (!match) return "";
    return match[2] ? getToken(themeBlock, match[2]) : match[1];
  };

  it("meets WCAG AA (>= 4.5:1) for inactive and active toggle button text in light and dark themes", () => {
    const lightRoot = /:root\s*\{([^}]*)\}/;
    const darkRoot = /\[data-theme="dark"\]\s*\{([^}]*)\}/;

    const lightBgRaised = getToken(lightRoot, "bg-raised");
    const lightBgCard = getToken(lightRoot, "bg-card");
    const lightInactiveFg = resolveColor(".role-scope-btn", lightRoot);
    const lightActiveFg = resolveColor(".role-scope-btn.is-active", lightRoot);

    expect(ratio(hex(lightInactiveFg), hex(lightBgRaised))).toBeGreaterThanOrEqual(4.5);
    expect(ratio(hex(lightActiveFg), hex(lightBgCard))).toBeGreaterThanOrEqual(4.5);

    const darkBgRaised = getToken(darkRoot, "bg-raised");
    const darkInactiveFg = resolveColor('[data-theme="dark"] .role-scope-btn', darkRoot);
    expect(ratio(hex(darkInactiveFg), hex(darkBgRaised))).toBeGreaterThanOrEqual(4.5);
  });
});
