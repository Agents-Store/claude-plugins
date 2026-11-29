# A new domain, API host or production folder

Goal: a key to your own service stops asking, or a new production folder starts asking.

1. Find what asked. The reason of a secrets prompt names the host: `curl sends $DEPLOY_API_KEY to api.example.com, which is not the service that key belongs to`.
2. Decide which option fits:
   - a whole domain of yours, subdomains included: `trusted_domains` gets `example.com`;
   - one API host where other tenants share the domain too: `trusted_api_hosts` gets `deploy.example.org`. A DELETE request to a host in this list asks, and so does a destructive call of a Dokploy-style `/api/<router>.<action>` route there;
   - a folder: `production_paths` gets the absolute path.
3. Edit the options through `/config` or `/plugin`, not by hand in the settings file: the settings file is a guarded path and a write to it asks.
4. Check with a payload, as in `first-install.md`: the command that asked now gives `{}` (domains and hosts) or `ask` (production paths).
5. Never add a domain that serves other people's content (a storage service, a page host) as a whole domain: list the exact host instead.
