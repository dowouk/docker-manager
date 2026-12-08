<!-- Managed by dowouk/.github – edit there, not here. Delete this line to manage it locally. -->
# DOWO review conventions

This repo follows the [DOWO playbook](https://github.com/dowouk/.playbook). When reviewing a pull request, treat the following as intended and do not flag them.

## Changelog

- `CHANGELOG.md` follows Keep a Change Log with ISO dates: headings are `## [1.2.0] - 2026-10-25`, with no `v` and no titles.
- `## [Unreleased]` appears only while it has entries. A release PR moves its entries into the new dated section and removes the heading; the next feature or fix PR adds it back. A changelog with no `## [Unreleased]` section is correct.
- The file has no comparison links (`[Unreleased]:` or `[x.y.z]:` lines at the bottom). Their absence is correct.
- Only the groups Added, Changed, Deprecated, Removed, Fixed and Security are used, and empty groups are left out.

## Versions and releases

- Feature and fix PRs add a changelog entry under `## [Unreleased]` and never change the version.
- A release PR is titled `Release x.y.z`. It is the only PR that bumps the version, and it moves the `[Unreleased]` entries under `## [x.y.z] - YYYY-MM-DD`. A version bump in a release PR is expected.
- Dependabot PRs carry no changelog entry.

## Writing

- UK English spelling, and en dashes (–), never em dashes.
- "Keep a Change Log" is the playbook's name for the [Keep a Changelog](https://keepachangelog.com/) format. Do not flag the wording.
- Write review comments in UK English.
