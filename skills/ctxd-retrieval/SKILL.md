---
name: ctxd-retrieval
description: Search, paginate, read, and verify evidence in ctxd when answering questions from tracked documents. Use for ctxd CLI or MCP retrieval; do not use for ordinary repository source-code search.
---

# ctxd retrieval

Use ranked search to find candidates, then verify claims in documents. Search
previews and grep lines are leads, not a substitute for reading source context.

1. Choose the narrowest authorized source prefix that can contain the answer.
   Use `tree` only when the available roots are unknown.
2. Split a multi-part question into the facts it requests, including entities,
   qualifiers, dates, products, and sources. Search first with the complete
   question. The default 20 results and eight previews are normally appropriate;
   do not reduce them before seeing the first page.
3. When `next_offset` is returned, inspect at least the next page using the same
   query, prefix, and `index_revision`. Continue further when neither page has
   evidence covering every requested fact.
   If `candidate_pool_stopped_by=limit`, issue a narrower query for unresolved
   qualifiers rather than treating absence from the bounded pool as proof.
4. After the first two pages, issue focused indexed searches for unresolved
   facts using their distinctive entity and qualifier. Use no more than three
   focused follow-ups. For lists or completeness questions, diversify across
   relevant documents and sources instead of repeatedly reading near-duplicates.
5. Read at least one promising returned path before answering. Prioritize hits
   with `recommended_action=read`, matching titles, and `matched_terms` covering
   different parts of the question. For multi-part or conflicting evidence,
   read enough documents to resolve each part and determine which material is
   current, approved, draft, example, or superseded.
6. Use grep after ranked search and reads when an exact identifier, number, or
   phrase remains unresolved. If grep returns `next_cursor`, resume with the
   same pattern and prefix. Read an exact path returned by that grep before
   using the match, even if another document was already read.
7. Before answering, map each requested fact to a document you read. Answer only
   from verified content, state unresolved gaps instead of inferring them, and
   return the supporting ctxd paths or document IDs.

CLI equivalents:

```sh
ctxd files search "<complete question>" --prefix <prefix>
ctxd files search "<complete question>" --prefix <prefix> \
  --offset <next_offset> --index-revision <index_revision>
ctxd files read <returned-path>
ctxd files grep "<exact term or regex>" --prefix <prefix> --timeout-seconds 10
```

For MCP, use the tools with the same names and fields. Do not broaden a prefix
past the user's authorized or requested scope.
