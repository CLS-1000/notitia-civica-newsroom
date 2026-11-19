// JSON Feed 1.1 and RSS 2.0 for the signed stream. Only live, signed articles
// go into a feed; pre-desk archive items and record cards never do.
import { firstParagraph } from "./article";
import { articleUrl, liveArticles, presentationFor, withBase } from "./data";
import type { Article } from "./data";
import { SERIES_MAP, STAGE_LABELS } from "./series";
import type { SeriesInfo } from "./series";

export function articlesFor(series?: SeriesInfo): Article[] {
  if (!series) return liveArticles;
  return liveArticles.filter((item) => presentationFor(item.slug).series === series.code);
}

function absolute(path: string, site: URL): string {
  return new URL(path, site).href;
}

function summaryOf(article: Article): string {
  return article.deck ?? firstParagraph(article);
}

export function jsonFeed(site: URL, items: Article[], series?: SeriesInfo): Response {
  const home = series ? withBase(`/series/${series.slug}/`) : withBase("/");
  const feedPath = series ? withBase(`/series/${series.slug}/feed.json`) : withBase("/feed.json");
  const body = {
    version: "https://jsonfeed.org/version/1.1",
    title: series ? `${series.label} · Notitia Civica` : "Notitia Civica",
    home_page_url: absolute(home, site),
    feed_url: absolute(feedPath, site),
    description: series?.remit ?? "Signed public-interest reporting. Civic knowledge, posted in public.",
    language: "en-US",
    authors: [{ name: "Notitia Civica" }],
    items: items.map((article) => {
      const meta = presentationFor(article.slug);
      return {
        id: absolute(articleUrl(article.slug), site),
        url: absolute(articleUrl(article.slug), site),
        title: article.headline,
        summary: summaryOf(article),
        content_text: summaryOf(article),
        date_published: article.published_at,
        authors: [{ name: article.editor_name }],
        tags: [
          meta.series ? SERIES_MAP[meta.series].label : undefined,
          meta.stage ? STAGE_LABELS[meta.stage] : undefined,
        ].filter(Boolean),
        _notitia: {
          editorial_proof_sha256: article.editorial_proof_hash,
          sources: article.sources.length,
          tier_1_primary: article.sources.filter((s) => s.tier === "tier_1_primary").length,
        },
      };
    }),
  };
  return new Response(JSON.stringify(body, null, 2), {
    headers: { "Content-Type": "application/feed+json; charset=utf-8" },
  });
}

const XML_ESCAPES: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&apos;",
};

function xml(text: string): string {
  return text.replace(/[&<>"']/g, (char) => XML_ESCAPES[char] ?? char);
}

export function rssFeed(site: URL, items: Article[], series?: SeriesInfo): Response {
  const home = absolute(series ? withBase(`/series/${series.slug}/`) : withBase("/"), site);
  const self = absolute(series ? withBase(`/series/${series.slug}/rss.xml`) : withBase("/rss.xml"), site);
  const title = series ? `${series.label} · Notitia Civica` : "Notitia Civica";
  const entries = items
    .map((article) => {
      const link = absolute(articleUrl(article.slug), site);
      return [
        "    <item>",
        `      <title>${xml(article.headline)}</title>`,
        `      <link>${xml(link)}</link>`,
        `      <guid isPermaLink="true">${xml(link)}</guid>`,
        `      <pubDate>${new Date(article.published_at).toUTCString()}</pubDate>`,
        `      <description>${xml(summaryOf(article))}</description>`,
        "    </item>",
      ].join("\n");
    })
    .join("\n");
  const body = `<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>${xml(title)}</title>
    <link>${xml(home)}</link>
    <atom:link href="${xml(self)}" rel="self" type="application/rss+xml" />
    <description>${xml(series?.remit ?? "Signed public-interest reporting. Civic knowledge, posted in public.")}</description>
    <language>en-us</language>
${entries}
  </channel>
</rss>
`;
  return new Response(body, { headers: { "Content-Type": "application/rss+xml; charset=utf-8" } });
}
