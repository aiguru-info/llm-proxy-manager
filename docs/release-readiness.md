# Gateway release review

**5.23.81 is a source candidate.** A successful build alone does
not establish that an image has been published or that a running cluster
has been upgraded. Keep a separate record of the commit, image digest,
platform and result for each environment. Leave credentials, user data
and deployment details out of public release notes.

## What changes for operators

- If you use integration chat, check new and existing key tool lists on
  every node. Verify an empty list denies all tools and a limited list
  allows only its entries. Confirm spending updates after two full syncs.
  Older gateways can still reject some legacy tool lists.

- The dashboard limits ordinary accounts to health, personal settings,
  the routing guide and My Compliance. Administrators should refresh
  open tabs. Configured secrets are masked in Settings and excluded from
  peer comparisons. Replace a saved value only when you intend to change it.
- Existing SSO accounts require a unique full address verified by the
  identity provider. Review address assignments before rollout. Local
  password access retains its existing default. The optional email rule
  and its permanent administrator history replicate between upgraded
  peers. A disconnected node can enforce an older rule.
- Account edits invalidate pending reset links. Verify a replacement
  administrator's local sign-in before changing an existing account.
  New sessions are bound to the account revision used at sign-in.
  A rollback to an older binary also restores its session rules. Keep
  the node isolated until you have verified invalidation.
- Check per-key tool permissions, spending limits, emergency stop and
  activity capture on every node. Policy receipt and a fresh spending
  snapshot are separate checks. A successful health response cannot
  establish either one.
- Supported Codex requests preserve the order of input text and images.
  Confirm the destination can receive the data before sending images.

See the [change history](../CHANGELOG.md) for individual source revisions
and [operator help](operator-help.md) for access and integration details.

## Evidence required before publication

The voice dependency pins an older UUID package. In the reviewed build,
recognizer IDs use version 4 without a caller-supplied buffer. The
[upstream advisory](https://github.com/advisories/GHSA-w5hq-g745-h8pq)
remains open in the dependency audit. Recheck the shipped bundle when
changing this integration.

1. Match the reviewed source tree to the exact branch and passing CI
   revision. Check the version, imports, lint, unit tests, browser and
   integration suites. Review every skip. Record Windows and accelerator
   coverage separately from simulated model responses.
2. Build from reviewed inputs. Inspect tracked files, history, dependency
   changes, image configuration and every image layer. Resolve any private
   content or unreviewed executable install step before publication.
3. Follow [standalone setup](deployment.md#standalone-docker-installation)
   with empty volumes, a private configuration and no upstream access.
   Check anonymous denial, ordinary and administrator pages, and isolation
   between two test keys. Confirm the ingress blocks public metrics.
   Recreate the gateway and verify the same persistent data and permissions.
4. Rehearse the [upgrade and recovery procedure](deployment.md#backup-upgrade-and-recovery)
   with disposable data and matching old and new images. Test edits and
   revocations during mixed versions. Check that rollback cannot silently
   restore access, lose policy history or replay pending work.
5. Confirm the registry namespace, visibility, release account and tag.
   Use an approved immutable version. Verify the remote manifest, pull
   by digest into a clean environment and compare the selected platform
   and image configuration with the tested artifact. Repeat the startup
   and access checks there before advertising the image.

## Rollout decision

Keep the previous image, private settings and consistent recovery copy
available. Verify an independent restore, free space, ingress configuration,
scheduled replacements and a safe drain. If activity is unavailable,
obtain a separate drain confirmation. Do not treat a missing count as zero.

After approval, drain one gateway and update that service only. Keep a
working peer available. Check ingress, health, restored accounts, policy
history, peer delivery and fresh spending snapshots before admitting
traffic. Use the [operator checklist](release-checklist.md). Stop on an
unexpected denial, stale revocation, changed access boundary or incomplete
recovery. Isolate the candidate, preserve diagnostics privately and return
traffic to the verified peer. Restore from matching backups only after
reconciling later restrictions and account changes.

Record the publication and rollout decisions separately. Retain the
timing, approver, tested digest, acceptance results, exceptions and
rollback outcome with the release evidence.
