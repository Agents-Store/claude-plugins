# The version answers and the catalogue carries data; the last assertion is wrong on purpose, so Hurl reports one failed assert.
GET {{base_url}}/rest/admin/application-version
HTTP 200
[Asserts]
jsonpath "$.version" exists

GET {{base_url}}/api/Products
HTTP 200
[Asserts]
jsonpath "$.data" count > 0

GET {{base_url}}/rest/admin/application-version
HTTP 200
[Asserts]
jsonpath "$.version" == "0.0.0"
