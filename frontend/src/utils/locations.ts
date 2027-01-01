import { cleanLocationDisplay, splitOutsideParentheses } from "./formatters";

export interface LocationSource {
  location: string;
  country: string;
  locations?: { location: string; country: string; source_location?: string }[];
}

export interface LocationPreference {
  countries?: string[];
  locations?: string[];
}

const REGION_PREFIX = /^(?:AMER|NAMER|NA|EMEA|APAC|LATAM|APJ)\s*[-–—:]\s*/i;
const WORK_MODES = ["Remote", "Hybrid", "On-site"];

/** "745 THURLOW ST", "1 Yonge Street", "90 WESTERN PKY", "200 Bay Ave.": a number, a name and a street-type word, nothing else. */
const STREET_ADDRESS =
  /^\d+[A-Za-z]?(?:-\d+)?\s+(?:[\p{L}0-9.'’-]+\s+){0,4}(?:st|street|ave|avenue|rd|road|blvd|boulevard|dr|drive|way|lane|ln|hwy|highway|sq|square|pl|place|cres|crescent|ct|court|pky|pkwy|parkway|terrace|trail|cir|circle|plz|plaza|gate|close|walk|mews|xing|crossing|loop|pike)\.?(?:\s+(?:n|s|e|w|ne|nw|se|sw))?\.?$/iu;
const CANADIAN_CITY_PROVINCES: Record<string, string> = {
  bedford: "NS",
  halifax: "NS",
  dartmouth: "NS",
  toronto: "ON",
  ottawa: "ON",
  waterloo: "ON",
  kitchener: "ON",
  mississauga: "ON",
  markham: "ON",
  brampton: "ON",
  oakville: "ON",
  vancouver: "BC",
  burnaby: "BC",
  victoria: "BC",
  surrey: "BC",
  montreal: "QC",
  "montréal": "QC",
  laval: "QC",
  calgary: "AB",
  edmonton: "AB",
  winnipeg: "MB",
  saskatoon: "SK",
  regina: "SK",
  moncton: "NB",
  fredericton: "NB",
  "st. john's": "NL",
  charlottetown: "PE",
};
const LOWER_WORDS = new Set(["of", "de", "la", "le", "du", "des", "and", "the"]);
const KEEP_UPPER = /^(?:[A-Z]{1,3}|N?[A-Z]{2}\d?)$/;
const COUNTRY_ALIASES = [
  { name: "Canada", aliases: ["canada", "ca", "can"] },
  { name: "United States", aliases: ["united states", "united states of america", "usa", "us"] },
  { name: "United Kingdom", aliases: ["united kingdom", "uk", "gb", "gbr"] },
];
const US_STATE_NAMES = new Set("Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|District of Columbia|Florida|Georgia|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West Virginia|Wisconsin|Wyoming".toLowerCase().split("|"));
const US_STATES = new Set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split(" "));
const CANADIAN_PROVINCES: ReadonlyArray<[string, string[]]> = [
  ["on", ["on", "ontario"]],
  ["bc", ["bc", "british columbia"]],
  ["qc", ["qc", "quebec", "québec"]],
  ["ab", ["ab", "alberta"]],
  ["mb", ["mb", "manitoba"]],
  ["sk", ["sk", "saskatchewan"]],
  ["ns", ["ns", "nova scotia"]],
  ["nb", ["nb", "new brunswick"]],
  ["nl", ["nl", "newfoundland and labrador", "newfoundland"]],
  ["pe", ["pe", "pei", "prince edward island"]],
  ["yt", ["yt", "yukon"]],
  ["nt", ["nt", "northwest territories"]],
  ["nu", ["nu", "nunavut"]],
];
const CANADIAN_PROVINCE_CODES = new Set(CANADIAN_PROVINCES.map(([code]) => code.toUpperCase()));
const CANADIAN_PROVINCE_NAMES = new Set(CANADIAN_PROVINCES.flatMap(([, names]) => names.filter((n) => n.length > 3)));
const CANADIAN_METRO_PATTERNS = new Map<string, RegExp>([
  ["toronto", /\b(?:toronto|gta|greater toronto area|mississauga|brampton|markham|vaughan|richmond hill|oakville|burlington|milton|pickering|ajax|whitby|oshawa|newmarket|aurora|king|halton hills|caledon|scarborough|north york|etobicoke|(?<!new\s)york|east york)\b/i],
  ["gta", /\b(?:toronto|gta|greater toronto area|mississauga|brampton|markham|vaughan|richmond hill|oakville|burlington|milton|pickering|ajax|whitby|oshawa|newmarket|aurora|king|halton hills|caledon|scarborough|north york|etobicoke|(?<!new\s)york|east york)\b/i],
  ["vancouver", /\b(?:vancouver|greater vancouver|metro vancouver|burnaby|richmond|surrey|coquitlam|north vancouver|west vancouver|delta|langley|new westminster|port coquitlam|port moody)\b/i],
  ["montreal", /\b(?:montreal|greater montreal|grand montreal|laval|longueuil|brossard|kirkland|dorval|pointe claire|pointe-claire|westmount|saint laurent|saint-laurent|boucherville|terrebonne)\b/i],
  ["ottawa", /\b(?:ottawa|gatineau|national capital region|kanata|nepean|gloucester|orleans)\b/i],
  ["waterloo", /\b(?:waterloo|kitchener|kitchener-waterloo|kw|cambridge|guelph)\b/i],
  ["calgary", /\b(?:calgary|greater calgary|airdrie|cochrane|okotoks|chestermere)\b/i],
  ["edmonton", /\b(?:edmonton|greater edmonton|st albert|st\. albert|sherwood park|spruce grove|leduc)\b/i],
]);
const US_METRO_PATTERNS = new Map<string, RegExp>([
  ["san francisco, ca", /\b(?:san francisco|sf|south san francisco)\b/i],
  ["san francisco", /\b(?:san francisco|sf|south san francisco)\b/i],
  ["sf", /\b(?:san francisco|sf)\b/i],
  ["new york, ny", /\b(?:new york|nyc|new york city|manhattan|brooklyn)\b/i],
  ["new york", /\b(?:new york|nyc|new york city|manhattan|brooklyn)\b/i],
  ["nyc", /\b(?:new york|nyc|new york city|manhattan|brooklyn)\b/i],
  ["seattle, wa", /\b(?:seattle|bellevue|redmond)\b/i],
  ["seattle", /\b(?:seattle|bellevue|redmond)\b/i],
]);
const UNAMBIGUOUS_CA_CITY_REGEX = /\b(?:toronto|montreal|ottawa|waterloo|calgary|edmonton|mississauga|markham|kitchener)\b/i;
const UNAMBIGUOUS_US_CITY_REGEX = /\b(?:san francisco|new york|new york city|nyc|seattle)\b/i;

function foldText(value: string): string {
  return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().trim();
}

function normalizeCountryName(country?: string): string {
  const clean = (country || "").trim().toLowerCase();
  if (!clean) return "";
  return COUNTRY_ALIASES.find((entry) => entry.aliases.includes(clean))?.name || "";
}

function inferCountryFromLocationText(raw: string): string {
  const text = (raw || "").trim();
  if (!text) return "";
  const folded = foldText(text);
  if (
    /\b(?:united states|united states of america|usa|u\.s\.a\.)\b/i.test(folded)
    || /\b(?:US|USA)\b/.test(text)
    || /(?:^|[\s(,–—-])U\.S\.(?:[)\s,–—-]|$)/.test(text)
  ) {
    return "United States";
  }
  if (/\bcanada\b/i.test(folded) || /\bCAN\b/.test(text)) {
    return "Canada";
  }
  if (/\bunited kingdom\b/i.test(folded) || /\b(?:UK|GB|GBR)\b/.test(text) || /(?:^|[\s(,–—-])U\.K\.(?:[)\s,–—-]|$)/.test(text)) {
    return "United Kingdom";
  }
  for (const name of CANADIAN_PROVINCE_NAMES) {
    if (new RegExp(`\\b${name.replace(/\s+/g, "\\s+")}\\b`, "i").test(folded)) return "Canada";
  }
  for (const state of US_STATE_NAMES) {
    if (new RegExp(`\\b${state.replace(/\s+/g, "\\s+")}\\b`, "i").test(folded)) return "United States";
  }
  const tokens = splitOutsideParentheses(text, /\s+[-–—]\s+|\s*[,;:]\s*/)
    .map((p) => p.replace(/^[\s()–—-]+|[\s()–—-]+$/g, ""))
    .filter(Boolean);
  for (const token of tokens) {
    const upper = token.trim();
    if (CANADIAN_PROVINCE_CODES.has(upper)) return "Canada";
    // Keep CA ambiguous without explicit US/Canada context (e.g. "Los Angeles, CA").
    if (upper !== "CA" && US_STATES.has(upper)) return "United States";
  }
  if (UNAMBIGUOUS_CA_CITY_REGEX.test(folded)) return "Canada";
  if (UNAMBIGUOUS_US_CITY_REGEX.test(folded)) return "United States";
  return "";
}

function inferCountriesFromLocationFilters(filters: string[]): string[] {
  const countries = new Set<string>();
  for (const filter of filters) {
    const stripped = foldText(filter.replace(/\s*\([^)]*\)/g, ""));
    if (CANADIAN_METRO_PATTERNS.has(stripped) || CANADIAN_PROVINCE_NAMES.has(stripped) || CANADIAN_PROVINCE_CODES.has(filter.trim().toUpperCase())) {
      countries.add("Canada");
      continue;
    }
    if (US_METRO_PATTERNS.has(foldText(filter))) {
      countries.add("United States");
      continue;
    }
    const inferred = inferCountryFromLocationText(filter);
    if (inferred) countries.add(inferred);
  }
  return [...countries];
}

