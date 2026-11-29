# How to get LinkedIn Ads access

How to get LinkedIn access for a user who has never used the LinkedIn Marketing API. LinkedIn has no official MCP server, so the toolkit's `linkedin ...` commands are the only route. Facts read from LinkedIn's documentation on 2026-11-29; what LinkedIn does not state is marked UNCONFIRMED.

## What you need (variables)

| Variable | Where it comes from |
|---|---|
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | the Auth tab of your developer app |
| `LINKEDIN_AD_ACCOUNT_ID` | the nine digits in the address of Campaign Manager |
| `LINKEDIN_ACCESS_TOKEN` | written by `linkedin login` |
| `LINKEDIN_REFRESH_TOKEN`, `LINKEDIN_TOKEN_EXPIRES` | written by `linkedin login`; the refresh token only when LinkedIn issues one (UNCONFIRMED for the Development tier) |
| `LINKEDIN_ORGANIZATION_ID` | the digits of your Company Page; images, posts and a test ad account belong to it |
| `LINKEDIN_REDIRECT_URI` | the redirect URL registered in the app; the default is `https://example.com/` |

## Steps

1. Create a LinkedIn Company Page for the business, and an ad account for it in Campaign Manager with a payment method. An ad account links to one Company Page for good.
2. Create a developer app at `https://www.linkedin.com/developers/apps/new` and have the Page's super admin verify it (Settings tab, Verify).
3. In the app, open the Products tab and request Advertising API. LinkedIn reviews the request (days to weeks; no official figure). The status shows on the same tab.
4. After approval, open the Products tab, View Ad Accounts, Add Ad Account, and add your ad account.
5. On the Auth tab add the redirect URL. Put it in `LINKEDIN_REDIRECT_URI`, or use `https://example.com/`.
6. Write the ids and the client secret into `ads/.env`, then run `python3 ads/tools/ads.py linkedin login`, open the link, allow access, and run the command it prints with the address the browser ended on.
7. Check it: `python3 ads/tools/ads.py doctor --live --only linkedin`.

The access token lasts 60 days. Without a refresh token, run `linkedin login` again before the date it printed.

## Test account

An app may create one test ad account: `python3 ads/tools/ads.py linkedin create-test-account --yes`. It never serves and is never billed, so a full launch can be tried on it.
