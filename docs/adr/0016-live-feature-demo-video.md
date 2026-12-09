# 16. Record live feature demos after OpenShift tests

## Status

Accepted for implementation. OpenShift rollout awaits updated worker and renderer images.

## Context

Executive videos render reviewed reports and test evidence after the workload has finished. A project feature can be demonstrated only while the tested deployment is available. The standalone recorder currently shows topology and sanity checks.

## Decision

After all recorded tests pass on OpenShift, the PoC worker authors and runs one bounded CLI or UI scenario. The worker verifies the feature outcome and the recording, then publishes the reviewed clip to the configured artifact folder. The canonical report includes the durable link before teardown. Capture and publication have their own outcomes and leave the original test verdict intact.

The worker first writes a storyboard of one to four use cases drawn from the evaluation, plan and passing tests. Every chapter names the scenario that passed in the same execution, and capture rejects any other. The video targets product managers, CTO office stakeholders and business unit managers, so the storyboard states the problem, each use case's business value and a takeaway limited to what the run verified. The recorder shows an opening card, a card per chapter, plain-language step captions that turn green only after their checks pass, and a closing card with the verified results. It writes a measured timeline. Narration cues use those times instead of estimates from frames.

The optional executive renderer receives the exact reviewed clip in its hashed input archive. It appends the clip after the slides and retains the original narration and captions. Input archives without a clip keep the existing render path. An append failure preserves the slide video and records that the clip was omitted.

## Alternatives considered

- Record with the executive renderer. This would give the offline renderer access to the live workload and make its timing depend on cluster teardown.
- Record only with the standalone topology recorder. This would require rediscovering the run and coordinating publication separately from the canonical report.

## Consequences

The PoC worker image includes Chromium and video validation tools. Review the footage before publishing it or sealing it into a presentation package. The capture timeout limits how long teardown waits. Configure the artifact folder for a durable link. Deploy a compatible renderer digest to use the optional clip in executive output.
