// The full 2025R1 index, fetched by the tracker table for sort, filter and paging.
// Built by scripts/build_oregon_index.py from the signed cards.
import type { APIRoute } from "astro";
import index from "../../data/oregon/2025R1/measures.json";

export const GET: APIRoute = () =>
  new Response(JSON.stringify(index), {
    headers: { "Content-Type": "application/json; charset=utf-8" },
  });
