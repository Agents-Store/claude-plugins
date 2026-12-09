# payloadcms-dev

Developer plugin for **PayloadCMS v3**. Packages Payload knowledge — collections, fields, globals, hooks, access control, authentication, queries, data management (trash/presets/folders), localization, adapters, Lexical, admin customization, jobs queue, plugin development, official plugins, Next.js integration, deployment, CLI, migrations, and end-to-end scenarios — so Claude Code can build with Payload confidently in any session.

## What's Inside

### 23 Skills

| Skill | When Claude triggers it |
| --- | --- |
| `setup` | Initial scaffolding, `payload.config.ts`, DB adapter selection, type generation. |
| `collections` | Designing `CollectionConfig` — slug, admin, auth, upload, versions, drafts, live preview. |
| `fields` | All field types, validation, virtual, conditional, blocks, join, with reference catalog. |
| `globals` | `GlobalConfig` for site settings, header/footer, nav — access, hooks, versions, `findGlobal`/`updateGlobal`. |
| `hooks` | Collection/field/global hooks, context flag, req threading, Next.js revalidation. |
| `access-control` | Collection/field/global access, RBAC, row-level Where filters, multi-tenant patterns. |
| `authentication` | Cookie/JWT/API-key/custom (OAuth/SSO) strategies, auth operations, verification & forgot-password emails. |
| `queries` | Operators, depth, populate, sort, AND/OR, Local/REST/GraphQL. |
| `data-management` | Trash (soft delete), Query Presets, Folders, and Group By aggregation. |
| `localization` | `localization` config, localized fields/relationships, fallback locales, locale queries, admin i18n. |
| `adapters` | Postgres / MongoDB / SQLite / D1, S3 / R2 / GCS / Azure / Vercel Blob, Resend / Nodemailer + transactions. |
| `lexical-editor` | Rich text customization — features, blocks, links/uploads, custom nodes, JSX rendering. |
| `admin-customization` | Custom React components, custom views, dashboard widgets, admin React hooks, doc locking, CSS. |
| `jobs-queue` | Tasks, workflows, retries, cron schedules, declarative `schedule`, in-process autoRun, external triggers. |
| `nextjs-integration` | App Router fetch, route groups, draft mode, live preview, ISR + revalidation, server actions. |
| `plugin-development` | Authoring `payload-plugin-*` packages: SWC build, hook preservation, multi-entry exports. |
| `official-plugins` | Installing & configuring `@payloadcms/plugin-*` — SEO, form-builder, search, stripe, multi-tenant, redirects, nested-docs, sentry, import-export, MCP. |
| `deployment` | Production build, Vercel / Docker / self-host, building without a DB, preventing API abuse, performance. |
| `cli-recipes` | `payload migrate`, `generate:types/importmap/db-schema`, `payload run`, `info`, `jobs:run`, `migrate:create/down/refresh`. |
| `troubleshoot` | Access bypass, hook loops, transaction breaks, type-gen failures, import-map errors. |
| `cms-migration` | Config-first workflow: WordPress / Contentful / Strapi / Sanity / Webflow → Payload. |
| `api-reference` | Local API method signatures, REST endpoints, GraphQL schema rules. (`disable-model-invocation`) |
| `examples` | 5 end-to-end scenarios: blog CMS, e-commerce, auth-only API, jobs worker, multi-tenant SaaS. |

### 1 Agent

**`payloadcms-developer`** — A Payload v3 specialist. Use it for multi-step work: designing collections + access + hooks together, debugging production issues across skills, authoring third-party plugins.

### 1 Command

**`/payloadcms-dev:scaffold [project-name]`** — Bootstraps a new Payload v3 project. Walks the user through DB adapter, template, package manager and coding-agent skill (`--no-agent` by default, so the run never waits on a prompt), runs `create-payload-app`, then explains the generated `.env` and admin-first-user flow.

## Installation

This plugin lives in the AGENTS.STORE public marketplace. From any Claude Code session:

```
/plugin install payloadcms-dev
```

