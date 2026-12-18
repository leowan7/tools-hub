# tools-hub — handoff 2026-12-17 (Germinal integration finish)

Germinal, the epitope-targeted nanobody design tool, is built and the known defects in it
are closed. The important one was that the residues a customer names as their epitope were
never translated into the numbering the design engine actually uses, so a run could have
aimed at the wrong part of the target and still reported success. A review of the whole
change also found that a customer buying ten design attempts would only have got four,
because the count never reached the container. Both are fixed and pinned by tests. The
whole thing sits uncommitted on `feat/germinal-tool` and needs Leo's go-ahead before it
lands; no Germinal run has ever executed on this account, so every time and cost figure in
it is still reasoned rather than measured.

## Done this session
- The customer's epitope is now translated into the coordinates the design engine reads,
  using the same code the pre-payment panel uses, so what the page promises and what the
  run does cannot drift apart. A hotspot the structure does not have is refused before any
  design work starts instead of hours into a paid run.
- Fixed a billing-versus-delivery bug the code review caught: ten trajectories bought,
  four run, stopping after two accepted designs. The run size now reaches the container,
  and a test fails if it stops doing so.
- The pre-payment preview had two competing lookup tables for which tool gets which
  cleanup. The second had no callers at all and had already fallen two tools behind;
  deleted, with the reasoning left in its place.
- Refreshed the checksum lock on the shared PDB-cleanup module, which this work edits.
  I first reported it as having been stale before this work started; that was wrong. It
  matched trunk exactly and was stale only against the already-edited working folder.
- Rewrote the customer-facing copy that overstated what this build does. It no longer
  claims the published filter set runs, and the near-miss counts it promises are now
  actually shown on the results page.
- Corrected every wrong figure in the comments: the session ceiling, the cost of a
  full-length run, the GPU requirement, the runtime spread, the parameter-file size, and
  three stale citations in the scoping document.
- Full test suite green in both halves, apart from one failure that was already there
  before this work and is recorded as such.

## Next steps
- Decide whether this gets committed. Everything is in the working folder, nothing is
  staged beyond the new files, and `docs/LICENCE-AUDIT-COMMERCIAL-USE-2026-12-08.md` must
  stay out of any commit because another session is editing it.
- Run the first small paid trial on a real target whose numbering does not start at 1.
  That is the one thing that tests the epitope fix end to end, and no cheaper check exists.
- Decide whether to tighten the shared pre-payment residue check (see Notes) — it affects
  four other live tools, so it is a change to them rather than to Germinal.

## Blocked / waiting on
- Needs your decision on whether to commit the Germinal work to the branch.
- Awaiting your approval for the first paid GPU run; nothing in this tool has been
  measured without one.

## Notes
- **Left unfixed, deliberately.** A hotspot on an unusual modified residue is approved
  before payment and then refused by the container. The pre-payment check and the cleanup
  step disagree about which residues count. It fails safely — it refuses rather than
  designs the wrong thing — and the wasted spend is a container start, not a design
  attempt. The check is shared with four other paid tools whose containers cannot be
  inspected from this repo, which is why it was not touched.
- **Left unfixed, deliberately.** A run that hits the six-hour ceiling reports an error
  rather than a result. This is copied verbatim from two tools already in production, so
  changing it here would make Germinal the odd one out on a path no run has reached.
  Designs that already streamed are safe either way.
- **Not re-proven this session.** The licence patch series, which strips the two
  non-commercial dependencies, was run against a real upstream checkout earlier in the
  session's lifetime but not in this one — there is no checkout on this machine. It rests
  on that earlier run plus the unit tests.
- **Concurrent churn.** Another session deleted an untracked `internal/` folder while a
  test run was in progress. That accounts for seven transient failures in one run, and
  three comments that cited a file inside it now rest on upstream's own documentation
  instead. Nothing in that folder was ever tracked.
- Longer technical notes for the sibling sessions are in the shared side-session notes
  folder, under `germinal-hotspot-translation.md`.
