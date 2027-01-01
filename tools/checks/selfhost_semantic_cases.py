"""Pinned comparison outcomes for the bounded name resolver."""

CASES = {
    "tests/fixtures/selfhost-semantic-chain.crk": "match",
    "tests/fixtures/selfhost-semantic-literal.crk": "match",
    "tests/fixtures/selfhost-semantic-parameters.crk": "match",
    "tests/fixtures/selfhost-semantic-scopes.crk": "match",
    "tests/fixtures/selfhost-semantic-cross-scope.crk": "E101",
    "tests/fixtures/selfhost-semantic-forward.crk": "E101",
    "tests/fixtures/selfhost-semantic-unknown.crk": "E101",
    "tests/fixtures/selfhost-semantic-add.crk": "unsupported",
    "tests/fixtures/selfhost-semantic-bool.crk": "unsupported",
}
