# nextjs-dev

Next.js development plugin for the Agents Store marketplace. Comprehensive knowledge base for building production-ready Next.js applications — covers App Router, Server/Client Components, data fetching, caching, performance optimization, project architecture, error handling, forms & validation, security, authentication, API design, and testing.

## Type

Technology (Level 1) — knowledge-only, no MCP server bundled.

## Skills (18 total)

### Core Framework

| Skill | Description |
|-------|-------------|
| `setup` | Verify Next.js project environment and readiness |
| `app-router-patterns` | App Router file conventions, routing, layouts, metadata, proxy |
| `server-client-components` | Server vs Client Component patterns, boundaries, composition |
| `data-fetching` | Data fetching, Server Actions, caching, ISR, streaming, Cache Components (`use cache`), previous-model route config (`revalidate`, `dynamic`) and what replaces it under `cacheComponents`, pages backed by a headless CMS (webhook revalidation, CMS images) |
| `api-reference` | Framework API quick reference (functions, config, types) |

### Architecture & Patterns

| Skill | Description |
|-------|-------------|
| `project-structure` | Project architecture, folder organization, feature-based structure, naming conventions |
| `error-handling` | Error boundaries (`error.tsx`, `global-error.tsx`), `not-found.tsx`, `loading.tsx`, `catchError` |
| `form-handling` | Server Action forms, `useActionState`, `useFormStatus`, Zod validation, `useOptimistic`, file uploads |
| `api-design` | Route Handlers, streaming responses (SSE), webhooks, API versioning, CORS |

### Security & Auth

| Skill | Description |
|-------|-------------|
| `security-patterns` | CSP headers with nonces, CSRF protection, XSS prevention, env var safety, `server-only`, security headers |
| `auth-patterns` | Authentication flows, session management (JWT/cookies), proxy auth guards, RBAC, Better Auth for new projects (with the role caveat), NextAuth v4 and Auth.js v5 for existing ones |

### Quality & Testing

| Skill | Description |
|-------|-------------|
| `testing-patterns` | Vitest + React Testing Library setup, testing Server Actions, Route Handlers, mocking `next/navigation`, Playwright E2E |
| `performance-optimization` | Image/font optimization, code splitting, bundle analysis, Core Web Vitals |
| `troubleshoot` | Common errors, hydration mismatches, build failures, deployment issues |

### Tooling & Examples

| Skill | Description |
|-------|-------------|
| `mcp-tools` | Next.js DevTools MCP server reference (`next-devtools-mcp`) |
| `cli-recipes` | CLI commands, scripts, environment variables, Docker deployment |
| `docker-patterns` | Standalone output, multi-stage Dockerfile, Docker Compose, health checks |
| `examples` | End-to-end scenario walkthroughs (dashboard app, e-commerce storefront) |

## Agent

**nextjs-developer** — Next.js development specialist for building pages, fetching data, implementing auth, designing APIs, handling forms, securing applications, writing tests, debugging issues, and optimizing performance.

## Prerequisites

- A Next.js project (16.x recommended, pinned `next@^16.5.1` — releases below 16.4.5 miss critical and medium security fixes; 14+ minimum for App Router content)
- Node.js 22 or 24 LTS recommended (Next.js 16 formally requires >=20.9.0, but Node 20 is end-of-life)
- For MCP integration: install `next-devtools-mcp` in your project and run `next@^16.4.5` (dev servers before 16.3.8 expose `/_next/mcp` without an origin check)

## Installation

Install as a Claude Code plugin from the Agents Store marketplace.

## What's New in v1.7.2

Aligned with `next@16.5.1`:
- **Caching** — `'use cache'` keys now follow the function's code, so entries in a durable cache handler can outlive a deploy
- **Defaults** — Turbopack garbage collection is on; `next dev` writes its `AGENTS.md` blocks on every start
- **Prefetching** — `<Link prefetch="navigation">` can load content deferred with `navigation()`
- **Corrected advice** — `priority` replaced on images, `default.tsx` build rule narrowed, `.env*` kept out of Docker images, Vitest install and `instant()` CI setup fixed
- **Versions** — recommended range `next@^16.5.1`, ahead of the security release announced for 2026-12-15

## What's New in v1.7.0

New 16.4 features, each added to the skill that owns the topic:
- **Static guarantees and staged prefetching** — `ensureStatic` segment config (`'shell'`, `'prefetch'`, `'navigation'`) and `prefetch()` / `navigation()` from `next/cache` in the Cache Components reference of `data-fetching`; `api-reference` lists the two functions
- **Agent upgrades (experimental)** — `next upgrade --agent` with its three policies, `experimental.agentUpgrade` reminders and `experimental.agentFeedback` in `cli-recipes`, summarised in `mcp-tools`
- **Turbopack experiments (experimental)** — `turbopackGc`, `turbopackLazyDynamicImports`, `turbopackPluginRuntimeStrategy: 'workerThreads'` and `turbopackAdditionalRoots` in `performance-optimization`; `next analyze` snapshots and `export` in `cli-recipes`
- **React 19.3** — `use(browser())` and Fragment Refs in `server-client-components`
- **Route Handler compression** — `next start` compresses handler responses since 16.4.6 (`api-design`)

