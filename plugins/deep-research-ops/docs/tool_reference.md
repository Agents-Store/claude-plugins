# Tool Reference — Deep Research Plugin

A reference of tools organized by capability. The plugin does not own any tools: they come from the servers of the `web-search-dev` plugin (Exa, Firecrawl, Jina, Perplexity), so see the full list of tools and parameters there: skill `mcp-patterns`, `references/*-tools.md`. This file covers only what the research workflow needs. For fallback chains, see CONNECTORS.md.

The names below are bare. When installed through `web-search-dev`, they are registered as `mcp__plugin_web-search-dev_<server>__<tool>`, where `<server>` is `jina`, `exa`, `firecrawl` or `perplexity`.

---

## ~~search — Web Search

| Tool | Provider | Best for |
|------|----------|----------|
| `web_search_exa` | Exa | Semantic search by meaning |
| `perplexity_search` | Perplexity | Ranked results with dates, recency and domain filters |
| `search_web` | Jina | General web search, supports query arrays |
| `firecrawl_search` | Firecrawl | Search + optional content scraping |

### web_search_exa
```
web_search_exa({ query: "blog post comparing RAG frameworks", numResults: 10 })
```
Params: `query` (required), `numResults`. The schema is strict: there are no other parameters. The category is set inside the query string: `category:company ...` or `category:people ...`. Domain and date filters exist only in the opt-in `web_search_advanced_exa`.

### perplexity_search
```
perplexity_search({ query: "AI code assistant market size", max_results: 10, search_recency_filter: "month" })
```
Params: `query` (required), `max_results` (1-20), `max_tokens_per_page`, `country`, `search_recency_filter` (`hour`/`day`/`week`/`month`/`year`), `search_domain_filter` (a `-` prefix excludes a domain), `search_type` (`web`/`fast`). Returns ranked results without AI synthesis.

### Perplexity AI answers — `~~answer`
For an answer with citations instead of a list of links (`perplexity_search` above returns links only):

| Tool | Agent API preset | Use for |
|------|------------------|---------|
| `perplexity_ask` | `fast` | Quick facts with numbered citations |
| `perplexity_reason` | `medium` | Comparisons, step-by-step analysis |
| `perplexity_research` | `high` | Deep multi-source research (slow, expensive) |

```
perplexity_ask({ messages: [{ role: "user", content: "What is the market size for AI code assistants?" }] })
```
Params: `messages` — an array of `{role, content}` (**not** `query`). `ask` and `reason` also take `search_recency_filter`, `search_domain_filter` and a search-context budget, `max_tokens` / `max_tokens_per_page` (`search_context_size` is a deprecated shorthand); `research` takes only `messages`.

### search_web (Jina)
```
search_web({ query: "...", num: 10, tbs: "qdr:m" })
```
Params: `query` (a string or an array of up to 5), `num` (1-10, default 10), `gl`, `hl`, `location`, `tbs`

### firecrawl_search
```
firecrawl_search({ query: "...", limit: 5, sources: ["web"] })
```
Params: `query` (required), `limit`, `sources` (`web`/`news`/`images`/`alexandria`), `categories` (`research`/`pdf`/`developer`), `includeDomains`/`excludeDomains`, `tbs`, `location`, `scrapeOptions`. There are no `lang` or `country` parameters.

---

## ~~scrape — Read/Scrape Single Page

| Tool | Provider | Best for |
|------|----------|----------|
| `read_url` | Jina | Fast, clean markdown; PDFs; targeted passages via `question` |
| `firecrawl_scrape` | Firecrawl | JS rendering, CSS extraction (`parse`), screenshots |
| `web_fetch_exa` | Exa | Last-resort page read |

### read_url (Jina)
```
read_url({ url: "https://example.com/article" })
```
Params: `url` (a string or an array of up to 5), `question`, `topk` (1-50, default 1), `chunk_size` (in words, default 100), `ocr`, `page`, `withAllImages`, `withAllLinks`

**Cheap mode** — only the passages that answer the question, instead of the whole page:
```
read_url({ url: ["https://example.com/a", "https://example.com/b"], question: "What does it cost?", topk: 3 })
```

