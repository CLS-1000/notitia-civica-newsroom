// House style: every title the site prints goes in square brackets.
// Applied at render time only. Stored headlines, the export JSON, feeds and every
// hashed field keep the exact signed text.
export function bracketTitle(title: string | null | undefined): string {
  const text = (title ?? "").trim();
  if (!text) return "";
  if (text.startsWith("[") && text.endsWith("]")) return text;
  return `[${text}]`;
}
