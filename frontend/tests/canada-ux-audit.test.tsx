import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { apiClient, type JobSummary } from "../src/api/client";
import { App } from "../src/App";
import { JobCard } from "../src/components/JobCard";
import { summarizeLocations } from "../src/utils/locations";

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
});

describe("Canada early-career landing view and toggle", () => {
  it("communicates Canada-first students & new grads pitch and allows toggling between Early-Career Canada and All Roles", async () => {
    mockAppApis([multiLocationJob]);
    window.history.replaceState(null, "", "/jobs");
    render(<App />);

    await screen.findByRole("button", { name: /View details for Software Engineer/ });

    expect(screen.getByText(/Canada-first for students & new grads/i)).toBeInTheDocument();
    expect(screen.getByTestId("landing-scope-indicator")).toHaveTextContent(
      /All roles · Ranked Canada-first by freshness/i
    );
    expect(screen.getByRole("combobox", { name: "Sort jobs" })).toHaveDisplayValue(
      "Recommended (Canada-first)"
    );

    const earlyBtn = screen.getByRole("button", { name: "Early-Career Canada" });
    const allBtn = screen.getByRole("button", { name: "All Roles" });
    expect(allBtn).toHaveAttribute("aria-pressed", "true");
    expect(earlyBtn).toHaveAttribute("aria-pressed", "false");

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
    expect(screen.getByTestId("landing-scope-indicator")).toHaveTextContent(
      /Showing Canadian internships, co-ops & entry-level roles/i
    );
    expect(new URLSearchParams(window.location.search).get("country")).toBe("Canada");
    expect(new URLSearchParams(window.location.search).get("exp")).toBe("internship,entry");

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
    expect(window.location.search).toBe("");
  });
});