### firecrawl_scrape
```
firecrawl_scrape({ url: "...", formats: ["markdown"], onlyMainContent: true, waitFor: 5000 })
```
Params: `url` (required), `formats` (strings only: `markdown`, `html`, `rawHtml`, `screenshot`, `links`, `summary`, `parse`, ...), `parseOptions`, `onlyMainContent`, `waitFor`, `actions`, `proxy`, `parsers`, `maxAge`

It has no `json` or `query` format: for a question about one page use `read_url` with `question`, or read the markdown.

### web_fetch_exa
```
web_fetch_exa({ urls: ["https://example.com/article"], maxCharacters: 20000 })
```
Params: `urls` (required), `maxCharacters` (default 3000 — the page is cut to 3000 characters unless you pass it)

---

## ~~batch_search — Parallel Search

| Tool | Provider | Best for |
|------|----------|----------|
| `search_web` | Jina | Up to 5 queries in one call |

```
search_web({ query: ["RAG frameworks comparison", "vector database benchmarks", "embedding models"], num: 10 })
```
An array in `query` runs in parallel in a single call. If Jina is unavailable, make one `web_search_exa` call per query, then `perplexity_search` for each query.

---

## ~~batch_scrape — Read Multiple Pages

| Tool | Provider | Best for |
|------|----------|----------|
| `read_url` | Jina | Up to 5 URLs in one call |
| `web_fetch_exa` | Exa | Several URLs in one call (`urls`); cuts a page to 3000 characters by default — pass `maxCharacters: 20000` |

```
read_url({ url: ["https://example.com/1", "https://example.com/2"], question: "...", topk: 3 })
```
If both are unavailable, make one `firecrawl_scrape` call per URL. Only `read_url` understands `question`; the fallbacks return whole pages.

---

## ~~crawl — Crawl Entire Website

| Tool | Provider | Best for |
|------|----------|----------|
| `firecrawl_crawl` | Firecrawl | Full site crawl with depth control; waits for completion and returns the data |
| `firecrawl_check_crawl_status` | Firecrawl | Pick up a crawl that was started earlier or interrupted |
| `firecrawl_map` | Firecrawl | Get site URL map (lighter than crawl) |

### firecrawl_crawl
```
firecrawl_crawl({ url: "...", limit: 20, maxDiscoveryDepth: 3, includePaths: ["/docs/*"] })
```
Params: `url` (required), `limit`, `maxDiscoveryDepth`, `includePaths`, `excludePaths`, `scrapeOptions`

### firecrawl_check_crawl_status
```
firecrawl_check_crawl_status({ id: "crawl-job-id" })
```

### firecrawl_map
```
firecrawl_map({ url: "...", search: "API reference", limit: 100 })
```

---

## ~~extract — Structured Data Extraction

| Tool | Provider | Best for |
|------|----------|----------|
| `~~scrape` + your own extraction | any | Known URLs: read the markdown and fill the schema yourself |
| `firecrawl_scrape` (`formats: ["parse"]`) | Firecrawl | Deterministic CSS extraction from pages that share their markup, one URL per call |
| `agent_run` (`outputSchema`) | Exa | Unknown URLs, data spread across several sites |

There is no separate extract tool and `firecrawl_scrape` takes no `json` format.

### firecrawl_scrape with parse
```
firecrawl_scrape({
  url: "https://example.com/pricing",
  formats: ["parse"],
  parseOptions: { rules: { title: "h1", plans: { selector: ".plan-name", type: "list" } } }
})
```
A rule is a CSS selector (`h1`, `a@href`) or `{ selector, type, output }`; the values come back in `parsed`. One call handles one URL; for several URLs, repeat the call.

### agent_run with a schema
```
agent_run({ query: "Find the top 5 headless CMS with starting price, with sources", outputSchema: {...}, effort: "medium" })
```
See `~~deep_agent` below for how a long run is resumed.

---

## ~~academic_search — Scientific Papers

| Tool | Provider | Best for |
|------|----------|----------|
| `firecrawl_research_search_papers` | Firecrawl | PubMed, bioRxiv, medRxiv, arXiv — metadata and abstracts |
| `firecrawl_research_read_paper` | Firecrawl | Full-text passages of one paper that answer a question |
| `firecrawl_research_related_papers` | Firecrawl | Citation graph: similar, citing and cited papers |
| `firecrawl_research_inspect_paper` | Firecrawl | Canonical metadata of one paper |
| `search_arxiv` | Jina | arXiv preprints (CS, physics, math) |
| `search_ssrn` | Jina | Social sciences, economics, law |

