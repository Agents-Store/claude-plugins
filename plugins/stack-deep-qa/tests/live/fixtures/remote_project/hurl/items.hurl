# The fixture API answers: three items, then one of them by number. Every assertion is meant to pass.
GET {{base_url}}/api/items
HTTP 200
[Asserts]
jsonpath "$.items" count == 3
jsonpath "$.items[0].name" == "anvil"

GET {{base_url}}/api/items/2
HTTP 200
[Asserts]
jsonpath "$.name" == "rope"
