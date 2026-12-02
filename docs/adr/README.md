# Architecture Decision Records

Each ADR captures one decision: its context, the decision itself, its consequences and the alternatives considered. To change a decision, add a new ADR that supersedes the old one. Don't rewrite history.

| # | Decision | Status |
|---|---|---|
| [0001](0001-expo-universal-client.md) | Expo (React Native) universal client | Accepted |
| [0002](0002-elixir-phoenix-core.md) | Elixir/Phoenix core backend | Accepted |
| [0003](0003-python-ml-service.md) | Python ML service for content understanding | Accepted |
| [0004](0004-rust-deferred-to-ranking.md) | Rust deferred, reserved for ranking/graph hot paths | Accepted |
| [0005](0005-managed-video-provider.md) | Managed video behind a provider abstraction | Accepted |
| [0006](0006-interpretable-ranker-persisted-traces.md) | Interpretable ranker with persisted traces | Accepted |
| [0007](0007-ledger-and-consent-from-day-one.md) | Ledger and consent from day one | Accepted |
| [0008](0008-polymorphic-content-model.md) | Polymorphic content model | Accepted |
| [0009](0009-creator-monetization.md) | Creator monetization (per-subscriber split, ad revenue share, tap-only attribution) | Accepted |
| [0010](0010-ad-placements-and-creator-analytics.md) | Ad placements (overlay / post-roll / labeled lead-in clip) and creator revenue analytics | Accepted |
| [0011](0011-feed-sessions-and-live-rerank.md) | Feed sessions (one per client feed) and live re-rank | Accepted |
| [0012](0012-interest-model-and-controls.md) | Interest model v1 (per-view deltas, decay) and user controls | Accepted |
| [0013](0013-single-machine-private-beta.md) | One machine for the private beta; prerequisites for clustering | Accepted |
| [0014](0014-label-shares.md) | Topic labels share an item (ranker v1.1), in ranking and learning; hard-off keeps raw confidence | Accepted |
| [0015](0015-explore-slots.md) | Explore slots (ranker v1.2, amended in v1.3): every 10th position for a topic area that's new to you; the Explore slider sets the rate | Accepted |
| [0016](0016-content-analysis-and-model-labels.md) | Content analysis and model labels: what's stored, shadow mode, staged rollout, the precedence rule and the gate | Accepted |
