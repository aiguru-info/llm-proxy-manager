# Release checklist — manual post-deploy verification

Complete the [release review](release-readiness.md) before rollout.
The optional release script creates tags and publishes source and image
artifacts. Review its destinations and publication order first. A source
archive cannot recover a database, a deployment configuration or a volume.

Use an authorized browser session for the checks below. Run write and
inference tests only in an isolated deployment or under a separate test
plan approved for that environment.

## Every release

- [ ] Check `GET /health` under the configured mount on each gateway.
      Verify status, version and the two aggregate provider counts. Use
      an administrator session for individual breaker states and peer sync.
      A half-open breaker still needs successful requests to confirm recovery.
- [ ] Verify anonymous denial for protected routes and ensure the metrics
      endpoint is restricted at ingress. If an older API mount is enabled,
      verify the same access rules there and check that retired routes stay closed.
- [ ] Log in on a real browser; the dashboard and the Routing/LMRH page
      render with no console errors.
- [ ] Spot-check the release's headline feature end-to-end.

## Voice — text-to-speech (v4.3+)

Headless Chromium has no audio device, so automated tests verify the
**wiring** (`/api/airi/speak` fires, a valid WAV comes back) but **not that
sound is actually produced**. This must be checked by a human (BUG-022):

- [ ] On the Routing page, turn on the **speaker toggle** (the 🔊 button by
      the AIRI input).
- [ ] Send a chat message to AIRI and wait for the reply.
- [ ] **Confirm Airy's answer is spoken aloud** and is intelligible.
- [ ] Send a second message while the first is still speaking → the new
      utterance supersedes it (Airy does not talk over itself).
- [ ] Tap the speaker button while it is speaking → playback stops.
- [ ] Known edge case to watch: browser autoplay policy. The speaker is
      enabled by a click (a user gesture), but playback is triggered later
      by a message-completion event. If a browser ever refuses to play,
      that is the autoplay policy — note it; the fix is to prime the
      `<audio>` element inside the toggle's click handler.

## Voice — input (v4.2+)

- [ ] Push-to-talk: tap the mic, speak, confirm the transcript fills the
      input (and does **not** auto-send).
- [ ] Hands-free: enable it, say "Airy …", confirm the command is captured.