function matchesProvinceOrAlias(haystack: string, needle: string): boolean {
  const foldedNeedle = foldText(needle);
  const entry = CANADIAN_PROVINCES.find(([, aliases]) => aliases.some((a) => foldText(a) === foldedNeedle));
  if (!entry) return false;
  const [, aliases] = entry;
  return aliases.some((alias) => {
    const foldedAlias = foldText(alias);
    return foldedAlias.length <= 3
      ? new RegExp(`(?:^|[^a-z0-9])${foldedAlias}(?:[^a-z0-9]|$)`, "i").test(haystack)
      : new RegExp(`\\b${foldedAlias.replace(/\s+/g, "\\s+")}\\b`, "i").test(haystack);
  });
}

function matchesLocationFilter(label: string, raw: string, country: string, filterValue: string): boolean {
  const foldedFilter = foldText(filterValue);
  if (!foldedFilter) return false;
  const foldedLabel = foldText(label);
  const foldedRaw = foldText(raw);
  const haystack = `${foldedLabel} ${foldedRaw}`;

  const metroKey = foldText(filterValue.replace(/\s*\([^)]*\)/g, ""));
  const caMetro = CANADIAN_METRO_PATTERNS.get(metroKey);
  if (caMetro) {
    return (!country || country === "Canada") && caMetro.test(haystack);
  }
  const usMetro = US_METRO_PATTERNS.get(foldedFilter);
  if (usMetro) {
    return (!country || country === "United States") && usMetro.test(haystack);
  }
  if ((!country || country === "Canada") && matchesProvinceOrAlias(haystack, filterValue)) {
    return true;
  }
  const parts = foldedFilter.split(",").map((p) => p.trim()).filter(Boolean);
  if (parts.length === 2 && CANADIAN_PROVINCES.some(([, aliases]) => aliases.some((a) => foldText(a) === parts[1]))) {
    const cityMatches = new RegExp(`\\b${parts[0].replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`, "i").test(haystack);
    return cityMatches && (!country || country === "Canada") && matchesProvinceOrAlias(haystack, parts[1]);
  }
  return foldedLabel.includes(foldedFilter) || foldedRaw.includes(foldedFilter);
}

