import type { APIRoute, GetStaticPaths } from "astro";
import { articlesFor, jsonFeed } from "../../../lib/feeds";
import { SERIES } from "../../../lib/series";
import type { SeriesInfo } from "../../../lib/series";

export const getStaticPaths = (() =>
  SERIES.map((series) => ({ params: { slug: series.slug }, props: { series } }))) satisfies GetStaticPaths;

export const GET: APIRoute<{ series: SeriesInfo }> = ({ site, props }) =>
  jsonFeed(site!, articlesFor(props.series), props.series);
