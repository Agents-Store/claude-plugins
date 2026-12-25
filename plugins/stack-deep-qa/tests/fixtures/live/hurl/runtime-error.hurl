# A request that cannot be built: the variable is never defined, so Hurl stops with a runtime error and has no assertion to fail.
GET {{base_url}}/rest/products/search?q={{undefined_text}}
