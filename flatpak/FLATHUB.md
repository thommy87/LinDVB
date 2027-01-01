# Publishing LinDVB on Flathub

Flathub builds the Flatpak from its own repository,
`flathub/io.github.thommy87.LinDVB`, for x86_64 and aarch64, and offers updates
to everyone who installed it. This page lists what LinDVB has to meet and what
the maintainer does by hand. Requirements:
<https://docs.flathub.org/docs/for-app-authors/requirements>.

## Generative AI rules

Flathub's [generative AI policy](https://docs.flathub.org/docs/for-app-authors/requirements#generative-ai-policy)
decides how the submission is made:

- The Flathub manifest must not contain AI-generated or AI-assisted content,
  even when disclosed. `flatpak/io.github.thommy87.LinDVB.yml` in this repository
  was written with AI and is used only for the bundles of GitHub releases; it
  must not be copied or converted into the Flathub manifest. The maintainer
  writes the Flathub manifest (and `flathub.json`, if any) by hand.
- AI tools must not open or automate the submission pull request, nor write its
  commit messages, description, review comments or replies.
- AI-generated parts of the app must be disclosed with their extent:
  [docs/AI.md](../docs/AI.md). Link it in the submission.

## Status of the requirements

Met in this repository:

- App ID `io.github.thommy87.LinDVB`, matching <https://github.com/thommy87/LinDVB>
  (verified through the GitHub account `thommy87`).
- MetaInfo `data/io.github.thommy87.LinDVB.metainfo.xml`: passes
  `appstreamcli validate`; licence GPL-2.0-or-later as in `LICENSE`; screenshots,
  brand colours, OARS rating and release notes per version
  (`packaging/metainfo-releases.py` fills them from `lindvb/changelog/`).
- Desktop file and SVG icon (`data/lindvb.svg`, installed under the app ID by
  `rename-icon`).
- Built entirely from source; Google's Widevine module is never shipped, LinDVB
  downloads it only on request (as Firefox and Chromium on Flathub do).

Open before a submission:

- **Development history**: Flathub generally rejects apps that have existed only
  for a short time. LinDVB started on 2026-10-31.
- **Translations**: machine-generated translations are not allowed. The Flathub
  build has to leave out the languages that no native speaker has reviewed
  (all except English for now; German can be reviewed by the maintainer).
- **aarch64**: Flathub builds for aarch64 as well, but CI builds and tests only
  x86_64. Either test aarch64 or limit Flathub to x86_64 with `flathub.json`.
- **Permissions** reviewers usually ask about:
  - `--device=all`: DVB tuners are `/dev/dvb/adapter*`, which no narrower
    permission covers (the GPU alone would be `--device=dri`).
  - `--system-talk-name=org.freedesktop.login1`: optional standby or power-off
    after a timer recording, and a logind sleep inhibitor while a recording
    runs; there is no portal for either.
  - `--talk-name=org.freedesktop.ScreenSaver`: no screen saver during
    playback on desktops that do not act on the portal's idle inhibitor
    (KDE Plasma, Xfce and others).
  - `--filesystem=xdg-videos` / `xdg-pictures`: recordings and screenshots.
  - `--filesystem=/run/lirc`: the lircd socket for remote controls.
- **Update check**: a Flathub build must write
  `{"package":"flathub","channel":"release"}` to
  `share/lindvb/lindvb/_build.json`, so LinDVB leaves updates to Flathub
  (`lindvb/updatecheck.py`).

## Submission (by the maintainer)

1. Write the manifest `io.github.thommy87.LinDVB.yml`, with LinDVB taken from a
   release tag (`type: git`, `tag` and `commit`).
2. Fork <https://github.com/flathub/flathub> **with all branches** (untick "Copy
   the master branch only"), create a branch from `new-pr`, add the manifest.
3. Open a pull request against `new-pr`, titled "Add io.github.thommy87.LinDVB",
   with the AI disclosure. A test build starts with a `bot, build` comment.
4. Once merged, Flathub creates `flathub/io.github.thommy87.LinDVB`. Each later
   release is a pull request there that updates the tag and commit.

Keep the MetaInfo up to date with a `<release>` entry per version, then run
`packaging/metainfo-releases.py`: Flathub shows it as the version history.
