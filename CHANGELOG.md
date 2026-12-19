# Changelog

Releases before 0.7.0 are summarised in `README.md` and `AGENTS.md`.

## 0.7.0

Engine control and interactive performance (issue #6), plus a fix to `min_sep` that moves placements. With
`min_sep=0` and every new option unused, `full`, `fast` and `max` return the same bytes as 0.6.2. The exceptions
are inputs 0.6.2 got wrong: holes it could not cut at the sheet's edge, degenerate outlines that crashed it,
allowed angles above a million degrees (now reduced by full turns first), and an NFP `column_weight` so large
that the ranking overflowed.

### Placement change: `min_sep` is now a true minimum

- The offset behind `min_sep` cut slightly inside rounded corners, so parts typically sat up to 0.125 % of
  `min_sep` too close to each other, to the container or to a hole (under 0.0005 at `min_sep=0.375`). Where a
  notch or step was small compared with `min_sep` they could sit much closer. The true gap is now never below
  `min_sep`, up to floating-point rounding.
- The same outlines could also reach too far out, or fail and leave the part unplaced. Parts with small
  burrs, notches or steps now reserve what they need and no more.
- A hole within half of `min_sep` of the sheet's edge was ignored, so parts could sit up to half of `min_sep` too
  close to it. It now keeps its full clearance.
- A hole across or beside the sheet's edge no longer leaves the whole sheet empty when cutting it at the edge
  gives a line or a self-touching outline.
- Degenerate outlines no longer crash the call. Those with all points on one horizontal or vertical line (which can
  also be what is left of a hole that only touches the sheet's edge), with a NaN or infinite coordinate, or too
  large to square their lengths count as malformed. Parts that are tiny next to their own coordinates, and parts
  and sheets thinner than about 1e-6 with `strategy="nfp"`, now work.
- A thin slot in a part or sheet with more than 32 vertices can no longer be lost when its outline is simplified.
- A sheet that `min_sep` splits at a narrow neck now uses its largest piece, not an arbitrary one.
- Layouts with `min_sep > 0` can therefore differ from 0.6.2. Four of the 20 historical golden cases were
  re-blessed: `separated-squares`, `decimated-circles`, `decimated-curved-container` and
  `nfp-decimated-circle`. Each places the same number of parts as before.
- A 0.6.2 layout passed back as `fixed` can be rejected, because some of its gaps are short.

### Options that change layouts (opt-in)

- `separation_effort="bounded"` with `max_failed_inserts` (default 1): a leftover search that stops after a
  fixed number of failed inserts, trying the most promising part types first. On the 13-type over-subscribed
  benchmark it costs 6-19 billion instructions against 106-141 for `"fast"`. Utilisation is 0-1.1 points lower with
  `strategy="nfp"` and 1.8-4.2 points lower with `"sampling"` (4 seeds).
- `fixed=[(item, x, y, rotation), ...]` on `nest` and `PreparedParts.nest`: pinned parts, placed first, never
  moved, counted toward `qty`. Unusable pins raise `ValueError`. Not available on `nest_multi`.

### Options that never change layouts

- `cancel=CancelToken()`: stops a call from another thread. It raises `ironnest.Cancelled` and never returns a
  partial layout.
- `progress=callable`: phase, start and placement counts at fixed work boundaries. It may be called from an
  engine worker thread. An exception it raises stops the run and propagates.
- `max_threads=`: caps worker threads.

### Faster, same bytes

- `prepare(strategy="nfp")` builds the pairwise NFP table on all cores (3.9-4.4x on a 24-pose, 362-vertex cone
  sector, 10-core Mac).
- `max` with several restarts densifies the winning start in place instead of re-running it.
- The leftover search and densification stop early when the remaining footprints provably cannot fit.

### Prepared handles

- `PreparedParts.nbytes`, `to_bytes()`, `from_bytes()` and pickling. A blob loads only in the exact ironnest
  version that wrote it.
- Using one handle from several threads at once is now a documented guarantee.

### Rust API

- `NestError` gains `Cancelled` and `InvalidFixed`; `SeparationEffort` gains `Bounded`. Exhaustive matches on
  either need a new arm.
- New entry points: `nest_controlled`, `nest_multi_controlled`, `nest_prepared_controlled`,
  `prepare_controlled`. Existing signatures are unchanged.
