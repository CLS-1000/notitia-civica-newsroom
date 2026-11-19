// The editorial columns. Each one is a real page at /series/<slug>/ with an
// archive and feeds. Codes match presentation.json and the desk's SERIES_OPTIONS.
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

export type SeriesCode = "wsb" | "narr-ops" | "cib" | "cong-int" | "fin" | "int";
export type StageCode = "breaking" | "developing" | "synthesis" | "reference";

export interface SeriesInfo {
  code: SeriesCode;
  slug: string;
  label: string;
  remit: string;
}

export const SERIES: SeriesInfo[] = [
  {
    code: "wsb",
    slug: "world-state-brief",
    label: "World State Brief",
    remit:
      "Geopolitical and strategic-risk reporting on what moved in the world and why it matters to the public here. The World State Brief is nonpartisan and evidence-first: it reports what primary documents, official statements and on-the-record sources establish, separates that from analysis, and says plainly how confident each judgement is.",
  },
  {
    code: "narr-ops",
    slug: "narrative-operations",
    label: "Narrative Operations",
    remit:
      "Reporting on influence campaigns, coordinated messaging, manufactured consensus and information suppression, whoever runs them. Narrative Operations is nonpartisan and evidence-first: it documents observable behaviour from public records and archived material, and it does not infer intent from a pattern alone.",
  },
  {
    code: "cib",
    slug: "civic-intelligence",
    label: "Civic Intelligence",
    remit:
      "Public-interest reporting on state and local institutions: legislatures, agencies, budgets, records and the data governments publish about themselves. Civic Intelligence is nonpartisan and evidence-first: every finding links to the official record it rests on, and any reader can rerun the check.",
  },
  {
    code: "cong-int",
    slug: "congressional-intelligence",
    label: "Congressional Intelligence",
    remit:
      "Reporting on Congress from its own record: bills, votes, hearings, the Federal Register and cost estimates. Congressional Intelligence is nonpartisan and evidence-first: it tracks what members and committees did, cites the primary document for each step, and treats both parties by the same standard.",
  },
  {
    code: "fin",
    slug: "financial",
    label: "Financial",
    remit:
      "Reporting on public money: campaign finance, contracts, grants and disclosures. Financial is nonpartisan and evidence-first: it reports amounts and parties exactly as filed, names institutions rather than private individuals, and states what a filing does not show.",
  },
  {
    code: "int",
    slug: "int",
    label: "INT",
    remit:
      "Open-source intelligence reporting within Notitia Civica: findings assembled from public data, imagery and filings, with the method shown. INT is nonpartisan and evidence-first: it publishes only what public sources support, marks the confidence of every assessment, and never claims private or classified access.",
  },
];

export const SERIES_MAP = Object.fromEntries(
  SERIES.map((item) => [item.code, item]),
) as Record<SeriesCode, SeriesInfo>;

export const STAGE_LABELS: Record<StageCode, string> = {
  breaking: "Breaking Signal",
  developing: "Developing Context",
  synthesis: "Verified Synthesis",
  reference: "Living Reference",
};

export const STAGE_NOTES: Record<StageCode, string> = {
  breaking: "A sourced fact, published as soon as it is confirmed. Little context yet.",
  developing: "What the confirmed facts mean, with what is still unknown stated.",
  synthesis: "A signed account drawing several confirmed findings together.",
  reference: "A standing page, kept current, that later reporting links back to.",
};

// Issues published before the verification desk existed. They are not
// desk-signed, so they never enter the stream or the feeds; an item shows on its
// series page only when the editor has set "listed": true after review.
export interface ArchiveItem {
  id: string;
  series: SeriesCode;
  stage: StageCode;
  title: string;
  issue: string;
  date: string;
  place: string;
  path: string;
  pdf?: string;
  sha256: string;
  evidence?: string;
  listed: boolean;
  review_note: string;
}

function loadArchive(): ArchiveItem[] {
  const file = join(process.env.NC_DATA_DIR ?? "src/data", "archive.json");
  if (!existsSync(file)) return [];
  return (JSON.parse(readFileSync(file, "utf8")) as ArchiveItem[]).toSorted((a, b) =>
    b.date.localeCompare(a.date),
  );
}

export const archive: ArchiveItem[] = loadArchive();
export const listedArchive = archive.filter((item) => item.listed);
