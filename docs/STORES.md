# Snap Store, AUR and Flathub

The Release workflow publishes LinDVB to the GitHub release and, once their
logins are stored as repository secrets, to the Snap Store and the AUR. All
three accounts are free. Each secret is set once under
**Settings → Secrets and variables → Actions → New repository secret**.

The GitHub release carries no `.snap` file; the snap comes from the store.

## Snap Store

There are two kinds of builds in the store:

- **Releases** (`candidate`, `stable`) are built from the release tag by GitHub
  Actions, tested there and uploaded by the **Snap Store** workflow.
- **`edge`** is built by Canonical: snapcraft.io is connected to this
  repository, so every push to `main` is built on Canonical's build farm for
  the architectures under `platforms` in `snap/snapcraft.yaml` (amd64 and
  arm64). The builds are listed under <https://snapcraft.io/lindvb/builds>.
  Never release one of these by hand: pushes after a release carry the same
  version number but different code.

The connection to Canonical was made once at <https://snapcraft.io/lindvb/builds> ("Set up
build"), after registering the name at <https://snapcraft.io/register-snap>
with a free Ubuntu One account.

### Moving a release into `stable` (`SNAPCRAFT_STORE_CREDENTIALS`)

`edge` is the development channel; `snap install lindvb` installs from
`stable`. After publishing a release, the Release workflow calls the **Snap
Store** workflow: it builds the snap from the tag on an amd64 and an arm64
runner, installs it, runs `lindvb --self-check` (GTK, GStreamer elements, H.264
playback) and uploads the two tested files into `candidate`. A slow store
cannot hold the release back. After trying the candidate (`sudo snap refresh
lindvb --candidate`), run **Actions → Snap Store → Run workflow** with the tag
and the channel `stable`; that moves the same two revisions into `stable` and
refuses to if `candidate` serves another version.

The store login is needed for the upload and for `stable`:

1. On a Linux computer, create a login that may only release LinDVB:

   ```sh
   sudo snap install snapcraft --classic
   snapcraft export-login --snaps=lindvb \
     --acls package_access,package_push,package_update,package_release -
   ```

   It asks for the Ubuntu One e-mail and password and prints a long text.
2. Store that text as the secret `SNAPCRAFT_STORE_CREDENTIALS`.

Without the secret the workflow still tests the snap, then says so and
releases nothing.

### Interfaces the store has to allow

A snap that asks for a **super-privileged** interface is reviewed by hand, and
until that review is finished the store refuses to release it
(`resource-not-ready: Snap cannot be published due to inconsistent state.`) and
keeps the public page hidden. The store has granted LinDVB:

- `dvb`: connects automatically, so users need not run `snap connect lindvb:dvb`.
- `shutdown`: allowed, but only connected by hand
  (`sudo snap connect lindvb:shutdown`). Without it, standby or power-off after
  a recording does nothing in the snap (recorder.power_action logs the refused
  D-Bus call), and a running recording cannot block standby through logind
  (lindvb.powerinhibit then only asks the desktop session).
- `screen-inhibit-control`: connects automatically, not super-privileged. It
  lets playback keep the screen saver off (GNOME session manager and
  org.freedesktop.ScreenSaver).

- `raw-input`: only connected by hand (`sudo snap connect lindvb:raw-input`),
  it is not super-privileged. It gives the remote control receivers' event
  devices (Preferences ▸ Remote Control); without it the remote works through
  the window's keys only. lircd has no snap interface: its socket is not
  reachable from the snap.

Asking for any further interface, or for `removable-media` to connect
automatically, goes through the
[Snapcraft forum](https://forum.snapcraft.io/c/store-requests/19).

## AUR (`AUR_SSH_PRIVATE_KEY`)

1. Create a key pair on a Linux computer, without a passphrase:

   ```sh
   ssh-keygen -t ed25519 -N "" -C "lindvb AUR" -f ~/aur_lindvb
   ```

2. Register at <https://aur.archlinux.org/register> and paste the content of
   `~/aur_lindvb.pub` into "SSH Public Key" (or later under "My Account").
3. Store the content of `~/aur_lindvb` (the private key, starting with
   `-----BEGIN OPENSSH PRIVATE KEY-----`) as the secret `AUR_SSH_PRIVATE_KEY`.

The first release afterwards creates the package
<https://aur.archlinux.org/packages/lindvb>; later releases update it.
`.github/workflows/aur.yml` builds and installs the package in an Arch Linux
container before it publishes, and can be run by hand for a released tag.

## Flathub

No secret: see [flatpak/FLATHUB.md](../flatpak/FLATHUB.md).
