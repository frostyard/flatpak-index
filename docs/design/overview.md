# The Frostyard Flatpak remote

Living document. Rationale: [ADR-0062](https://github.com/frostyard/core/blob/main/docs/adr/0062-make-desktop-suite-apps-standalone-flatpaks-with-opt-in-lodge.md).
Contracts: [`apps.json`](../../apps.json), [`frostyard.flatpakrepo`](../../frostyard.flatpakrepo).

## Overview

The repository publishes an OCI Flatpak remote on GitHub Pages, the format
Fedora's Flatpak registry uses. App repositories push their images and their
attestations to GHCR; this repository reads them anonymously, verifies them,
and writes the catalogue that `flatpak` reads. The approach follows
[tuna-os/flatpak-index](https://github.com/tuna-os/flatpak-index).

```
app release workflow ──► ghcr.io/frostyard/APP ──► build-index.py ──► index/static ──► Pages ──► flatpak client
        (attestation)                                  (verify)                      (live check)
```

## Design

**1. An app publishes an image.** Each app's CI builds its Flatpak, exports it
with `flatpak build-bundle --oci`, and pushes the image to
`ghcr.io/frostyard/APP`. The image carries the Flatpak ref, metadata,
AppStream data and icons as labels. The release workflow also attests the
image digest with `actions/attest-build-provenance`.

**2. The index verifies and lists.** This repository's
[publish workflow](../../.github/workflows/publish.yml) runs
[`scripts/build-index.py`](../../scripts/build-index.py). The script asks
GHCR, anonymously, for the images of every app in [`apps.json`](../../apps.json),
and for each tag it runs `gh attestation verify` on the digest. The index lists
an image only when all of these hold:

- The attestation comes from the release workflow that `apps.json` names in
  its `"workflow"` key, in the app's own repository.
- Its certificate names a `v*` tag as the source ref, and the same tag in the
  signer URI.
- It was built on a GitHub-hosted runner: the command passes
  `--deny-self-hosted-runners`.

Every manifest and config blob must also match its sha256 digest, so the
labels come from the verified image. The script writes `index/static`,
copies [`frostyard.flatpakrepo`](../../frostyard.flatpakrepo) from the directory
of the `--apps` file, and writes the landing page. The page omits install rows
for end-of-life rebases; the index still lists them. The deploy job publishes
that directory to GitHub Pages.

**3. A user installs.** `flatpak remote-ls` and `flatpak install` fetch
`index/static`, then pull the image from GHCR. GHCR wants a token even for
public images, which the `org.flatpak.Authenticator.Oci` authenticator named
in the `.flatpakrepo` file fetches.

**What is skipped.** An image that is missing, private or not a Flatpak is
skipped, with a warning; the Flatpak check comes after the attestation check.
A digest without a valid attestation is not a skip: the run fails and nothing
is deployed, so the last deployed site stays live.

A skip must not drop a listed app. After the build, the script reads the live
index from `LIVE_INDEX` (the `index/static` of the remote that
`frostyard.flatpakrepo` names). When an app of `apps.json` has 1 or more refs
in the live index and 0 images in the new build, the run fails and writes no
site, so nothing is deployed. The check is per repository: an app that keeps 1
image is listed, and the same ref in another repository does not make up for a
repository that lost every image. A live end-of-life ref is not lost when the
build lists the ref that it rebases to. A repository that is not in `apps.json`
is never compared. Each fetch of the live index carries a new query token, as
the live check does, so a stale Pages cache cannot hide a loss.
To retire an app, remove it from `apps.json` by a PR, as
[flatpak-index#20](https://github.com/frostyard/flatpak-index/pull/20) did for
Frostread. There is no override.

An unreadable live index fails the run too (a bad HTTP status, a network error,
a timeout, a body that is not an index). A guard that passes when it cannot see
the live state would let the very loss it exists for through. A failed run
keeps the last site live, so the cost is only a delay. HTTP 404 means that no
site exists yet, as before the first publish: the check skips, with a warning.

**End-of-life rebases.** An image can mark its ref as end-of-life in favour of
another ref (`flatpak build-commit-from --end-of-life-rebase`), so that
`flatpak update` moves users to a new app ID. The script lists such an image
only when its rebase chain ends at a listed ref that does not itself rebase.
It skips circular chains as well as chains with missing targets. If that would
drop an enrolled app from the live index, the build fails before writing the
site. One run can read the old `latest` and the new end-of-life tag, because
the app moves them one after the other; that run skips the end-of-life image
and keeps the old one, and the next run lists both. [`docs/runbooks/rename-an-app-id.md`](../runbooks/rename-an-app-id.md)
has the procedure.

**The staged catalogue.** The same script builds a catalogue for a test on a
real desktop, with a digest as the tag. That catalogue is served on the test
machine only and is never deployed: only `apps.json` is published.
[`docs/runbooks/stage-a-candidate.md`](../runbooks/stage-a-candidate.md) has the
procedure.

## Operational notes

**The live check.** After each deploy, the `verify` job rejects an artifact
with a broken rebase chain. It fetches `frostyard.flatpakrepo` and `index/static`
from the live site, compares them with the deployed artifact, and retries for
up to 15 minutes because Pages caches a file for 10 minutes. Then it adds the
remote with `flatpak remote-add --user` in a temporary folder and checks that
`flatpak remote-ls --user --all` lists each built ref with its digest. It uses
`--all` because `remote-ls` hides end-of-life refs without it, and a listing
alone cannot tell whether those rebases terminate. A failed check makes the
verify job red but does not undo the deploy.

**When it runs.** The workflow runs on every push to `main`, on a schedule,
and when an app dispatches it after publishing. Because it reads public images,
app repositories need no credentials for this one.

The schedule asks for every hour (`17 * * * *`), but GitHub delays and drops
scheduled runs. From 6 to 31 October 2026 it ran 124 times, 3 to 7 times a day,
with a median gap of 5 hours and a longest gap of 10.6 hours. Only the dispatch
publishes a release at once; the schedule is a fallback that can take most of a
working day.

GitHub stops scheduled workflows in a public repository after 60 days without
activity; a push or a manual run restarts them.

**Running the live check by hand.** Take the deployed artifact of a publish run
and compare it with the live site. Run this from the repository root, with
`RUN` as the run's ID:

```sh
gh run download RUN -R frostyard/flatpak-index -n github-pages
mkdir -p _built && tar -xf artifact.tar -C _built
python3 scripts/check-live.py --site _built --url https://frostyard.github.io/flatpak-index/
```

The check needs `flatpak`. It does not change your own Flatpak setup: it adds
the remote with `XDG_DATA_HOME`, `XDG_CONFIG_HOME` and `XDG_CACHE_HOME` set to
a temporary folder, and deletes that folder after each attempt. `--timeout` and
`--interval` change how long it retries and how long it waits between attempts.
`.gitignore` ignores `artifact.tar` and `_built/`.

## References

- Rationale: [core ADR-0062](https://github.com/frostyard/core/blob/main/docs/adr/0062-make-desktop-suite-apps-standalone-flatpaks-with-opt-in-lodge.md)
- Contracts: [`apps.json`](../../apps.json), [`frostyard.flatpakrepo`](../../frostyard.flatpakrepo)
- Procedures: [add an app](../runbooks/add-an-app.md), [stage a candidate](../runbooks/stage-a-candidate.md), [rename an app ID](../runbooks/rename-an-app-id.md)
- Org decisions: [`docs/org-adrs.md`](../org-adrs.md)
