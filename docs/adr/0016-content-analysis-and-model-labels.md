# ADR 0016: Content analysis and model labels

- **Status:** Accepted
- **Date:** 2026-11-30
- **Builds on:** [ADR 0003](0003-python-ml-service.md) (the ML service), [ADR 0012](0012-interest-model-and-controls.md) (hard-off and its meaning), [ADR 0014](0014-label-shares.md) (label shares)

## Context
Today only creators label their items. So a creator can get around a viewer's hard-off by leaving a topic off, and an item with no labels gives the ranker no topic signal at all. Phase 1b adds an ML service that watches and reads each item (ADR 0003, amended). This ADR decides what Phoenix does with what the service returns: what's stored, and how and when a model's labels may count.

Two facts shape it:
- **A label is only as good as its evaluation.** Raw similarity scores aren't probabilities. Before a topic's labels count, their precision has to be measured on labeled clips, and they need a calibration fitted there. Neither exists yet (Phase 1b M4).
- **Re-analysis has very different costs.** Extracting a video means fetching and decoding it, and minutes of Whisper on a CPU. Scoring is cheap, from text and stored embeddings. Prompts, calibration and the label policy will all change more often than the media.

## Decision

### What's stored (M3)
Each ready item is analyzed by Oban jobs on an `ml` queue that runs one at a time (`TSpec.Analysis`).
- **Videos are extracted** once they're ready: transcript and frame embeddings (`content_extractions`, `content_frames`). Frames are stored as float16 (`halfvec`), which moves a score by about 1e-3, far less than what separates topics, and halves the storage.
- **Every item is scored** from its caption, body, transcript and frames: raw per-topic scores per modality, with the versions that made them (`content_analyses`), and text embeddings (`content_embeddings`). Re-scoring after a caption edit or a change of prompts never needs the video again.
- **Only the latest analysis is kept.** Raw scores are JSON, about 25 KB per item. If that becomes a cost, the next step is one `real[]` per modality, in the prompts' topic order.
- **Stale work is discarded, not merged.** A caption edit bumps the item's `analysis_generation`, and a score made from older inputs isn't stored. A removed item keeps nothing: removal deletes it all in the same transaction, and every write checks the item under a lock (docs/review/concurrency.md, I40–I44).
- **Only the service's verdict counts against an item.** A permanent extraction error (the media can't be decoded, say) is stored with the item, and the caption is still scored. A failure on the input (`deadline_exceeded`, `media_tool_killed`, a media host that says the file isn't there...) is one of the job's attempts, and after the last one it's stored too. Anything else, from an outage of the service or the media host to a wrong secret or allowlist, is waited out without using up attempts or storing anything, for up to a day from the service's last answer about the item (I44). A nightly job queues items with no analysis again, including those whose jobs gave up, so a longer outage heals by itself; `mix tspec.ml.backfill` also re-queues what's stale or failed.

### Shadow mode, then stages
**Stage 0, shadow (M3).** Scores are stored, and labels are not. The service's label policy enables no topic (policy v0), and Phoenix writes nothing to `content_topics` whatever the service returns: its labels are kept on the analysis, unused.

**Topics are enabled one stage at a time,** each in its own PR with evaluation numbers:
- **Stage 1 (M5).** Model labels are written for enabled topics (`source = model`). They count only for *claims of absence*: hard-off, "new to you" (explore slots), and the dashboard's topic mix. An item whose first analysis hasn't landed is held back, for a capped time, from viewers who have switched off a model-enabled topic. That makes "nothing labeled X" hold for the enabled topics (ADR 0011).
- **Stage 2.** Model labels also count as *positive signal* (ranking and interest learning), under the precedence rule below.

**The precedence rule.** Claims of absence read every label source. Positive signal reads an item's creator and moderator labels when it has any, and its model labels only when it has none.
- An absence claim errs toward the viewer: any source that sees a topic can hide it.
- Positive signal errs toward the creator: a model's label doesn't dilute a creator's own labels' share (ADR 0014), and it fills in only where the creator said nothing.

### The gate
A topic is enabled only when its labels' precision on held-out labeled clips has a Wilson 95% lower bound of at least 0.7. That takes about ten clean predictions per topic. The fit and evaluation (M4) split clips into folds by clip, report recall alongside precision, and list topics with no examples. The numbers for each enabled topic go into its PR.

### What this doesn't solve
- **A deliberate mislabel still steers ranking.** A creator who adds a popular topic to an unrelated video gets that topic's affinity, as today. A confident model label that disagrees with the creator's labels is a Phase 2 moderation signal, not a correction here.
- **Hard-off covers only enabled topics.** For the rest, it still means "nothing *labeled* X by its creator", and the client says so.

## Consequences
- **Calibration can be fitted later, from stored data.** Raw scores and frames are kept, so changing the policy re-scores without re-extracting anything.
- **Model labels arrive one evaluated topic at a time,** never all at once.
- **Every analysis records its versions** (model ids, prompts, policy), so `--stale` finds what the service would now make differently.
- **The ML service is a dependency of nothing user-facing.** If it's down, jobs wait for it, for up to a day, the nightly backfill queues them again after that, and feeds are unaffected.
- **Costs:** an extra job per item and edit, and about 30 KB of storage per item (scores, eight frames, text embeddings).
