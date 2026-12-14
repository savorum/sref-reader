# Changelog

Notable changes to SREF Reader. The distribution version is separate from the
SREF and unit-registry versions it implements.

## 0.6.1

Implements SREF 0.6.0 with unit registry 0.3.0.

- Unit conversions reject negative amounts except for temperatures.
- Same-unit conversions are exact, as are conversion steps that omit `exact`.
- Unit alias matching preserves leading and trailing whitespace.
- Recipe validation rejects duplicate asset paths after Unicode normalization and case folding.
- Archive validation rejects paths with multiple trailing slashes.

## 0.6.0

Released 2026-12-03. Implements SREF 0.6.0 with unit registry 0.3.0.

First release.
