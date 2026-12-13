# The team server

kb's PostgreSQL for the whole team, on one Linux box: how it is set up, how developers are added,
what runs on it every night and every five minutes, and how to get a kb back from its backups.
Why it is built this way: [adr/0013](adr/0013-one-postgresql-server-a-database-per-developer.md).
Back to the [README](../README.md).

## What the box needs

- A plain Ubuntu (or any systemd Linux) with SSH and `sudo` for whoever sets it up.
- One stable name or address that every developer reaches over the VPN and from the office.
- About 2 GB of disk for the data and 14 nights of backups at five developers (a kb is about
  100 MB today).

Everything else comes from [server/](../server): a [system-manager](https://github.com/numtide/system-manager)
configuration that installs PostgreSQL 18 and kb's units through Nix. The box stays the
distribution it is; nothing of it is replaced.

## Setting it up

1. **Nix**, multi-user, with flakes (a fresh box may lack curl: `apt-get install -y curl`):

```sh
sh <(curl -L https://nixos.org/nix/install) --daemon
echo 'experimental-features = nix-command flakes' | sudo tee -a /etc/nix/nix.conf
sudo systemctl restart nix-daemon
```

   In an unprivileged container see [Containers](#containers) first.

2. **The box's values**, in `/etc/kb-server/server.toml` (root, 0644), from
   [server/server.toml.example](../server/server.toml.example): `names` (the name and address
   developers connect to: the certificate is made for exactly these), `networks` (the VPN's and the
   office's, CIDR: nothing else reaches PostgreSQL), and where alerts go: `alert_url` and/or
   `alert_email` (below). They are the only box-specific values, and they stay on the box.

3. **Apply**, from a checkout of kb:

```sh
git clone https://github.com/okolovmark/kb && cd kb/server
nix flake update kb                     # the kb this server runs: the latest on main
sudo nix run --accept-flake-config github:numtide/system-manager -- switch --flake .
```

   `--accept-flake-config` takes system-manager from its own binary cache instead of building
   it.

   On activation `kb-postgresql-setup` (as root) makes the system user `postgres`, initialises
   `/var/lib/kb-postgresql/18` (UTF-8, the builtin `C.UTF-8` collation, data checksums), makes a
   key and a self-signed certificate for `names`, valid about ten years, under
   `/var/lib/kb-server/tls`, and renders `postgresql.conf`, `pg_hba.conf` and the nftables table
   into `/var/lib/kb-server`. That directory is root's: PostgreSQL's group reads what PostgreSQL
   needs (the configuration, the server key, the admin password); `postgres` writes only its data,
   the backups and `/var/lib/kb-server/check`, and root writes through no link. `kb-firewall`
   loads the table (with `firewall = true`); `kb-postgresql` starts PostgreSQL; `kb-postgresql-roles` makes
   `kb_team` and `kb_admin`. Running `switch` again changes only what changed.

4. **Check it:**

```sh
systemctl status kb-postgresql kb-postgresql-setup kb-firewall kb-postgresql-roles
systemctl list-timers 'kb-*'            # kb-backup nightly at 02:30, kb-check every 5 min
sudo nft list table inet kb_server
sudo -u postgres psql -h /run/kb-postgresql -c 'SELECT version()'
```

5. **ufw.** If `sudo ufw status` says active, its own rules decide too: allow the port from each
   network, `sudo ufw allow from 198.51.100.0/24 to any port 5432 proto tcp`. kb's nftables table
   only ever narrows.

6. **What the admin's machine needs.** A copy of the server's certificate,
   `/var/lib/kb-server/tls/server.crt`, as `~/.config/kb/server.crt` (it is public: no secret in
   it), and the admin password, `sudo cat /var/lib/kb-server/admin-password`, as
   `~/.config/kb/admin-auth` (0600). Both are copied off the box over SSH, never fetched by a
   client on its first connection, which would trust whatever answered.

## Rules it enforces

- **TLS only, by password.** `pg_hba.conf` holds the superuser's `local ... peer` (the admin's
  work on the box), `local` for everyone else by password, `hostnossl ... reject` from anywhere,
  and one `hostssl ... scram-sha-256` line per network of `networks`; a connection no line matches
  is refused. The nftables table drops the port for any other address.
- **The certificate is self-signed.** Every client holds a copy of it (`[server] sslrootcert`) and
  connects with `verify-full`: the server must present exactly that certificate, and the name
  dialled (`[server] host`, the DNS name or the address) must be one of `names`. The admin hands
  the copy over with the password (`kb admin add-user` prints it, or writes it with `--cert-out`,
  with its SHA-256 to read out); `kb-setup` takes it from the developer and prints the same
  SHA-256.
- **Roles.** `kb_<handle>` owns `kb_<handle>` and writes it; through `kb_team` it reads every other
  kb database, never their personal records or private projects (row-level security), and writes nothing there: no
  table, no temporary table, no schema, no large object (`kb-postgresql-roles` revokes the
  large-object functions in `template1` and every kb database). `kb_admin` creates roles and
  databases and reads nothing. `postgres`, the superuser, logs in only on the box's socket, as the
  `postgres` user.

## Developers: adding, passwords, removing

From the admin's machine, with kb installed and the admin password in
`~/.config/kb/admin-auth`:

```sh
kb admin --host kb.example.invalid add-user alex      # the admin's own kb first; --host until kb-setup ran
kb-setup --host kb.example.invalid --user alex        # the password add-user printed
kb admin add-user ivan --cert-out ivan.crt            # ivan's password once, and the copy to hand over
kb admin users
kb admin passwd ivan                                  # a new password for ivan, printed once
kb admin passwd ivan --out ivan-password.txt          # the same, written to a file (0600), not printed
kb admin remove-user ivan                             # no login any more; kb_ivan stays, read-only
```

A new developer gets their handle, the password and the certificate copy, in person, then runs
`kb-setup --host ... --user ivan --sslrootcert ivan.crt` (the SHA-256 it prints is the one
add-user printed) and `kb migrate neo4j` ([install.md](install.md), [migration.md](migration.md)).

`kb admin passwd` is for a password someone forgot or lost: it sets a new generated one, ends
the developer's open sessions, and prints it once for you to hand over; it goes in their
`~/.config/kb/pg-auth`, one line, 0600. `--out FILE` writes it to a new file instead (an existing
file or a link there is refused before anything changes) and prints nothing of it, which keeps it
out of a terminal that an agent's transcript records. A removed developer cannot be given one
(they cannot log in), `kb_admin`'s own is the box's (`kb-server init`), and your own goes through
`kb passwd`, which writes your file itself. A developer who still knows theirs changes it with `kb passwd`, with no
admin involved.

## Every night, every five minutes

- **`kb-backup`** (02:30, as `postgres`): `/var/backups/kb/<date>/` with `kb_<handle>.dump` for every
  kb database (pg_dump, custom format) and `globals.sql` (the roles and their password verifiers,
  `pg_dumpall --globals-only`), written beside and moved in whole; dated directories older than
  `backup_keep_days` (14) are removed. Off the box they are the box's backups' business.
- **`kb-check`** (every 5 minutes): PostgreSQL answers on its socket, the data disk has
  `min_free_mb` free, the last backup is under `backup_max_age_hours` old, the certificate does not
  end within `cert_warn_days`. When what is wrong changes, one line goes to `alert_url`
  (`kb server <name>: PostgreSQL does not answer`, later `... all well again`): a problem is said
  once, not every five minutes.
- **A unit that fails** (setup, firewall, PostgreSQL, roles, backup) posts `unit <name> failed` at
  once (`OnFailure`).

`alert_format = "text"` posts the line as the body (ntfy and the like); `"slack"` posts
`{"text": ...}` (a Slack or Mattermost incoming webhook). `alert_email` mails it, the line as the
subject, through the MTA at `smtp_host:smtp_port` (127.0.0.1:25: a box's own MTA, which must be
able to deliver to those addresses). Both may be set; either taking it is enough. With neither the
lines go to the journal only (`journalctl -u kb-check`). A box that is down cannot say so: the developers see it
first (`kb: no standup`, `kb status`), and a monitor outside the box, if there is one, should
watch the port.

## Containers

The box may be an unprivileged container (LXC): root inside it is an ordinary user outside.
- **Nix.** The daemon runs. Its build sandbox needs user namespaces inside the container: with the
  container's nesting feature on (Proxmox: `nesting=1`) `sandbox = true` works as on a VM; check
  with `unshare --user --map-root-user --mount --pid --fork true`. Without nesting,
  `sandbox-fallback = true` lets builds run outside the sandbox. Such a container often leaves
  `build-users-group` empty (`build-users-group =`), the daemon building as root.
- **PostgreSQL** runs as in a VM. Its unit asks for no `OOMScoreAdjust`, which an unprivileged
  container cannot lower.
- **The firewall.** nftables runs inside the container's own network namespace in most setups;
  where it does not, `kb-firewall` fails and says so (an alert). With a firewall in front of the box
  doing the same, set `firewall = false`: pg_hba still refuses every other network.
- **Alerts by mail** need an MTA in the container that delivers outside; otherwise use a webhook.

## Restoring

One developer's kb, from a night's dump (as `postgres` on the box), keeping the database's owner:

```sh
sudo -u postgres dropdb -h /run/kb-postgresql kb_ivan
sudo -u postgres createdb -h /run/kb-postgresql -O kb_ivan -T template1 kb_ivan
sudo -u postgres pg_restore -h /run/kb-postgresql -d kb_ivan --no-owner --role=kb_ivan \
  /var/backups/kb/2026-12-11/kb_ivan.dump
sudo systemctl restart kb-postgresql-roles
```

`template1` carries the collation and the large-object rule; `kb-postgresql-roles` puts the
database's own access back (the team's `CONNECT`, nobody else's) and checks the rule in every kb
database. A developer can also restore their
own dump themselves (`kb restore`, [install.md](install.md)). The whole server on a new box: set it
up as above, load `globals.sql` with `psql -f` as `postgres` (the roles and their passwords; the
lines for `postgres`, `kb_admin` and `kb_team` already exist and only warn), then restore every
`kb_*.dump` the same way.

## Changing it

- **`server.toml`**: `sudo systemctl restart kb-postgresql-setup kb-firewall && sudo systemctl reload
  kb-postgresql`. A change of `names` makes a new certificate: see below.
- **The certificate** (a new name in `names`, a key to retire, or `kb-check` saying the end is near,
  some ten years on). Every client then needs the new copy, so plan it:
  1. `sudo kb-server renew-cert` (or change `names` and restart `kb-postgresql-setup`): a new key
     and certificate, its SHA-256 printed.
  2. `sudo systemctl reload kb-postgresql`: PostgreSQL presents the new one at once, and every
     client still holding the old copy fails with `certificate verify failed` until step 3.
  3. Copy `/var/lib/kb-server/tls/server.crt` to every developer, in person or over a channel you
     trust, with its SHA-256; each runs `kb-setup --sslrootcert server.crt`, which prints it.
     The admin's own copy goes to `~/.config/kb/server.crt` the same way.
- **kb or PostgreSQL**: `nix flake update` in `server/`, then `switch` again. A switch restarts
  `kb-postgresql-setup` and `kb-firewall` when they change; `kb-backup` and `kb-check` take the new
  kb at their next run, and `kb-postgresql-roles` at the next boot or with `sudo systemctl restart
  kb-postgresql-roles` (it is safe to run again). A new PostgreSQL major version needs
  `pg_upgrade`, by hand.
- **Taking it away**: `sudo nix run github:numtide/system-manager -- deactivate` stops and removes
  the units; `/var/lib/kb-postgresql`, `/var/lib/kb-server` and `/var/backups/kb` stay.