/** ALL-CAPS place names become Title Case ("TORONTO" -> "Toronto"); short codes like ON, BC, USA stay as they are. */
function smartCase(part: string): string {
  if (/^[A-Z]\d[A-Z]\s?\d[A-Z]\d$/i.test(part)) return part.toUpperCase();
  if (!/\p{L}/u.test(part) || part !== part.toUpperCase() || part === part.toLowerCase()) return part;
  if (part.length <= 3 && KEEP_UPPER.test(part)) return part;
  return part
    .toLowerCase()
    .split(/(\s+|-)/)
    .map((word, i) => {
      if (!word.trim() || word === "-") return word;
      if (i > 0 && LOWER_WORDS.has(word)) return word;
      return word.replace(/(^|['’])(\p{L})/gu, (_m, pre: string, ch: string) => pre + ch.toUpperCase());
    })
    .join("");
}

/**
 * Turns a raw source location label into a compact, readable one for display only, e.g.
 * "AMER - Canada - British Columbia - Remote" -> "Canada, British Columbia · Remote".
 * Clear street-address noise before a city is dropped ("745 THURLOW ST:VANCOUVER, Canada" -> "Vancouver, Canada")
 * and ALL-CAPS place names are title-cased. The stored location data is never changed.
 */
export function prettyLocationLabel(raw: string, country?: string): string {
  let text = (raw || "").replace(/\s+/g, " ").trim();
  if (!text) return "";
  text = text.replace(REGION_PREFIX, "");

  const modes: string[] = [];
  const stripMode = (mode: string, pattern: RegExp) => {
    if (pattern.test(text)) {
      modes.push(mode);
      text = text.replace(pattern, " ");
    }
  };
  // "- Remote", "(Remote)", "Remote -", ", Remote" and a bare "Remote"
  stripMode("Remote", /(?:^|[\s(,–—-])remote(?:[)\s,–—-]|$)/i);
  stripMode("Hybrid", /(?:^|[\s(,–—-])hybrid(?:[)\s,–—-]|$)/i);
  stripMode("On-site", /(?:^|[\s(,–—-])on[\s-]?site(?:[)\s,–—-]|$)/i);

  const rawParts = splitOutsideParentheses(text, /\s+[-–—]\s+|\s*[,;:]\s*/)
    .map((p) => p.replace(/^[\s()–—-]+|[\s()–—-]+$/g, ""))
    .filter(Boolean);
  // A street address followed by a recognizable place ("745 THURLOW ST:VANCOUVER") shows the place only.
  // A lone address, or one with nothing after it, is kept as written rather than guessed at.
  const withoutStreets = rawParts.filter((p, i) => !(STREET_ADDRESS.test(p) && rawParts.slice(i + 1).some((q) => !STREET_ADDRESS.test(q))));
  let parts = (withoutStreets.length > 0 ? withoutStreets : rawParts).map(smartCase);
  // Only interpret a country code when the source supplies its country context or spells out the country.
  // CA is a Canadian country code here, but remains a California state code in a US posting.
  const identity = COUNTRY_ALIASES.find((entry) => entry.aliases.includes((country || "").trim().toLowerCase()))
    || COUNTRY_ALIASES.find((entry) => parts.some((part) => part.toLowerCase() === entry.name.toLowerCase()))
    || COUNTRY_ALIASES.find((entry) => entry.name === "United States" && /^(?:us|usa)$/i.test(parts[0] || ""));
  if (identity) {
    const indices = parts.flatMap((part, index) => identity.aliases.includes(part.toLowerCase()) ? [index] : []);
    if (indices.length > 1) {
      const preferred = parts.find((part) => part.toLowerCase() === identity.name.toLowerCase()) || parts[indices[0]];
      parts = parts.flatMap((part, index) => index === indices[0] ? [preferred] : indices.includes(index) ? [] : [part]);
    }
    // Country-first ATS labels use country, state, city. California's CA remains a state.
    if (identity.name === "United States" && identity.aliases.includes(parts[0]?.toLowerCase()) && parts.length > 1) {
      const places = parts.slice(1);
      parts = places.length === 2 && (US_STATES.has(places[0].toUpperCase()) || US_STATE_NAMES.has(places[0].toLowerCase()))
        ? [places[1], places[0], identity.name]
        : [...places, identity.name];
    }
    if (identity.name === "United States" && parts.length === 2 && US_STATES.has(parts[0].toUpperCase()) && identity.aliases.includes(parts[1].toLowerCase())) parts = [parts[0].toUpperCase(), identity.name];
    // Canada sources often append CA; keep existing readable US/UK abbreviations intact.
    if (identity.name === "Canada" && parts.length > 1 && identity.aliases.includes(parts.at(-1)!.toLowerCase())) parts[parts.length - 1] = identity.name;
    // When a Canadian street-address-only source (e.g. "90 WESTERN PKY:BEDFORD") leaves just a bare city name
    // (or city + fallback "Canada" appended by cleanLocationDisplay), show "City, PR" (e.g. "Bedford, NS").
    if (
      country &&
      identity.name === "Canada" &&
      withoutStreets.length < rawParts.length &&
      (parts.length === 1 || (parts.length === 2 && parts[1] === "Canada"))
    ) {
      const prov = CANADIAN_CITY_PROVINCES[parts[0].toLowerCase()];
      if (prov) parts = [parts[0], prov];
    }
  }
  // Amazon's San Francisco office identifier is not a geographic region. Preserve unfamiliar codes,
  // postal codes, street addresses and other cities rather than guessing their meaning.
  parts = parts.filter((part, index) => !(index > 0 && /^SF\d+$/i.test(part) && /^San Francisco$/i.test(parts[index - 1])));
  const place = parts.join(", ");
  const mode = WORK_MODES.filter((m) => modes.includes(m)).join(" / ");
  if (place && mode) return `${place} · ${mode}`;
  return place || mode || raw.trim();
}

/** "+1 location" / "+6 locations" */
export function formatExtraLocations(count: number): string {
  return `+${count} ${count === 1 ? "location" : "locations"}`;
}

/** Display-only postal formatting. Keep unit/postal codes and retain the complete address for maps. */
export function formatPostalAddress(raw: string, primaryLocation = ""): { label: string; full: string } {
  const parts = splitOutsideParentheses(raw.replace(/\s+/g, " ").trim(), /\s*[,;:]\s*/).filter(Boolean).map((part) => {
    if (part !== part.toUpperCase() || !/\p{L}/u.test(part)) return part;
    return part.split(/(\s+|-)/).map((word) => {
      // Direction/province codes, postal codes, unit numbers and known brand initials are meaningful.
      if (/\d/.test(word) || /^(?:N|S|E|W|NE|NW|SE|SW|ON|QC|BC|AB|MB|NB|NS|NL|NT|NU|PE|YT|USA|UK|RBC|BMO|TD|HSBC|IBM|TH)$/i.test(word)) return word;
      return word.toLowerCase().replace(/(^|['’])(\p{L})/gu, (_match, prefix: string, letter: string) => prefix + letter.toUpperCase());
    }).join("");
  });
  const fold = (value: string) => value.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/[^\p{L}\p{N}]/gu, "").toLowerCase();
  const city = primaryLocation.split(/[,·]/)[0].trim();
  // The city already appears above the address. Suppress only an exact trailing city match.
  const repeatsCity = parts.length > 1 && city && fold(parts.at(-1)!) === fold(city);
  return { full: parts.join(", "), label: (repeatsCity ? parts.slice(0, -1) : parts).join(", ") };
}

/**
 * Compact location model for cards and the detail header: a primary label plus every distinct
 * location (in source order, or prioritized by the active country/location filter when supplied).
 * One requisition may have many; callers show `primary` and reveal `all` on demand instead of printing a giant joined string.
 */
export function summarizeLocations(job: LocationSource, preference?: LocationPreference): { primary: string; all: string[] } {
  type LocationEntry = { label: string; raw: string; country: string };
  const entries: LocationEntry[] = [];
  const pushSource = (raw: string, fallbackCountry: string) => {
    const rawSegments = splitOutsideParentheses(raw || "", /[;|]+|\r?\n|\s+•\s+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (rawSegments.length > 1) {
      for (const seg of rawSegments) {
        // Parse each multi-location segment independently so a job-level country never
        // attaches to another country's city or an ambiguous segment like "Los Angeles, CA".
        const segCountry = inferCountryFromLocationText(seg);
        const cleaned = cleanLocationDisplay(seg, segCountry, false).full;
        for (const piece of cleaned.split(" • ")) {
          const pretty = prettyLocationLabel(piece, segCountry);
          if (pretty) {
            entries.push({ label: pretty, raw: seg, country: segCountry });
          }
        }
      }
      return;
    }
    const cleaned = cleanLocationDisplay(raw, fallbackCountry, false).full;
    const normalizedFallback = normalizeCountryName(fallbackCountry);
    for (const piece of cleaned.split(" • ")) {
      const pretty = prettyLocationLabel(piece, fallbackCountry);
      if (pretty) {
        entries.push({
          label: pretty,
          raw: piece,
          country: normalizedFallback || inferCountryFromLocationText(piece),
        });
      }
    }
  };

  if (job.locations && job.locations.length > 0) {
    for (const loc of job.locations) {
      pushSource(loc.source_location || loc.location, loc.country);
    }
  } else {
    pushSource(job.location, job.country);
  }

  const seen = new Set<string>();
  const unique = entries.filter((entry) => {
    const key = entry.label.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });

  const preferredLocations = (preference?.locations ?? []).map((l) => l.trim()).filter(Boolean);
  const explicitCountries = (preference?.countries ?? []).map((c) => normalizeCountryName(c) || c.trim()).filter(Boolean);
  const preferredCountries = explicitCountries.length > 0
    ? explicitCountries
    : inferCountriesFromLocationFilters(preferredLocations);

  const ordered = preferredLocations.length > 0 || preferredCountries.length > 0
    ? unique
        .map((entry, index) => {
          const entryCountry = entry.country || inferCountryFromLocationText(entry.raw);
          let tier = 2;
          if (preferredLocations.some((loc) => matchesLocationFilter(entry.label, entry.raw, entryCountry, loc))) {
            tier = 0;
          } else if (preferredCountries.some((c) => c.toLowerCase() === entryCountry.toLowerCase())) {
            tier = 1;
          }
          return { entry, tier, index };
        })
        .sort((a, b) => a.tier - b.tier || a.index - b.index)
        .map((item) => item.entry)
    : unique;

  const all = ordered.map((entry) => entry.label);
  return { primary: all[0] ?? "", all };
}
