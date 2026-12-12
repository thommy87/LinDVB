# Use of generative AI in LinDVB

LinDVB is developed with the help of an AI coding assistant (Claude, by
Anthropic). This page says which parts that concerns and to what extent, as
software stores such as Flathub ask of the apps they distribute.

## Which parts

| Part | Written with AI | Notes |
| --- | --- | --- |
| Application code (`lindvb/`, `native/`, `plugins/`) | Nearly all | Features and fixes are specified, reviewed, tested and merged by the maintainer |
| Tests (`tests/`) | Nearly all | |
| Translations (`lindvb/po/`) | All languages except English | Machine-generated; not yet reviewed by native speakers |
| Documentation (`README.md`, `docs/`) | Most | |
| Packaging and CI (`packaging/`, `snap/`, `flatpak/`, `.github/`) | Most | |
| Metadata (`data/`: desktop file, MetaInfo) | Most | |

The git history shows the extent: most commits are authored by "Claude"; later
commits made in the same way carry the maintainer's name.

## How changes are made

The maintainer decides what is built, describes the change, reviews the result
in a pull request, tests it and merges it. Releases are approved and published by the maintainer
only after every package has been built, installed and tested.

## Not covered

- Third-party components keep their own authorship and licences, see
  [THIRD-PARTY-NOTICES.md](../THIRD-PARTY-NOTICES.md).
- The Flathub manifest in the `flathub/io.github.thommy87.LinDVB` repository is
  written by the maintainer without AI, as Flathub requires
  (see [flatpak/FLATHUB.md](../flatpak/FLATHUB.md)).