## What's New in v1.6.9

Aligned with `next@16.4.6` and the October and November 2026 security releases:
- **Version floor** — recommended range is now `next@^16.4.5` (15.5.x: `15.5.29`); 16.4.1 fixed two critical RCEs (`use cache` typed arrays, SVG in Image Optimization) and a Server Actions DoS, 16.4.5 seven medium issues (`use cache` leaks across tenants, users and route params, shell cache poisoning, SVG rejection bypass, an Edge cookie header leak)
- **Cache Components is recommended for every app** — new `create-next-app` projects have it on by default and it becomes the default in Next.js 17; the previous-model route config examples in this plugin still apply only to apps that have not enabled it
- **Removed option** — `unstable_eager` is gone; per-link prefetching uses `<Link prefetch={true}>`
- **Agent skills** — the list now covers `next-bundle-optimizer` and `next-partial-prefetching-optimizer`

## What's New in v1.5.0

Aligned with `next@16.3.8` and the September 2026 security release:
- **Version floor** — recommended range is `next@^16.3.8`; the 16.3.x patches since 16.3.0 carry critical, high and medium security fixes (see `security-patterns` and `setup`)
- **Previous-model route config is now labelled** — every `export const revalidate` / `dynamic` / `dynamicParams` / `fetchCache` example states that it works only without `cacheComponents`; with `cacheComponents: true` those options are removed and `'use cache'` + `cacheLife()` / `cacheTag()` replaces them (migration table in `data-fetching/references/cache-components.md`)
- **Troubleshooting** — "Dynamic server usage" under Cache Components is fixed with `<Suspense>` around the runtime-API reader, not `force-dynamic`
- **Caching details** — `fetch` tags need `cache: 'force-cache'`; `'use cache: private'` is browser-only and never part of the static shell; `experimental.cachedNavigations` is automatic under `cacheComponents`
- **Auth** — Auth.js now lives under Better Auth: a new "Better Auth (recommended for new projects)" section; Auth.js v5 stays documented as beta, maintenance-mode
- **New 16.3 surface** — `io()` from `next/cache`, the `instant` / `prefetch` segment configs, per-link prefetching, view transitions, and the first-party agent skills (`next-dev-loop`, `next-cache-components-adoption`, `next-cache-components-optimizer`, `next-partial-prefetching-adoption`)
- **Tooling** — Vitest 5 requirements (Node >= 22.12, Vite >= 6.4), experimental Rust React Compiler caveats, `instant()` E2E helper needs `baseURL` and `exposeTestingApiInProductionBuild` against `next start`

## What's New in v1.4.0

Full alignment with Next.js 16.3:
- **proxy.ts** — `middleware.ts` is deprecated; all routing, auth, and CSP examples now use the `proxy` convention
- **Stable error APIs** — `retry` prop and `catchError` from `next/error` (formerly `unstable_*`)
- **Caching APIs** — `revalidateTag(tag, profile)` (single-arg form deprecated), new `updateTag()` and `refresh()` Server Action APIs, `cacheComponents: true` prerequisite for `use cache`, new Cache Components / Instant Navigations reference
- **`next lint` removal** — linting recipes migrated to the ESLint CLI / Biome; `next typegen` for CI type checks
- **Turbopack default** — dev and build default to Turbopack; bundle analysis via `next experimental-analyze`
- **next-devtools-mcp 0.4.0** — 4-tool surface (`nextjs_index`, `nextjs_call`, `nextjs_docs`, `browser_eval` gateways); `init`/`upgrade_nextjs_16`/`enable_cache_components` removed
- Next 16 image defaults, parallel-route `default.tsx` requirement, Node 20.9+ / TS 5.1+ minimums, Tailwind v4 and zod v4 example updates

## What's New in v1.3.0

Added 7 new skills covering production-ready patterns:
- **Project structure** — scalable folder organization for small to large apps
- **Error handling** — error boundaries, recovery, and loading states
- **Form handling** — Server Action forms with validation and optimistic UI
- **Security** — CSP, CSRF, XSS prevention, environment variable safety
- **Authentication** — session management, proxy guards, RBAC
- **API design** — Route Handlers, streaming, webhooks
- **Testing** — Vitest unit tests, Playwright E2E, mocking patterns

## Related

- [`next-devtools-mcp`](https://github.com/vercel/next-devtools-mcp) — Vercel's official MCP server for Next.js runtime diagnostics
- [Next.js Documentation](https://nextjs.org/docs) — Official framework documentation
- [Better Auth](https://www.better-auth.com) — Authentication library for new Next.js projects (Auth.js is now part of Better Auth)
- [Auth.js](https://authjs.dev) — Existing Auth.js v5 projects; migration guide to Better Auth
- [Vitest](https://vitest.dev) — Unit testing framework
- [Playwright](https://playwright.dev) — E2E testing framework
