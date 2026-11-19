import type { APIRoute } from "astro";
import { articlesFor, jsonFeed } from "../lib/feeds";

export const GET: APIRoute = ({ site }) => jsonFeed(site!, articlesFor());
