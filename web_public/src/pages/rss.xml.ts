import type { APIRoute } from "astro";
import { articlesFor, rssFeed } from "../lib/feeds";

export const GET: APIRoute = ({ site }) => rssFeed(site!, articlesFor());
