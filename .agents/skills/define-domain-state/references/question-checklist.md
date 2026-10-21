# Question checklist for define-domain-state

Ask in order, one per message. Skip a question the user already answered in
CONTEXT.md or the grill session, and say where the answer came from. Each
question names the requirement and the failure it prevents.

## A. Scope (R0a, R0c)

1. Who edits this noun, a human, an agent, or both? Both plus "outlives any run"
   is domain state. Otherwise it is run state, cache or identity, and it is out.
   (Prevents a turn lock or a Letta conversation id becoming an aggregate.)
2. Is there a second copy of it anywhere (annotations, search index, rendered
   markdown, a browser copy)? Name the one system of record. Everything else is a
   projection (R0c, R32). (bid-buddy merged two stores on read.)
3. Is the user-visible outcome of a run (status, duration, error) needed? It is an
   append-only run record item (R6c), and the queue stays outside.

## B. Structure (R1-R5)

4. What is the unit that is versioned, locked, authorised and shown as history?
   That is the aggregate (R1). Is nothing transacted across two of them?
5. Which things are addressed in conversation ("the third claim in section 2")?
   Each gets an id, down to paragraph-level blocks (R2). Content matched by text
   is not an address.
6. Which structures have no identity of their own (a cost breakdown, a contact
   block)? Value objects, patched by field (R2b).
7. Does the aggregate have a human handle that can be renamed (a slug)? Keep it
   separate from the immutable id (R1).
8. Which ordered collections exist? Order is the `move` operation. Is any
   "rank" really judged priority? Then it is an open field with a tie policy (R3).
9. Which references cross items or aggregates? For each, choose the archive
   behaviour: `restrict`, `keep` or `nullify` (R4b).
10. Is any content written by another kind of actor at a different rate (reader
    comments)? Make it a child aggregate (R4c).
11. Does any item hold binary content? Use an asset ref (R5).
12. Are ids ever supplied by the caller today? They are server-minted, and retry
    safety comes from `op_id` (R2c).

## C. Fields and roles (R9, R10)

13. For each field: open, guarded, derived or immutable? Ask "who may change it".
    Decisions, approvals and locks are guarded. Counts and totals are derived.
14. What roles exist (owner, editor, agent author, agent reviewer, viewer)? Does a
    reviewer add challenges without editing the claim?
15. Does authority come from a scope that already owns the aggregate (a
    Collection, a Property)? Then the Authorizer port derives it (R10, D5).
16. Which fields must change together? One named verb sets them (R6), and it
    declares `elevated` roles if it writes a guarded field (D11).

## D. Operations and concurrency (R11-R17b)

17. Which verbs does the domain need beyond create, update, update_root, move,
    reparent, set_verdict, transition and batch (R11)?
18. For each operation: can it overwrite another writer's content? Yes means
    `strict`, no means `commutative` (R15). Unsure means `strict`.
19. Do an agent turn and an orchestrator ever write the same aggregate? Consider
    the turn lock (R17b), and keep `strict` checks for non-agent writers.
20. Does any operation want to call an LLM? It may not. It enqueues work and
    returns a run record (R28c).
21. Is there a whole-object import path for humans? If so it needs a role and a
    `base_version` (R12). The agent surface never gets one.

## E. Lifecycle and decisions (R6-R6e)

22. Which statuses exist, which transitions are allowed, by which role, under
    which guard? "No lifecycle" is allowed (the blog today). Ask whether a draft
    to published step is a product decision, and leave it to the user.
23. Which invariants tie a status to its payload (answered has an answer)? Put them
    on the model (R6b).
24. Can an item depend on something not ready (a source still ingesting)? It is
    `pending_<dependency>` and completed by a hook, never dropped (R6d).
25. Where does the system need a human answer? A decision request item with a
    recommended answer and a blocking flag. Does a timeout fall back to the
    recommendation, marked as timeout (R6e)? Operator-initiated ops never block on
    an open request.
26. What does "dismiss" mean here? Dismissed items stay readable and restorable
    (R11 `set_verdict`). Hard delete exists only for unreferenced items, by the
    owner.

## F. Views and derivations (R27-R28c)

27. What does the agent need to see in one small read? That is the outline (R26).
28. Which answers are computed on read (totals, gaps, progress)? Declared views
    (R27). Nothing stored that can be derived.
29. Which derived items are expensive or judgement-made? Store them with
    `derived_from`, flagged `regenerable` when a source changes (R28b).
30. Does a view encode a rule of taste? Move it to the agent's blueprint (R28).

## G. Guards and citations (R13b, R29-R32)

31. What must be refused before commit (secrets scan, missing asset, minimum one
    block, entity match)? Each is a guard that checks and never rewrites.
32. Does any item make a claim about a source? Then it carries citations to
    Documents already ingested in an mdrag collection. Bare URLs are not
    citations. Quotation is required and checked (R30b). The id field is named
    `document_id` and holds the Mongo `_id` (R30c).
33. Which collection do citations resolve in? Ask the user. Never default it.
34. Should citations be mirrored into mdrag as Annotations (R32)? Mirror failures
    never fail the write.

## H. Storage and versions (R7, R36, R37)

35. Transactional store, or files and git? Files need the R37 rules.
36. Is there existing data to upcast? Set `schema_version` and write the migration
    in the domain module (R7).

## Close-out

Confirm the level the first release targets (L0-L3, spec section 11) and which
requirements are deferred. List every open question in the ADR stub, and update
CONTEXT.md terms the interview sharpened.
