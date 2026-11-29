# Deep Research Plugin

A Claude Code plugin for comprehensive web research: a multi-step workflow on top of any search MCP servers. The tools come from the `web-search-dev` plugin (Exa, Firecrawl, Jina, Perplexity), which is listed in `dependencies` and installed together with this plugin. Capability-based CONNECTORS with automatic FALLBACK.

## Architecture: CONNECTORS + FALLBACK

The plugin describes actions through `~~capability` names (search, scrape, crawl), NOT specific tools. Each action has a chain of providers. On an error, the next one is used automatically.

| Capability | Description | Fallback chain |
|-----------|----------|----------------|
| `~~search` | Web search | `web_search_exa` → `perplexity_search` → `search_web` → `firecrawl_search` |
| `~~answer` | AI answer with citations | `perplexity_ask` → `perplexity_reason` → `perplexity_search` / `~~search` results + your own synthesis with links |
| `~~scrape` | Read a page (with `question` — only the needed passages) | `read_url` → `firecrawl_scrape` → `web_fetch_exa` (`maxCharacters: 20000`) |
| `~~batch_search` | Parallel search (up to 5 queries) | `search_web({query: [...]})` → one `web_search_exa` call per query → one `perplexity_search` call per query |
| `~~batch_scrape` | Read several pages (up to 5 URLs) | `read_url({url: [...]})` → `web_fetch_exa` (`maxCharacters: 20000`) → one `firecrawl_scrape` call per URL; the fallbacks ignore `question` and return whole pages |
| `~~crawl` | Site crawl | `firecrawl_crawl` → `firecrawl_map` + `~~batch_scrape` |
| `~~extract` | Structured data | `firecrawl_scrape` (`formats: ["json"]`, `jsonOptions`) → `firecrawl_agent` for unknown URLs |
| `~~academic_search` | Scientific papers | `firecrawl_research_search_papers` → `search_arxiv` / `search_ssrn` → `perplexity_search` |
| `~~code_search` | Code search | `firecrawl_developer_search` → `web_search_advanced_exa` (opt-in) → search + "github" |
| `~~deep_agent` | "Heavy" tier for depth=deep | `agent_run` (Exa) → `firecrawl_agent` → `perplexity_research` |

See `CONNECTORS.md` for the full mapping.

## Providers

| Provider | Specialization |
|-----------|---------------|
| **Exa** | Semantic search, company and people search, page reading |
| **Firecrawl** | Scraping, crawling, JSON extraction, developer search, scientific paper search, agent, browser (`firecrawl_interact`) |
| **Jina** | Batch search and reading (arrays), targeted reading (`question`), arXiv/SSRN, PDF, ranking, deduplication |
| **Perplexity** | Search (links), AI answers with citations — `~~answer` (Agent API presets `fast` / `medium` / `high`) |

## Installation

1. Copy the `deep-research-ops` folder into the Claude Code plugins directory
2. When installed from a marketplace, Claude Code installs and enables `web-search-dev` together with the plugin (it is declared in `dependencies` in `plugin.json`, and the name is looked up in the same marketplace); with `--plugin-dir` or a manual copy of the folder, install it yourself — it connects the Exa, Firecrawl, Jina and Perplexity MCP servers. Without it the plugin works with any other search servers: unavailable tools in the chains are skipped
3. Restart Claude Code

## Quick start

```
/research AI code assistants market 2026
/search best RAG frameworks comparison
/compare Notion vs Linear vs Asana
/read-url https://example.com/article
/crawl-site https://docs.example.com
/summarize transformer architecture
```

## 6 research types

| Type | Description | Report template |
|-----|----------|--------------|
| Competitive Analysis | Competitors, products, prices | Comparison Table |
| Market Research | Market, trends, forecasts | Deep Research Report |
| Technical Audit | Architectures, stacks, best practices | Deep Research Report |
| Person/Company Lookup | Information from public sources | Executive Summary |
| Topic Deep Dive | In-depth study of a topic | Deep Research Report |
| News & Trends | Current news | Executive Summary |

## Commands

| Command | Description |
|---------|----------|
| `/research <topic>` | Full research using the 7-step algorithm |
| `/search <query>` | Quick search with automatic fallback |
| `/read-url <url>` | Read a page and extract its content |
| `/crawl-site <url>` | Crawl a whole site |
| `/compare <A> vs <B>` | Comparative analysis |
| `/summarize <topic>` | Summarize a topic or URL |

## Skills

| Skill | Purpose |
|-------|-----------|
| `deep-research` | The main 7-step algorithm |
| `search-strategies` | Tool selection and fallback chains |
| `content-extraction` | URL reading, scraping, crawling, PDF |
| `report-generation` | 3 report templates |
| `examples` | Examples and references |

## Report templates

1. **Executive Summary** — Key Findings, Overview, Recommendations, Sources, Methodology
2. **Deep Research Report** — a full report with Background, Findings, Analysis, Data, Quotes, Gaps
3. **Comparison Table** — a comparison table with a Verdict and a detailed analysis

Every report contains a **Methodology** section with the providers, the number of queries and the number of sources.
