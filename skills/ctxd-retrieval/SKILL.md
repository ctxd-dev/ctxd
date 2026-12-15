---
name: ctxd-retrieval
description: Search, paginate, read, and verify evidence in ctxd when answering questions from tracked documents. Use for ctxd CLI or MCP retrieval; do not use for ordinary repository source-code search.
---

# ctxd retrieval contract

Contract version: `ctxd-retrieval-v10`

1. Choose the narrowest authorized source prefix that can contain the answer. Inspect roots only when the available prefixes are unknown.
2. Split a multi-part question into its requested facts, including entities, qualifiers, dates, products, and sources. Start ranked search with the complete question.
3. When search returns next_offset, inspect at least the next page with the same query, prefix, and index_revision. Continue only when the inspected pages do not cover every requested fact.
4. When candidate_pool_stopped_by is limit, use a narrower query for unresolved qualifiers instead of treating absence from the bounded pool as proof.
5. After the initial pages and reads, make focused indexed searches for unresolved facts. Use at most the configured focused-follow-up limit. For lists or completeness questions, diversify across relevant documents and sources.
6. Treat search previews and grep lines as leads. Read an exact returned path before using it as evidence, and map every requested fact to a document that was read.
7. Use grep only after ranked search when an exact identifier, number, or phrase remains unresolved. Resume next_cursor with the same pattern and prefix, and read a returned path before using the match.
8. Preserve evidence qualifiers. Distinguish current or approved material from drafts, examples, proposals, and superseded material. State unresolved gaps instead of inferring them.
9. Return the supporting ctxd paths or document IDs used for the answer. Never broaden beyond the user's authorized or requested scope.

Default search policy: limit=20,
excerpt_bytes=1200, excerpt_limit=8.
Use no more than 3 focused follow-up searches.

## MCP mechanics

Use the ctxd tools named search, read, read_lines, and grep with the fields described by their schemas.

- `search(query=<complete question>, prefix=<prefix>)`
- `search(query=<same query>, prefix=<same prefix>, offset=<next_offset>, index_revision=<index_revision>)`
- `read(path=<returned path>)`
- `grep(pattern=<exact term or regex>, prefix=<prefix>, timeout_seconds=10)`

## CLI mechanics

Use ctxd files commands. Commands return JSON except plain read output; preserve returned pagination values exactly.

- `ctxd files search "<complete question>" --prefix <prefix>`
- `ctxd files search "<same query>" --prefix <same prefix> --offset <next_offset> --index-revision <index_revision>`
- `ctxd files read <returned-path>`
- `ctxd files grep "<exact term or regex>" --prefix <prefix> --timeout-seconds 10`