### Paper research (search_papers, read_paper, related_papers)
```
firecrawl_research_search_papers({ query: "retrieval augmented generation evaluation", k: 20, from: "2025-01-01" })
firecrawl_research_read_paper({ paperId: "arxiv:1706.03762", question: "What is the attention mechanism?", k: 4 })
firecrawl_research_related_papers({ seed_ids: ["arxiv:1706.03762"], intent: "follow-up work on efficiency", mode: "citers" })
```
Params: `search_papers` — `query`, `k`, `authors`, `categories`, `from`, `to`; `read_paper` — `paperId`, `question`, `k`; `related_papers` — `seed_ids` (1-10) and `intent` (both required), `mode` (`similar`/`citers`/`references`), `k`, `rerank`. `paperId` — `arxiv:…`, `doi:…`, `pmid:…`, `pmcid:…`.

### search_arxiv / search_ssrn
```
search_arxiv({ query: ["...", "..."], num: 10 })
search_ssrn({ query: "...", num: 10 })
```
Params: `query` (a string or an array of up to 5), `num` (1-10, default 10), `tbs`

---

## ~~code_search — Code and Technical Docs

| Tool | Provider | Best for |
|------|----------|----------|
| `firecrawl_developer_search` | Firecrawl | Repositories, GitHub issues, merged PRs, READMEs, documentation |
| `web_search_advanced_exa` | Exa (opt-in) | Search with `includeDomains: ["github.com", "stackoverflow.com"]` |

Exa has no separate code-search tool.

### firecrawl_developer_search
```
firecrawl_developer_search({ query: "React server components hydration mismatch", k: 10 })
```
Params: `query` (required), `k` (1-100, default 10), `skills` (`"only"` — search only agent-skill files)

### web_search_advanced_exa
```
web_search_advanced_exa({ query: "authentication middleware", includeDomains: ["github.com"], numResults: 15 })
```
Enabled through `ENABLED_TOOLS` on a local server or the `tools` parameter on a hosted server — see `web-search-dev`. If it is not enabled, go to the next step of the chain.

---

## ~~deep_agent — Heavy Tier for depth=deep

| Tool | Provider | Notes |
|------|----------|-------|
| `agent_run` | Exa | Needs an API key or OAuth (listed by default once `EXA_API_KEY` is set). `query` or `runId` (to resume), `outputSchema`, `effort` |
| `perplexity_research` | Perplexity | Takes only `messages`; slow, the most expensive Perplexity tool |

A run that reports `status: "running"` is resumed with `agent_run({ runId })`, never started again. Heavy calls run for minutes and spend credits: use them only for depth `deep`, as an additional pass, and check the result against the pages read through the regular chain.

---

## Utility Tools (unique, no fallback)

### Text Processing (Jina)

| Tool | Purpose | Key Params |
|------|---------|------------|
| `sort_by_relevance` | Rank docs by relevance | `query`, `documents`, `top_n` |
| `deduplicate_strings` | Remove near-duplicate text | `strings`, `k` |

Query expansion and text classification are steps the model performs itself; there are no separate tools.

### Document & Media (Jina)

| Tool | Purpose | Key Params |
|------|---------|------------|
| `extract_pdf` | Extract figures/tables/equations from PDF as images | `id` (arXiv) or `url` (arxiv.org, ssrn.com, openreview.net, aclanthology.org only), `type` |
| `capture_screenshot_url` | Screenshot a page | `url`, `return_url: true` |
| `guess_datetime_url` | Detect publication date | `url` |
| `search_images` | Search images | `query`, `return_url: true` |
| `search_jina_blog` | Search Jina blog | `query`, `num` |

### Browser Automation (Firecrawl)

| Tool | Purpose | Key Params |
|------|---------|------------|
| `firecrawl_interact` | Drive a live browser session | `url` or `scrapeId`; `prompt` or `code` |
| `firecrawl_interact_stop` | Close the session | `scrapeId` |

It acts on a real site: submitting forms has side effects. Always close the session.

### System (Jina)

| Tool | Purpose |
|------|---------|
| `primer` | Current time and user location |