Or add the marketplace and install:
```
/plugin marketplace add https://github.com/Agents-Store/claude-plugins
/plugin install payloadcms-dev@agents-store-claude-plugins
```

## Prerequisites

Once a Payload project is created with this plugin's `/scaffold` command, you'll need:

- **Node.js `^22.23.5 || ^24.22.3 || >=26.13.1`** (payload engines field since 3.94). Node 18 and 20 are not supported — use a current 22 or 24 LTS patch release.
- **pnpm 9+**, npm 10+, yarn 4+, or bun 1+.
- A database: PostgreSQL, MongoDB (replica set for transactions), or SQLite/libSQL.
- Optional: object storage (S3 / R2 / Vercel Blob / Azure / UploadThing) for production uploads.
- Optional: an email provider (Resend, SMTP-compatible service via Nodemailer).

## Quick Start

Inside a Claude Code session with this plugin enabled:

```
/payloadcms-dev:scaffold my-payload-app
```

Then prompt-driven work:

- "Help me design collections for a blog with categories, tags, and authors."
- "Add a beforeChange hook that auto-slugifies titles."
- "Write access control so authors only see their own drafts."
- "Build a complete payload-plugin-cloudinary package."
- "My afterChange hook is firing in a loop — fix it."

Each prompt triggers the relevant topic skill automatically based on quoted phrases in the user's request.

## Architecture Notes

- **No `.mcp.json`** — PayloadCMS is self-hosted per-project. No public SaaS MCP exists, and stuffing a self-hosted URL into a shared plugin wouldn't work for other users. Each developer wires their own Payload instance via `pnpm dev`.
- **No `userConfig`** — Payload secrets like `PAYLOAD_SECRET`, `DATABASE_URI`, `S3_*`, `RESEND_API_KEY` belong in the project's `.env`, not in plugin-level config. They vary per project and per environment.
- **Knowledge-only plugin** — file-based skills, an agent, and one scaffolding command. No external services, no auto-running code.
- **Targets Payload v3** (verified against 3.95.x, Dec 2026 — 3.90, 3.93 and 3.94.2 are security releases; see `authentication` → "Upgrade to 3.90" and `deployment`). Payload 4.0 (admin redesign, hierarchies in core, framework adapters/TanStack) is published as a beta/canary pre-release — **not for production**; revisit the folders/data-management and admin-customization skills when 4.0 goes stable.
- **Next.js compatibility** — `@payloadcms/next` 3.94.x and 3.95.x require `next >=16.4.5 <17` (and React `~19.0.9 || ~19.1.10 || ~19.2.9 || ^19.3.1`), or a patched 15.x line (`>=15.2.9 <15.3`, `>=15.3.9 <15.4`, `>=15.4.11 <15.5`); 15.5.x is not supported. Re-check with `npm view @payloadcms/next@latest peerDependencies.next`.
- **Breaking defaults covered since 3.89** — closed `payload-jobs` collection (3.89), and in 3.90: Stripe plugin `rest` object, API keys shown once (`useAPIKey: { reveal: true }`), upload hardening, Form Builder submission access, lexical 0.50 (import from `@payloadcms/richtext-lexical/lexical`).

## Source Material & Credits

This plugin adapts MIT-licensed content from the official [PayloadCMS skills repo](https://github.com/payloadcms/skills), then expands with material drawn from [payloadcms.com/docs](https://payloadcms.com/docs) and the [llms-full.txt](https://payloadcms.com/llms-full.txt) Payload provides for AI assistants. Adapted topics are re-organized into Agents Store's narrow-skill convention so each topic is independently triggerable.

## License

This plugin's structure and original prose: AGENTS.STORE conventions.
Adapted reference material from `payloadcms/skills`: MIT (see [LICENSE](https://github.com/payloadcms/skills/blob/main/LICENSE) upstream).

## Support

- Report skill issues or improvements: open an issue at the AGENTS.STORE marketplace repo or use `/plugin-creator:feedback`.
- Payload itself: [payloadcms.com](https://payloadcms.com) / [GitHub](https://github.com/payloadcms/payload) / [Discord](https://discord.com/invite/payload).
